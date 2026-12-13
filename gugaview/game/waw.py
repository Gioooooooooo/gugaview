"""Call of Duty: World at War (Treyarch T4, PS3 MP, HEN EBOOT) engine boundary for GugaView.

Reverse-engineered from the decrypted WaW EBOOT (EBOOT_waw.elf) and ParadiseWAW (HEN build, gopro_2027 /
HazyDex). T4 is PPC64 ELFv1 like T6 (BO2): doubleword parameter slots, floats in FPRs, slots 8+ in the caller's
save area, so BO2Profile's draw/asset handlers are reused with T4 addresses.

How a WaW menu is driven (verified for ParadiseWAW HEN):
  * At boot the menu writes its detours with plain stores into EBOOT text (no syscall 905 / PS3MAPI):
    `lis r11,hi; addi r11,lo; mtctr r11; bctr` (prx+0x8f34 builds them, with the @ha carry).
        0x1D8B88 -> prx+0x8dac  per-frame tick: menu input + draw. 0x1D8B88 is a per-frame timing routine
                                (mftb, frame counter capped at 3600) called once per frame from 0x1D99A8.
        0x1A71E0 -> prx+0x862c  aimbot view-angle writer (returns early when not in a match)
        0x1B6198 -> prx+0x41a0  aimbot auto-shoot (unhook / call original / rehook)
    plus nops at 0x19D0D8 and 0x19FFE0, `b +0x240` at 0x1D9768 (makes the caller of 0x1D8B88 always reach it)
    and a byte at 0x29238B. The profile watches stores into EBOOT text and registers them as patches, so they
    show up as normal detours and the per-frame call below runs the menu's real handler.
  * Input: the menu reads the game's gamepad button word, an s16 at 0x02918EF2 (in the gpad module state block
    at 0x02918EF0, next to gpad_button_deadzone & co. in the EBOOT data table at 0x87F6A0). The layout is the
    Xbox 360 XINPUT wButtons layout (WaW's 360-derived input code): Up 1, Down 2, Left 4, Right 8, Start 0x10,
    Select 0x20, L3 0x40, R3 0x80, L1 0x100, R1 0x200, Cross 0x1000, Circle 0x2000, Square 0x4000,
    Triangle 0x8000. prx+0x29b8 tests it (held), prx+0x55b8 is the edge detector (latch at prx data +0xcd70).
    Paradise: open = Dpad Up + L1; in a match Up/Down scroll, Cross select, Circle back; outside a match
    (main menu / pre-game) Up/Down scroll, Dpad Right select, Dpad Left back. The PRX imports cellPadGetData
    but never calls it.
"""
import os

from ..model import Button
from ..session import Patch
from .base import FrameCall
from .bo2_119 import BO2Profile, FONTS

M32 = 0xFFFFFFFF

TOC = 0x897620

# ---- engine functions (T4 PS3 MP, HEN EBOOT). How each was identified: see the menu wrapper noted.
R_ADDCMD_DRAWTEXT = 0x587588         # (text, maxChars, font, x, y, xScale, yScale, rot, colour@8, style@9) prx+0x4454
R_ADDCMD_DRAWSTRETCHPIC = 0x587A18   # (x, y, w, h, s0, t0, s1, t1, colour@8, material@9)           prx+0x4590
R_REGISTERFONT = 0x569278            # (name, imageTrack) -> Font_s*; "fonts/normalfont"            prx+0x44d8
MATERIAL_REGISTERHANDLE = 0x57C840   # (name, imageTrack) -> Material*; "white"                     prx+0x4688
CG_GAMEMESSAGE = 0x155D78            # (localClientNum, msg): "Code Added", "Changed to axis"...   prx+0x51b8
VA = 0x3C7CB0                        # va(fmt, ...): '%c %s "%s"' with 'v'                          prx+0x5e80
SV_GAMESENDSERVERCOMMAND = 0x361410  # (clientNum, type, va(...)) -> client dvar set                 prx+0x5ecc
SV_GETCONFIGSTRING = 0x363170        # (index, buf, 100) then printf("Type: %s, value: %s")         prx+0x5f54
SCR_ADDSTRING = 0x4D5A30             # (str, 0) x2 before Scr_Notify(..., 2) (menuresponse)          prx+0x5fa8
SCR_NOTIFY = 0x2F9F10                # (ent, scr_const.menuresponse (u16 @0x1241ADC), 2)            prx+0x6018
CG_LOCATIONALTRACE = 0x1A3B38        # (results, start, end, passEnt, 0x803003, 0): visible check  prx+0x8488
COM_GETCLIENTDOBJ = 0x334A78         # (dobj handle @centity+0x15c, localClient) -> DObj*          prx+0x857c
CG_DOBJGETWORLDTAGPOS = 0x142B48     # (cent, obj, tag, out vec3): aimbot bone position             prx+0x85fc
AIMBOT_CMD_HOOKED = 0x1B6198         # menu hooks it (auto-shoot) and calls the original through an OPD
# called through OPDs the menu builds on its stack (not in its descriptor table):
CBUF_ADDTEXT = 0x329CC8              # (localClientNum, text)                                       prx+0x29f8
CMD_EXECUTESINGLECOMMAND = 0x32B7F0  # (localClientNum, controller, text): 'give ppsh_bigammo_mp'   prx+0x2b10
SV_ADDTESTCLIENT = 0x35FC20          # () -> gentity*: "Spawn A Bot"                                 prx+0x62b4

