"""Call of Duty: Modern Warfare 2 (IW4, PS3 TU 1.14 MP, NPUB30585/BLUS30377) engine boundary.

Reverse-engineered from the decrypted default_mp ELF and the menus that attach to it (Synergy framework, Bonk).
Two TOCs: the main one 0x724C38 and the renderer/libc one 0x734BE8 (= TOC + 0x10000 - 0x50). Calls from TOC1 code
into the renderer go through small stubs at 0x4C6xxx (std r2,0x28(r1); addis r2,r2,1; addi r2,r2,-0x50; b target);
menus call those stubs, so every renderer function is HLE'd at both the stub and the target.

Per-frame path (verified from the code):
  cellPadGetData import stub 0x50F7C4   <- menus detour it to read the pad
  0xDB918 (ScrPlace mode setter called once per frame from the screen-update function 0xB5554)
                                        <- Synergy's per-frame callback list hangs off it
  0x4C2A0 (called from CG_Draw2D 0x49794) <- Synergy's 2D draw callback list hangs off it
  0xB565C (bl inside 0xB5554 right after the 0xDB918 call) <- Bonk redirects this bl to its own dispatcher
"""
import math
import struct

from ..model import DrawCmd
from .bo2_119 import BO2Profile, FONTS, text_width as _text_width
from .base import FrameCall

M32 = 0xFFFFFFFF
TOC = 0x724C38
TOC2 = 0x734BE8

# ---- renderer (TOC2) -- (stub, target)
R_ADDCMD_DRAWTEXT = (0x4C7248, 0x36AB58)        # (text, maxChars, font, x, y, xScale, yScale, rot, colour@8, style@9)
R_ADDCMD_DRAWSTRETCHPIC = (0x4C7168, 0x36BB98)  # (x, y, w, h, s0, t0, s1, t1, colour@8, material@9) -- string-verified
R_REGISTERFONT = (0x4C6D28, 0x361BB8)           # (name, imageTrack)
R_TEXTWIDTH = (0x4C6D48, 0x354980)              # (text, maxChars, font)   NB: IW4 order, no leading localClient
R_CONVERTCOLORTOBYTES = (None, 0x37FB48)        # (float colour*, out bytes*)
ATAN2ISH = (0x4C6CC8, 0x45B118)                 # (f1, f2) -> f1 (float math helper used for rotations)

# ---- client / common (TOC1)
CBUF_ADDTEXT = 0x1D9EC0                         # (localClientNum, text) -- string-verified
SV_GAMESENDSERVERCOMMAND = 0x21A0A0             # (clientNum, type, text)
SL_GETSTRING = 0x2013A8                         # (str, user) -> scr string id
CL_ISLOCALCLIENTINGAME = 0xAC408                # clientUIActive[lc].connectionState == 9
ONLINE_STATE_IS_2 = 0x2E3D00                    # returns sub_2E3B70() == 2 (session/online ready)
SCRPLACE_FRAME = 0xDB918                        # per-frame (menus hook)
CG_DRAW2D_HOOK = 0x4C2A0                        # called from CG_Draw2D (menus hook)
PAD_STUB = 0x50F7C4                             # cellPadGetData import stub
SCR_UPDATE_BL = 0xB565C                         # bl patched by Bonk (inside 0xB5554)
GAME_READY_BYTE = 0x1FF928A                     # Synergy waits for this to become non-zero before building its menu
CL_ISLOCALCLIENTINGAME_2 = 0xB6CD0              # same check, second copy (Bonk uses this one)
CG_DRAWROTATEDPICPHYSICAL = 0x4FE80             # (scrPlace, x, y, w, h, angleDeg, colour r9, material r10)
# game call sites a menu may retarget with a patched `bl` (Bonk: bl -> its LR-keyed dispatcher at 0x388720).
# (site, name): the profile runs the new target with LR = site + 4, as the game would, if the bl was patched.
BL_SITES = [(SCR_UPDATE_BL, "screen update 0xB5554 (after the per-frame ScrPlace call)")]
# gamepad button-event handler 0x9FF90(localClient, keyNum, down, time): Bonk patches the instruction at 0x9FFC4
KEY_EVENT_SITES = [(0x9FFC4, "gamepad button event 0x9FF90")]
# PadState bit -> IW4 keyNum (K_BUTTON_A=1 .. K_DPAD_RIGHT=23); R3=17 + UP=20 verified against Bonk's open combo
PAD_TO_KEY = [(1 << 6, 1), (1 << 5, 2), (1 << 7, 3), (1 << 4, 4), (1 << 2, 5), (1 << 3, 6),   # cross circle sq tri L1 R1
              (1 << 11, 14), (1 << 8, 15), (1 << 9, 16), (1 << 10, 17), (1 << 0, 18), (1 << 1, 19),  # start sel L3 R3 L2 R2
              (1 << 12, 20), (1 << 14, 21), (1 << 15, 22), (1 << 13, 23)]                    # up down left right
