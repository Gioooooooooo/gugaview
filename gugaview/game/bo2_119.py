"""Black Ops 2 TU 1.19 (NPUB31055) engine boundary.

Argument slots were read from the 1.19 EBOOT: PPC64 ELFv1 gives every parameter a doubleword slot, floats ride in
FPRs, and slots 8+ live in the caller's parameter save area (caller r1 + 0x30 + 8*slot, u32 at +4).
"""
import struct

from ..hle.printf import GprArgs, format_guest
from ..model import DrawCmd
from .base import FrameCall, GameProfile

M32 = 0xFFFFFFFF

# engine functions (see src/game_functions.h in the user's decompile)
R_ADDCMD_DRAWTEXT = 0x76A910
R_ADDCMD_DRAWSTRETCHPIC = 0x76A3E8
R_ADDCMD_DRAWTEXT_FX = 0x76AB48          # text with effects: one extra float (f6), colour in slot 9
CL_DRAWTEXT_FX = 0x122C28                # wrapper used by Genisys: same args as R_AddCmdDrawText (colour slot 8)
R_ADDCMD_DRAWSTRETCHPIC_ROTATE = 0x76A444
R_ADDCMD_DRAWQUADPIC = 0x76A55C        # named QuadPic in the decompile ("guess"); really a rotated stretch pic with
                                        # 10 floats (x, y, w, h, s0, t0, s1, t1, ?, angle), colour slot 10, material 11
CG_DRAWROTATEDPICPHYSICAL = 0x456F8
R_REGISTERFONT = 0x75C104
FONT_GETHANDLE = 0x75A2C0
R_TEXTWIDTH = 0x75A338
R_TEXTHEIGHT = 0x75A5D0
MATERIAL_REGISTERHANDLE = 0x763220
SYS_MILLISECONDS = 0x465CE0
VA = 0x3E58B0
COM_SPRINTF = 0x3E4970
DVAR_FINDVAR = 0x3DA628
DVAR_GETBOOL = 0x3DA948
CBUF_ADDTEXT = 0x313C18
KEY_ISDOWN = 0x1185BC
CG_GAMEMESSAGE = 0x6AD98
UI_OPENTOASTPOPUP = 0x3779EC
SL_GETSTRING = 0x48ED68
R_CONVERTCOLORTOBYTES = 0x794980
R_GETCOMMANDBUFFER = 0x769F6C
ATAN2F = 0x45CEC0
CMD_ARGV = 0x87E1A0
IRAND = 0x61168                 # irand(min, max)
FLRAND = 0x611D8                # flrand(min, max) -> f1
SL_GETSTRING_ALT = 0x23E940     # SL_GetString(str) variant -> SL_GetStringOfSize(str, 1, len + 1, 6)
SND_PLAY = 0x4FFA10             # sound alias playback ("SND_Play" string): no audio in the previewer

RENDER_HOOK = 0x76BD90          # Kebab/Guga: hk_76BD90_Render (per-frame)
PAD_STUB = 0x8DDD84             # EBOOT import stub for cellPadGetData (Kebab hooks the stub)
UI_CONTEXT = 0x01C1DA90         # UiContext[localClient] (0x24E8 each): realTime +8, frameTime +0xC, cursor +0x10,
                                # screenWidth +0x1C, screenHeight +0x20, screenAspect +0x24, FPS +0x28
SCREEN_W_ADDR, SCREEN_H_ADDR = UI_CONTEXT + 0x1C, UI_CONTEXT + 0x20

FONTS = {
    "extrasmallfont": 18, "smallfont": 24, "normalfont": 24, "italicfont": 24, "boldfont": 24, "consolefont": 16,
    "bigfont": 32, "objectivefont": 32, "extrabigfont": 48, "hudbigfont": 32, "hudsmallfont": 24,
    "smalldevfont": 16, "bigdevfont": 24,
}

# simple, deterministic advance table (fraction of the font pixel height)
_NARROW = set("il.,:;'!|`")
_SEMI = set("frtIjJ()[]{} 1\"-")
_WIDE = set("MWmw@%&")


def char_advance(c):
    if c in _NARROW:
        return 0.26
    if c in _SEMI:
        return 0.38
    if c in _WIDE:
        return 0.82
    if c.isupper():
        return 0.62
    if c.isdigit():
        return 0.55
    return 0.52