PER_FRAME_HOOK = 0x1D8B88            # detoured by the menu to its tick (see docstring)
GPAD_BUTTONS = 0x02918EF2            # s16 XINPUT-layout button word of pad 0
# globals Paradise's "in a match" check reads (only faked with waw_in_match)
IN_MATCH_CG, IN_MATCH_CGS, IN_MATCH_STATE, IN_MATCH_PP = 0xA95CD8, 0xA95CE0, 0x873D24, 0x8715B0

XINPUT = (
    (Button.UP, 0x0001), (Button.DOWN, 0x0002), (Button.LEFT, 0x0004), (Button.RIGHT, 0x0008),
    (Button.START, 0x0010), (Button.SELECT, 0x0020), (Button.L3, 0x0040), (Button.R3, 0x0080),
    (Button.L1, 0x0100), (Button.R1, 0x0200), (Button.CROSS, 0x1000), (Button.CIRCLE, 0x2000),
    (Button.SQUARE, 0x4000), (Button.TRIANGLE, 0x8000),
)


def xinput_mask(buttons):
    b = int(buttons)
    m = 0
    for btn, bit in XINPUT:
        if b & int(btn):
            m |= bit
    return m


_PARADISE = {
    "menu": "Paradise SPRX (gopro_2027, HEN port by HazyDex) - WaW T4",
    "open": "up+l1", "hold": 3, "close": "up+l1",
    "nav": "main menu / pre-game: up/down scroll, right select, left back; in a match: up/down, cross, circle",
    "render_hook": PER_FRAME_HOOK, "pad_global": GPAD_BUTTONS, "boot_virtual_s": 10,
}
MENU_HINTS = {'"Paradise SPRX"': _PARADISE, "Paradise SPRX": _PARADISE}