SNPRINTF = (0x4C73B8, 0x4AEE00)                 # libc snprintf(buf, size, fmt, ...) (TOC2)
SYS_MILLISECONDS = 0x2F3FB8                     # ms since first call (base at [TOC1+0x67E0]=0x1FF9278)
VA = 0x27E0D0                                   # va(fmt, ...) -> static buffer
DVAR_FINDVAR = 0x2762C8                         # (name) -> dvar_t*   (b 0x2752A0; current value at +0xC on PS3 IW4)
CL_REGISTERFONT = (0xA8510, 0x4C7228, 0x3547C0)  # (name, imageTrack) client wrapper -> renderer
SCRPLACE_BASE = 0xA16870                        # [TOC1-0x1BE0]: +8 mode, +0xC view placements (0x6C each),
                                                # +0x1BC full, +0x228, +0x294 (alternate full placements)
SCRPLACE_NATIVE = (0xDB928, 0xDBA00)            # placement getters: leaf code reading only that BSS block

DVARS_MW2 = {   # name -> (iw4 type, value). IW4 types: 0 bool, 1 float, 5 int, 7 string
    "party_mapname": (7, "mp_terminal"), "ui_mapname": (7, "mp_terminal"), "mapname": (7, "mp_terminal"),
    "party_gametype": (7, "war"), "ui_gametype": (7, "war"), "g_gametype": (7, "war"), "sv_hostname": (7, "GugaView"),
    "name": (7, "GugaView"), "party_hostname": (7, "GugaView"), "cl_ingame": (0, 1), "cg_fov": (1, 65.0),
    "cg_fovscale": (1, 1.0), "party_maxplayers": (5, 18), "party_host": (0, 1), "com_maxfps": (5, 60),
}

FONTS_MW2 = dict(FONTS)
FONTS_MW2.update({"normalfont": 24, "smallfont": 20, "bigfont": 32, "boldfont": 24, "consolefont": 16,
                  "extrabigfont": 48, "objectivefont": 24, "hudbigfont": 32, "hudsmallfont": 20})