def text_width(text, px):
    w = 0.0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "^" and i + 1 < n:
            nxt = text[i + 1]
            if nxt.isdigit() or nxt in ":;":
                i += 2
                continue
            if nxt in "BHI":                 # ^B<name>^ button glyph / ^H ^I icon escapes
                end = text.find("^", i + 2)
                if end > 0:
                    w += px
                    i = end + 1
                    continue
        w += char_advance(c) * px
        i += 1
    return w


DVARS = {   # name -> (type, value); dvar_t.type is a u32 at +0x10: 1 bool, 2 float, 6 int (guess), 7 enum, 8 string
    "cl_ingame": (1, 0), "cg_fov": (2, 65.0), "cg_fovscale": (2, 1.0), "cg_gun_x": (2, 0.0), "cg_gun_y": (2, 0.0),
    "cg_gun_z": (2, 0.0), "cg_thirdperson": (1, 0), "cg_thirdpersonrange": (2, 120.0), "cg_thirdpersonangle": (2, 0.0),
    "r_fullbright": (1, 0), "r_fog": (1, 1), "r_dof_enable": (1, 1), "r_filmusetweaks": (1, 0),
    "r_exposurevalue": (2, 1.0), "r_skyrotation": (2, 0.0), "ui_mapname": (8, "mp_nuketown_2020"),
    "sv_hostname": (8, "GugaView"), "party_host": (1, 1), "ui_gametype": (8, "tdm"), "name": (8, "GugaView"),
    "party_hostname": (8, "CAKEGIOO"), "party_mapname": (8, "mp_nuketown_2020"), "party_gametype": (8, "tdm"),
    "r_filmtweakenable": (1, 0), "r_filmtweakdesaturation": (2, 0.2), "r_filmtweakbrightness": (2, 0.0),
    "r_filmtweakinvert": (1, 0), "r_exposuretweak": (1, 0), "com_maxfps": (6, 60),
}