class WaWProfile(BO2Profile):
    """T4 engine boundary. Reuses BO2Profile's helpers and draw/asset handlers but wires only T4 addresses
    (it does NOT call BO2Profile.install, which maps BO2-specific addresses and BSS)."""

    def install(self, s):
        self.s = s
        self.font_cache = {}
        self.mat_cache = {}
        self.dvar_cache = {}
        self.sl = {}
        self.rand_state = 0x1234567
        self.va_bufs = [s.game_heap.alloc(0x400) for _ in range(8)]
        self.va_i = 0

        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = self.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = self.draw_pic
        h[R_REGISTERFONT] = self.register_font
        h[MATERIAL_REGISTERHANDLE] = self.register_material
        h[VA] = self.va
        h[CG_GAMEMESSAGE] = lambda s_, cpu: (s.notify("game message", s.mem.cstr(cpu.r[4] & M32)), self._ret(cpu, 0))
        h[CBUF_ADDTEXT] = lambda s_, cpu: (s.log_line("Cbuf_AddText: " + s.mem.cstr(cpu.r[4] & M32).strip()),
                                           self._ret(cpu, 0))
        h[CMD_EXECUTESINGLECOMMAND] = lambda s_, cpu: (
            s.log_line("Cmd_ExecuteSingleCommand: " + s.mem.cstr(cpu.r[5] & M32).strip()), self._ret(cpu, 0))
        h[SV_GAMESENDSERVERCOMMAND] = lambda s_, cpu: (
            s.log_line("SV_GameSendServerCommand(%d): %s" % (cpu.r[3] & M32, s.mem.cstr(cpu.r[5] & M32))),
            self._ret(cpu, 0))
        h[SV_GETCONFIGSTRING] = self._configstring
        for addr in (SCR_ADDSTRING, SCR_NOTIFY, CG_LOCATIONALTRACE, COM_GETCLIENTDOBJ, CG_DOBJGETWORLDTAGPOS,
                     AIMBOT_CMD_HOOKED, SV_ADDTESTCLIENT):
            h[addr] = self._ret0

        # raw render-command machinery reused from BO2 (harmless if a menu never uses it)
        self.cmd_arena = s.game_heap.alloc(0x40000)
        self.cmd_off = 0
        self.pending = []
        s.frame_end_hooks.append(self.flush_commands)

        # menus patch EBOOT text with plain stores: record them as patches so detours are found
        self._text = list(s.exe.text_ranges)
        s.mem.on_write.append(self._text_store)
        # pad -> the game's gamepad button word, before the per-frame calls
        s.frame_start_hooks.append(self._feed_pad)
        # optional: pretend a match is running (menus show their in-match pages)
        extra = s.cfg.extra or {}
        flag = os.environ.get("GUGAVIEW_WAW_IN_MATCH", extra.get("waw_in_match", False))
        if str(flag).lower() not in ("", "0", "false", "no", "none"):
            self._fake_match(s)

    def _fake_match(self, s):
        """Game state Paradise's "in a match" test (prx+0x320c) reads: cg pointer *(0xA95CD8) (first u32 =
        clientNum 0), *(0xA95CE0) != 0, *(*(0x873D24) + 0xF) == 1, **(0x8715B0) > 0x10000. Zeroed objects
        otherwise (no players/entities)."""
        m, gh = s.mem, s.game_heap
        cg, cgs, st, pp, p = (gh.alloc(0x2000) for _ in range(5))
        m.w32(IN_MATCH_CG, cg)
        m.w32(IN_MATCH_CGS, cgs)
        m.w32(IN_MATCH_STATE, st)
        m.w8(st + 0xF, 1)
        m.w32(IN_MATCH_PP, pp)
        m.w32(pp, p)
        s.log_line("waw: fake in-match game state enabled")

    @staticmethod
    def _ret0(s, cpu):
        cpu.r[3] = 0
        cpu.f[1] = 0.0

    def _configstring(self, s, cpu):
        buf, size = cpu.r[4] & M32, cpu.r[5] & M32
        if buf and size:
            s.mem.w8(buf, 0)
        cpu.r[3] = 0

    def _text_store(self, addr, n):
        s = self.s
        if s._loading or s._in_game_write:
            return
        for a, b in self._text:
            if a <= addr < b:
                break
        else:
            return
        try:
            data = s.mem.read(addr, n)
            s.patches.append(Patch(addr, n, "direct store", data))
            s._merge_patch(addr, addr + n)
            s.cpu.invalidate(addr, n)
        except Exception as e:  # noqa: BLE001
            s.warn_once("waw: could not record game text store at %#x: %s" % (addr, e))

    def _feed_pad(self, s):
        try:
            s.mem.w16(GPAD_BUTTONS, xinput_mask(s.pad.buttons))
        except Exception as e:  # noqa: BLE001
            s.warn_once("waw: cannot write gamepad buttons: %s" % e)


PROFILE = WaWProfile(
    key="waw",
    title="Call of Duty: World at War (PS3)",
    title_id="WaW",
    toc=TOC,
    eboot_names=("EBOOT_waw.elf", "EBOOT.elf"),
    frame_calls=[
        FrameCall("per-frame routine 0x1D8B88 (menu tick + draw when detoured)", PER_FRAME_HOOK, (),
                  when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints=MENU_HINTS,
)


def _synthetic_eboot(cfg=None):
    """Stand-in executable (no game bytes) used when no decrypted EBOOT is available or GUGAVIEW_SYNTH=1.
    See game/synth_waw.py for what it contains and why that is all the menus need."""
    from .synth_waw import build
    return build(cfg)


PROFILE.synthetic_eboot = _synthetic_eboot