class MW2Profile(BO2Profile):
    """IW4 boundary. Reuses BO2Profile helpers/draw handlers (same PPC64 slot ABI) with IW4 addresses."""

    def install(self, s):
        self.s = s
        self.font_cache = {}
        self.mat_cache = {}
        self.dvar_cache = {}
        self.sl = {}
        self.rand_state = 0x1234567
        self.va_bufs = [s.game_heap.alloc(0x400) for _ in range(8)]
        self.va_i = 0
        self.cmd_arena = s.game_heap.alloc(0x40000)
        self.cmd_off = 0
        self.pending = []
        h = s.game_hle

        def both(addrs, fn):
            for a in addrs:
                if a:
                    h[a] = fn
        both(R_ADDCMD_DRAWTEXT, self.draw_text)
        both(R_ADDCMD_DRAWSTRETCHPIC, self.draw_pic)
        both(R_REGISTERFONT, self.register_font)
        both(CL_REGISTERFONT, self.register_font)
        both(R_TEXTWIDTH, self.text_width_iw4)
        both(R_CONVERTCOLORTOBYTES, self.color_to_bytes)
        both(ATAN2ISH, self.atan2f)
        h[CBUF_ADDTEXT] = lambda s_, cpu: (s.log_line("Cbuf_AddText: " + s.mem.cstr(cpu.r[4] & M32).strip()),
                                           self._ret(cpu, 0))
        h[SV_GAMESENDSERVERCOMMAND] = lambda s_, cpu: (
            s.log_line("SV_GameSendServerCommand: " + s.mem.cstr(cpu.r[5] & M32)[:120]), self._ret(cpu, 0))
        h[SL_GETSTRING] = self.sl_getstring
        h[VA] = self.va
        h[DVAR_FINDVAR] = self.dvar_find_iw4
        h[SYS_MILLISECONDS] = lambda s_, cpu: self._ret(cpu, s.clock_us // 1000)
        h[CL_ISLOCALCLIENTINGAME] = lambda s_, cpu: self._ret(cpu, 1)
        h[CL_ISLOCALCLIENTINGAME_2] = lambda s_, cpu: self._ret(cpu, 1)
        h[CG_DRAWROTATEDPICPHYSICAL] = self.draw_rot_phys
        both(SNPRINTF, self.com_sprintf)
        self._prev_buttons = 0
        s.frame_start_hooks.append(self.send_key_events)
        s.frame_end_hooks.append(self.run_patched_bl_sites)
        h[ONLINE_STATE_IS_2] = lambda s_, cpu: self._ret(cpu, 1)
        self.init_game_state(s)

    # ------------------------------------------------------------------ game state a running MW2 match has set up
    def init_game_state(self, s):
        m = s.mem
        try:
            m.w8(GAME_READY_BYTE, 1)
        except Exception:  # noqa: BLE001
            s.warn_once("could not set MW2 game-ready byte")
        w, h = s.profile.screen
        pl = self.placement(w, h)
        m.w32(SCRPLACE_BASE + 8, 3)                        # mode the game sets each frame (0xDB918)
        for off in [0xC + 0x6C * i for i in range(4)] + [0x1BC, 0x228, 0x294]:
            m.write(SCRPLACE_BASE + off, pl)

    def per_frame_state(self, s):
        pass

    @staticmethod
    def placement(w, h):
        """IW4 ScreenPlacement (27 floats) for a full-screen w x h viewport, 640x480 virtual space."""
        sy = h / 480.0
        sx = sy                                            # widescreen: square virtual pixels, wider viewable range
        vx_min = -(w - 640.0 * sx) / 2.0 / sx
        vals = [sx, sy,                                    # scaleVirtualToReal
                w / 640.0, h / 480.0,                      # scaleVirtualToFull
                1.0 / sx, 1.0 / sy,                        # scaleRealToVirtual
                0.0, 0.0,                                  # realViewportPosition
                float(w), float(h),                        # realViewportSize
                vx_min, 0.0, 640.0 - vx_min, 480.0,        # virtualViewableMin / Max
                0.0, 0.0, float(w), float(h),              # realViewableMin / Max
                vx_min, 0.0, 640.0 - vx_min, 480.0,        # virtualAdjustableMin / Max
                0.0, 0.0, float(w), float(h),              # realAdjustableMin / Max
                0.0]                                       # subScreenLeft
        return struct.pack(">27f", *vals)

    # ------------------------------------------------------------------ menus that retarget a bl inside game code
    @staticmethod
    def _patched_bl_target(s, site):
        """If a menu rewrote the instruction at `site` into a `bl`, return the bl target, else None."""
        if not any(p.addr <= site < p.addr + p.size for p in s.patches):
            return None
        w = s.mem.u32(site)
        if w >> 26 != 18 or not w & 1:
            return None
        li = w & 0x03FFFFFC
        if li & 0x02000000:
            li -= 0x04000000
        return (li if w & 2 else site + li) & M32

    def _run_site(self, s, site, tgt, regs, name):
        """Run `tgt` as if reached from the patched bl at `site`: LR = site + 4, stop when it returns there."""
        cpu = s.cpu
        saved = cpu.snapshot()
        try:
            sp = (s.frame_stack_top - 0x400) & ~0xF
            s.mem.w64(sp, 0)
            for k, v in regs.items():
                cpu.r[k] = v & 0xFFFFFFFFFFFFFFFF
            cpu.r[1] = sp
            cpu.r[2] = self.toc
            cpu.lr = site + 4
            s._run_demand(tgt, site + 4, 30_000_000)
        except Exception as e:  # noqa: BLE001
            fpc = (getattr(e, "pc", None) or cpu.pc) & M32
            s.faults.append({"pc": fpc, "sym": s.sym(fpc), "msg": str(e), "frame": s.frame_index,
                             "thread": f"site {site:#x}"})
            s.warn(f"site {site:#x} ({name}): {e} (pc {s.sym(fpc)})")
        finally:
            steps = cpu.steps
            cpu.restore(saved)
            cpu.steps = steps

    def run_patched_bl_sites(self, s):
        """Per-frame call sites whose instruction a menu rewrote into a `bl` (Bonk's LR-keyed dispatcher)."""
        for site, name in BL_SITES:
            tgt = self._patched_bl_target(s, site)
            if tgt is not None:
                self._run_site(s, site, tgt, {3: 0}, name)

    def send_key_events(self, s):
        """The game turns pad changes into gamepad key events (keyNum, down) for its button-event handler 0x9FF90.
        That code is not emulated, but a menu that patched it (Bonk, inside 0x9FF90) gets the same events here."""
        btn = int(s.pad.buttons)
        prev = self._prev_buttons
        self._prev_buttons = btn
        if btn == prev:
            return
        sites = [(site, self._patched_bl_target(s, site)) for site, _n in KEY_EVENT_SITES]
        sites = [(a, t) for a, t in sites if t is not None]
        if not sites:
            return
        now = s.clock_us // 1000
        for mask, key in PAD_TO_KEY:
            was, isd = bool(prev & mask), bool(btn & mask)
            if was == isd:
                continue
            for site, tgt in sites:
                self._run_site(s, site, tgt, {3: 0, 4: key, 5: 1 if isd else 0, 6: now}, f"key {key}")

    # ------------------------------------------------------------------ IW4-specific handlers
    def text_width_iw4(self, s, cpu):
        text = s.mem.cstr(cpu.r[3] & M32, 1024) if cpu.r[3] & M32 else ""
        maxc = cpu.r[4] & M32
        if 0 < maxc < len(text):
            text = text[:maxc]
        _name, px = self._font_info(cpu.r[5] & M32)
        cpu.r[3] = int(round(_text_width(text, px)))

    def dvar_find_iw4(self, s, cpu):
        name = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else ""
        key = name.lower()
        if key not in self.dvar_cache:
            cfg = s.config_dvars()
            typ, val = cfg.get(key, DVARS_MW2.get(key, (5, 0)))
            if key not in DVARS_MW2 and key not in cfg:
                s.warn_once(f"dvar '{name}' not modelled (fake int 0)")
            ptr = s.game_heap.alloc(0x60)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.w32(ptr, nm)
            s.mem.w8(ptr + 0xA, typ)
            for off in (0xC, 0x1C, 0x2C):       # current, latched, reset
                if typ == 1:
                    s.mem.wf32(ptr + off, float(val))
                elif typ == 0:
                    s.mem.w8(ptr + off, 1 if val else 0)
                elif typ == 7:
                    sp = s.game_heap.alloc(len(val) + 1)
                    s.mem.write(sp, val.encode() + b"\0")
                    s.mem.w32(ptr + off, sp)
                else:
                    s.mem.w32(ptr + off, int(val))
            self.dvar_cache[key] = ptr
        cpu.r[3] = self.dvar_cache[key]


# Per-menu notes (key = PRX module name). Verified with gugaview render (see the MW2 profile report).
MENU_HINTS = {
    "Synergy": {"menu": "Synergy Framework (MW2)", "open": "r3+left", "hold": 3, "close": "circle",
                "nav": "up/down tabs, cross select, circle close",
                "render_hook": CG_DRAW2D_HOOK, "pad_hook": PAD_STUB,
                "notes": "timed callback lists on 0xDB918 (frame) and 0x4C2A0 (CG_Draw2D); builds its UI once "
                         "0x2E3D00() is true and game byte 0x1FF928A is set"},
    "Bonk_io_MW2": {"menu": "Bonk.io (MW2)", "open": "r3+up", "hold": 3, "close": "circle",
                    "nav": "up/down rows, L1/R1 tabs, cross select, circle back",
                    "render_hook": SCR_UPDATE_BL, "pad_hook": KEY_EVENT_SITES[0][0],
                    "notes": "rewrites bl/instructions into an LR-keyed dispatcher at 0x388720; input arrives as "
                             "IW4 gamepad key events (R3=17, Up=20) at 0x9FFC4"},
}

PROFILE = MW2Profile(
    key="mw2",
    title="Call of Duty: Modern Warfare 2 (PS3 TU 1.14 MP)",
    title_id="NPUB30585",
    toc=TOC,
    eboot_names=("default_mp.elf", "dig_default_mp.self.elf", "default_mp.self.elf"),
    frame_calls=[
        FrameCall("cellPadGetData stub", PAD_STUB, (0, "PAD"), when="always", kind="pad"),
        FrameCall("per-frame ScrPlace setter 0xDB918 (Synergy tick)", SCRPLACE_FRAME, (), when="hooked", kind="update"),
        FrameCall("CG_Draw2D hook point 0x4C2A0 (Synergy draw)", CG_DRAW2D_HOOK, (0,), when="hooked", kind="render"),
    ],
    fonts=FONTS_MW2,
    native=[SCRPLACE_NATIVE],
    menu_hints=MENU_HINTS,
)


def _synthetic_eboot(cfg=None):
    """Stand-in default_mp.elf built from scratch (no game bytes) for visitors without the game file."""
    from . import synth_mw2
    return synth_mw2.build(cfg)


PROFILE.synthetic_eboot = _synthetic_eboot