class BO2Profile(GameProfile):
    def install(self, s):
        self.s = s
        self.font_cache = {}
        self.mat_cache = {}
        self.dvar_cache = {}
        self.va_bufs = [s.game_heap.alloc(0x400) for _ in range(8)]
        self.va_i = 0
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = self.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = self.draw_pic
        h[CL_DRAWTEXT_FX] = self.draw_text_fx
        h[R_ADDCMD_DRAWTEXT_FX] = lambda s_, cpu: self.draw_text(s_, cpu, color_slot=9)
        h[R_ADDCMD_DRAWSTRETCHPIC_ROTATE] = self.draw_pic_rot
        h[R_ADDCMD_DRAWQUADPIC] = self.draw_quad
        h[CG_DRAWROTATEDPICPHYSICAL] = self.draw_rot_phys
        h[R_REGISTERFONT] = self.register_font
        h[FONT_GETHANDLE] = self.font_get_handle
        h[R_TEXTWIDTH] = self.text_width
        h[R_TEXTHEIGHT] = self.text_height
        h[MATERIAL_REGISTERHANDLE] = self.register_material
        h[SYS_MILLISECONDS] = lambda s_, cpu: self._ret(cpu, s.clock_us // 1000)
        h[VA] = self.va
        h[COM_SPRINTF] = self.com_sprintf
        h[DVAR_FINDVAR] = self.dvar_find
        h[DVAR_GETBOOL] = lambda s_, cpu: self._ret(cpu, s.mem.u8((cpu.r[3] & M32) + 0x18) if cpu.r[3] & M32 else 0)
        h[CBUF_ADDTEXT] = lambda s_, cpu: (s.log_line("Cbuf_AddText: " + s.mem.cstr(cpu.r[4] & M32).strip()),
                                           self._ret(cpu, 0))
        h[CG_GAMEMESSAGE] = lambda s_, cpu: (s.notify("game message", s.mem.cstr(cpu.r[4] & M32)), self._ret(cpu, 0))
        h[UI_OPENTOASTPOPUP] = lambda s_, cpu: (s.notify("toast", " / ".join(
            s.mem.cstr(cpu.r[i] & M32) for i in (5, 6) if cpu.r[i] & M32)), self._ret(cpu, 0))
        h[KEY_ISDOWN] = lambda s_, cpu: self._ret(cpu, 0)
        h[SL_GETSTRING] = self.sl_getstring
        h[SL_GETSTRING_ALT] = self.sl_getstring
        h[IRAND] = self.irand
        h[FLRAND] = self.flrand
        h[SND_PLAY] = lambda s_, cpu: self._ret(cpu, 0)
        self.rand_state = 0x1234567
        h[ATAN2F] = self.atan2f
        h[CMD_ARGV] = lambda s_, cpu: self._ret(cpu, self._static_str(""))
        h[R_GETCOMMANDBUFFER] = self.get_command_buffer
        h[R_CONVERTCOLORTOBYTES] = self.color_to_bytes
        self.cmd_arena = s.game_heap.alloc(0x40000)
        self.cmd_off = 0
        self.pending = []                       # (type, ptr, size, placeholder DrawCmd)
        s.frame_end_hooks.append(self.flush_commands)
        self.init_game_state(s)
        s.frame_start_hooks.append(self.per_frame_state)
        self.sl = {}

    # ------------------------------------------------------------------ game state a running BO2 has set up
    def init_game_state(self, s):
        w, h = s.profile.screen
        m = s.mem
        ui = UI_CONTEXT
        m.w32(ui + 0x00, 0)                 # localClientNum
        m.wf32(ui + 0x04, 0.0)              # bias
        m.w32(ui + 0x1C, w)
        m.w32(ui + 0x20, h)
        m.wf32(ui + 0x24, w / h)            # screenAspect
        m.wf32(ui + 0x28, float(s.fps))     # FPS
        self.per_frame_state(s)

    def per_frame_state(self, s):
        m = s.mem
        m.w32(UI_CONTEXT + 0x08, s.clock_us // 1000)      # realTime
        m.w32(UI_CONTEXT + 0x0C, s.frame_us // 1000)      # frameTime

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _ret(cpu, v):
        cpu.r[3] = v & 0xFFFFFFFFFFFFFFFF

    def _slot32(self, cpu, slot):
        return self.s.mem.u32(((cpu.r[1] & M32) + 0x30 + 8 * slot + 4) & M32)

    def _color(self, ptr):
        if not ptr:
            return (1.0, 1.0, 1.0, 1.0)
        try:
            return struct.unpack(">4f", self.s.mem.read(ptr, 16))
        except Exception:  # noqa: BLE001
            return (1.0, 1.0, 1.0, 1.0)

    def _font_info(self, ptr):
        if not ptr:
            return "default", 24.0
        try:
            name = self.s.mem.cstr(self.s.mem.u32(ptr), 64)
            px = float(self.s.mem.s32(ptr + 4))
            return name, px
        except Exception:  # noqa: BLE001
            return f"font@{ptr:#x}", 24.0

    def _material_name(self, ptr):
        if not ptr:
            return None
        try:
            return self.s.mem.cstr(self.s.mem.u32(ptr), 64)
        except Exception:  # noqa: BLE001
            return f"material@{ptr:#x}"

    def _static_str(self, text):
        buf = self.va_bufs[self.va_i]
        self.va_i = (self.va_i + 1) % len(self.va_bufs)
        self.s.mem.write(buf, text.encode("latin1", "replace")[:0x3FF] + b"\0")
        return buf

    # ------------------------------------------------------------------ draws
    def draw_text(self, s, cpu, color_slot=8):
        r, f = cpu.r, cpu.f
        text = s.mem.cstr(r[3] & M32, 1024) if r[3] & M32 else ""
        maxc = r[4] & M32
        if maxc and maxc < len(text) and maxc < 0x7FFFFFFF:
            text = text[:maxc]
        font, px = self._font_info(r[5] & M32)
        s.add_draw(DrawCmd("text", f[1], f[2], text=text, font=font, font_px=px, scale_x=f[3], scale_y=f[4],
                           rot=f[5], max_chars=maxc, color=self._color(self._slot32(cpu, color_slot)),
                           style=self._slot32(cpu, color_slot + 1)), cpu.lr)
        r[3] = 0

    def draw_text_fx(self, s, cpu):
        """CL_DrawTextPhysicalWithEffects-style wrapper: (text, max, font, x, y, rot, xScale, yScale, colour@8, style@9)."""
        r, f = cpu.r, cpu.f
        text = s.mem.cstr(r[3] & M32, 1024) if r[3] & M32 else ""
        maxc = r[4] & M32
        if maxc and maxc < len(text) and maxc < 0x7FFFFFFF:
            text = text[:maxc]
        font, px = self._font_info(r[5] & M32)
        s.add_draw(DrawCmd("text", f[1], f[2], text=text, font=font, font_px=px, scale_x=f[4], scale_y=f[5],
                           rot=f[3], max_chars=maxc, color=self._color(self._slot32(cpu, 8)),
                           style=self._slot32(cpu, 9)), cpu.lr)
        r[3] = 0

    def draw_pic(self, s, cpu):
        f = cpu.f
        mat = self._material_name(self._slot32(cpu, 9))
        s.add_draw(DrawCmd("rect" if mat in (None, "white", "$white") else "pic", f[1], f[2], f[3], f[4],
                           color=self._color(self._slot32(cpu, 8)), material=mat, st=(f[5], f[6], f[7], f[8])), cpu.lr)
        cpu.r[3] = 0

    def draw_pic_rot(self, s, cpu):
        f = cpu.f
        s.add_draw(DrawCmd("pic_rot", f[1], f[2], f[3], f[4], rot=f[9], color=self._color(self._slot32(cpu, 9)),
                           material=self._material_name(self._slot32(cpu, 10)), st=(f[5], f[6], f[7], f[8])), cpu.lr)
        cpu.r[3] = 0

    def draw_quad(self, s, cpu):
        f = cpu.f
        s.add_draw(DrawCmd("pic_rot", f[1], f[2], f[3], f[4], rot=f[10], st=(f[5], f[6], f[7], f[8]),
                           color=self._color(self._slot32(cpu, 10)),
                           material=self._material_name(self._slot32(cpu, 11))), cpu.lr)
        cpu.r[3] = 0

    def draw_rot_phys(self, s, cpu):
        f, r = cpu.f, cpu.r
        s.add_draw(DrawCmd("pic_rot", f[1], f[2], f[3], f[4], rot=f[5], color=self._color(r[9] & M32),
                           material=self._material_name(r[10] & M32)), cpu.lr)
        r[3] = 0

    # ------------------------------------------------------------------ raw render commands (menus that fill them)
    def get_command_buffer(self, s, cpu):
        typ, size = cpu.r[3] & M32, cpu.r[4] & M32
        self.flush_commands(s)
        size = (size + 15) & ~15
        if size > 0x4000:
            cpu.r[3] = 0
            return
        if self.cmd_off + size > 0x40000:
            self.cmd_off = 0
        ptr = self.cmd_arena + self.cmd_off
        self.cmd_off += size
        s.mem.write(ptr, bytes(size))
        s.mem.w32(ptr, (typ << 16) | (size & 0xFFFF))
        ph = DrawCmd("pending", 0.0, 0.0)
        s.add_draw(ph, cpu.lr)
        self.pending.append((typ, ptr, size, ph))
        cpu.r[3] = ptr

    def color_to_bytes(self, s, cpu):
        src, dst = cpu.r[3] & M32, cpu.r[4] & M32
        c = self._color(src)
        s.mem.write(dst, bytes(max(0, min(255, int(round(x * 255)))) for x in c))
        cpu.r[3] = 0

    def flush_commands(self, s):
        if not self.pending:
            return
        mem = s.mem
        for typ, ptr, size, ph in self.pending:
            try:
                if typ == 0x0A and size >= 0x30:         # stretch pic
                    mat = self._material_name(mem.u32(ptr + 4))
                    x, y, w, h, s0, t0, s1, t1 = struct.unpack(">8f", mem.read(ptr + 8, 32))
                    col = tuple(b / 255 for b in mem.read(ptr + 0x2C, 4))
                    ph.kind = "rect" if mat in (None, "white", "$white") else "pic"
                    ph.x, ph.y, ph.w, ph.h, ph.st, ph.color, ph.material = x, y, w, h, (s0, t0, s1, t1), col, mat
                elif typ == 0x0D and size >= 0x34:       # rotated stretch pic (x y w h s0 t0 s1 t1 ? colour angle)
                    mat = self._material_name(mem.u32(ptr + 4))
                    x, y, w, h, s0, t0, s1, t1 = struct.unpack(">8f", mem.read(ptr + 8, 32))
                    ph.kind, ph.x, ph.y, ph.w, ph.h = "pic_rot", x, y, w, h
                    ph.st, ph.material = (s0, t0, s1, t1), mat
                    ph.color = tuple(b / 255 for b in mem.read(ptr + 0x2C, 4))
                    ph.rot = mem.f32(ptr + 0x30)
                elif typ == 0x1A and size >= 0x0C + 80:  # quad list: count at +8, 4 x (x, y, s, t, rgba8) per quad
                    mat = self._material_name(mem.u32(ptr + 4))
                    n = min(mem.u32(ptr + 8), (size - 0x0C) // 80)
                    verts = []
                    for i in range(n * 4):
                        v = ptr + 0x0C + 20 * i
                        vx, vy = mem.f32(v), mem.f32(v + 4)
                        verts.append((vx, vy, tuple(b / 255 for b in mem.read(v + 0x10, 4))))
                    if verts:
                        xs, ys = [v[0] for v in verts], [v[1] for v in verts]
                        ph.kind, ph.material, ph.verts = "quad", mat, verts
                        ph.x, ph.y, ph.w, ph.h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
                        ph.color = verts[0][2]
                    else:
                        ph.kind = "raw"
                        ph.material = "empty quad list"
                elif typ == 0x10 and size >= 0x68:       # text
                    x, y = mem.f32(ptr + 8), mem.f32(ptr + 0xC)
                    font, px = self._font_info(mem.u32(ptr + 0x1C))
                    ph.kind, ph.x, ph.y = "text", x, y
                    ph.scale_x, ph.scale_y = mem.f32(ptr + 0x20), mem.f32(ptr + 0x24)
                    ph.color = tuple(b / 255 for b in mem.read(ptr + 0x28, 4))
                    ph.font, ph.font_px = font, px
                    ph.text = mem.cstr(ptr + 0x68, size - 0x68)
                else:
                    ph.kind = "raw"
                    ph.material = f"render command type {typ:#x} ({size} bytes)"
            except Exception as e:  # noqa: BLE001
                ph.kind, ph.material = "raw", f"undecodable command: {e}"
        self.pending.clear()

    # ------------------------------------------------------------------ assets
    def register_font(self, s, cpu):
        name = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else "default"
        if name not in self.font_cache:
            short = name.replace("\\", "/").split("/")[-1].lower()
            px = s.config_fonts().get(short, FONTS.get(short, 24))
            ptr = s.game_heap.alloc(0x40)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.write(ptr, struct.pack(">Ii", nm, int(px)))
            self.font_cache[name] = ptr
        cpu.r[3] = self.font_cache[name]

    def font_get_handle(self, s, cpu):
        """Font_GetHandle(font, 0): menus pass the Font_s* they got from R_RegisterFont."""
        ptr = cpu.r[3] & M32
        if ptr in self.font_cache.values():
            cpu.r[3] = ptr
            return
        self.register_font(s, cpu)

    def register_material(self, s, cpu):
        name = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else ""
        if name not in self.mat_cache:
            ptr = s.game_heap.alloc(0x40)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.w32(ptr, nm)
            self.mat_cache[name] = ptr
        cpu.r[3] = self.mat_cache[name]

    def text_width(self, s, cpu):
        text = s.mem.cstr(cpu.r[4] & M32, 1024) if cpu.r[4] & M32 else ""
        maxc = cpu.r[5] & M32
        if 0 < maxc < len(text):
            text = text[:maxc]
        _name, px = self._font_info(cpu.r[6] & M32)
        cpu.r[3] = int(round(text_width(text, px)))

    def text_height(self, s, cpu):
        _n, px = self._font_info(cpu.r[3] & M32)
        cpu.r[3] = int(px)

    def va(self, s, cpu):
        out = format_guest(s.mem, cpu.r[3] & M32, GprArgs(cpu, s.mem, 4))
        cpu.r[3] = self._static_str(out.decode("latin1"))

    def com_sprintf(self, s, cpu):
        buf, size = cpu.r[3] & M32, cpu.r[4] & M32
        out = format_guest(s.mem, cpu.r[5] & M32, GprArgs(cpu, s.mem, 6))
        if size:
            s.mem.write(buf, out[:size - 1] + b"\0")
        cpu.r[3] = min(len(out), max(0, size - 1))

    def dvar_find(self, s, cpu):
        name = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else ""
        key = name.lower()
        if key not in self.dvar_cache:
            typ, val = s.config_dvars().get(key, DVARS.get(key, (0, 0)))
            if key not in DVARS and key not in s.config_dvars():
                s.warn_once(f"dvar '{name}' not modelled (fake int 0)")
            ptr = s.game_heap.alloc(0x80)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.w32(ptr, nm)
            s.mem.w32(ptr + 0x10, typ)
            for off in (0x18, 0x28, 0x38):       # current, latched, reset
                if typ == 2:
                    s.mem.wf32(ptr + off, float(val))
                elif typ == 1:
                    s.mem.w8(ptr + off, 1 if val else 0)
                elif typ == 8:
                    sp = s.game_heap.alloc(len(val) + 1)
                    s.mem.write(sp, val.encode() + b"\0")
                    s.mem.w32(ptr + off, sp)
                else:
                    s.mem.w32(ptr + off, int(val))
            self.dvar_cache[key] = ptr
        cpu.r[3] = self.dvar_cache[key]

    def sl_getstring(self, s, cpu):
        name = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else ""
        cpu.r[3] = self.sl.setdefault(name, len(self.sl) + 1)

    def _next_rand(self):
        self.rand_state = (self.rand_state * 214013 + 2531011) & 0xFFFFFFFF
        return (self.rand_state >> 16) & 0x7FFF

    def irand(self, s, cpu):
        lo, hi = cpu.r[3] & M32, cpu.r[4] & M32
        lo = lo - (1 << 32) if lo >> 31 else lo
        hi = hi - (1 << 32) if hi >> 31 else hi
        cpu.r[3] = (lo + (self._next_rand() * (hi - lo) >> 15 if hi > lo else 0)) & 0xFFFFFFFFFFFFFFFF

    def flrand(self, s, cpu):
        lo, hi = cpu.f[1], cpu.f[2]
        cpu.f[1] = lo + (hi - lo) * (self._next_rand() / 32768.0)

    def atan2f(self, s, cpu):
        import math
        cpu.f[1] = math.atan2(cpu.f[1], cpu.f[2])


# Per-menu notes (key = PRX module name). "open" is a PadState spec; "hold" = frames to hold it.
MENU_HINTS = {
    "BO2_Retro": {"menu": "Kebab / Guga (gugahacks)", "open": "r3+left", "hold": 3, "close": "circle",
                  "nav": "up/down rows, L1/R1 tabs, cross select, circle back",
                  "render_hook": RENDER_HOOK, "pad_hook": PAD_STUB, "boot_virtual_s": 40,
                  "state": {"open": 0x698DD, "selected": 0x698F0, "submenu": 0x698E4, "tab": 0x698FC}},
    "BO1_MP": {"menu": "Genisys BO2 3.4", "open": "r3+left", "hold": 3, "close": "circle",
               "nav": "up/down scroll, cross select", "render_hook": RENDER_HOOK, "pad_hook": PAD_STUB,
               "boot_virtual_s": 35},
    "Lunar": {"menu": "Lunar HVH 1.0", "open": "r3+left", "hold": 5, "close": "circle",
              "render_hook": RENDER_HOOK, "pad_hook": PAD_STUB, "boot_virtual_s": 47,
              "notes": "draws borders/gradients with raw render commands 0xD (rotated pic) and 0x1A (quad list)"},
    "TheErsysEnding": {"menu": "TheErsysEnding (protection plugin)", "open": None,
                       "notes": "no menu UI; waits for a match and installs no hooks in the main menu"},
    "Nexus": {"menu": "Nexus / Reflex Engine V4", "open": None,
              "notes": "stops at its loader/licence check ('what are you doing boss') without the Reflex "
                       "Engine loader; not emulated"},
}

PROFILE = BO2Profile(
    key="bo2_119",
    title="Call of Duty: Black Ops II (TU 1.19)",
    title_id="NPUB31055",
    toc=0x00D67E98,
    eboot_names=("EBOOT.elf", "bo2_119_EBOOT.elf", "EBOOT_BO2_119.elf"),
    frame_calls=[
        FrameCall("cellPadGetData stub", PAD_STUB, (0, "PAD"), when="always", kind="pad"),
        FrameCall("R_EndFrame-ish render (Kebab/Guga hk_76BD90)", RENDER_HOOK, (), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[                      # small leaf functions that are safe to run as real game code
        (0x3DAE50, 0x3DAEA8),     # Dvar_GetString(dvar)
        (0x3514F8, 0x351508),     # CL_IsHostMigrating() -> byte flag
        (0x75A5D0, 0x75A5DC),     # R_TextHeight(font)
        (0xA4CF0, 0xA4CF8),       # empty engine function (blr; blr)
        (0x6C2488, 0x6C2514),     # "all local clients disconnected" -> 1 in the main menu (reads BSS only)
        (0x317188, 0x3171A8),     # session index getter (-1 -> 0)
        (0x2F4B8, 0x2F4C0),       # returns 0
    ],
    menu_hints=MENU_HINTS,
)

# Synthetic stand-in EBOOT (built from scratch, no game bytes) for visitors without a decrypted EBOOT; used when no
# EBOOT is found or GUGAVIEW_SYNTH=1. Set on this instance only: the WaW/MW2 profiles subclass BO2Profile and must not
# inherit it.
from . import synth_bo2_119 as _synth  # noqa: E402

PROFILE.synthetic_eboot = _synth.build
