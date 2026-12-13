"""Xbox 360 game profiles: the title a menu plugin attaches to.

A profile says where the title lives (image base/size, which part is code), what title id XAM reports, which
engine functions are HLE'd (draw text / pics, fonts, materials ...) and which functions are called once per frame.
Engine addresses that are not known yet still work as "unknown game calls" (return 0, listed in the boot report
with their arguments), so a new profile can start from just the two draw functions.

Xbox 360 calling convention (what the handlers below read; PPC64 style, checked against the Zhiva BO2 menu):
every argument takes the next 8-byte parameter slot. Slots 0..7 are r3..r10 for integers/pointers; a float
argument goes to the next of f1..f13 but still uses up its slot (so its GPR is skipped). Slots 8+ are on the
caller's stack at r1 + 0x50 + 8*(n-8), a 32-bit value in the low word (r1 + 0x54 + 8*(n-8)). Example:
R_AddCmdDrawText(text r3, maxChars r4, font r5, x f1, y f2, xScale f3, yScale f4, rot f5, color [r1+0x54],
style [r1+0x5C]).
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

from ..model import DrawCmd
from .base import GameProfile
from .bo2_119 import text_width

M32 = 0xFFFFFFFF


@dataclass
class FrameCall360:
    name: str
    entry: object              # address, or callable(session) -> address (e.g. the game's import thunk)
    args: tuple = ()           # "PAD" -> XINPUT_STATE buffer
    when: str = "hooked"       # "hooked": only if a menu patched it; "always"
    kind: str = "render"       # "pad" | "render"


@dataclass
class X360Profile(GameProfile):
    title_id_num: int = 0
    image_base: int = 0x82000000
    image_size: int = 0x02000000
    text_range: tuple = (0x82000000, 0x82A00000)
    exe_name: str = "default_mp.exe"
    launch_name: str = "default_mp.xex"
    launch_path: str = "game:\\default_mp.xex"
    module_names: tuple = ("default_mp.xex", "default.xex", "default_mp.exe", "default.exe")
    game_exe_names: tuple = ("default_mp.xex",)
    fake_imports: list = field(default_factory=lambda: list(DEFAULT_FAKE_IMPORTS))
    demand_ranges: list = field(default_factory=lambda: [(0x30000000, 0x40000000), (0xA0000000, 0xC0000000)])
    auto_render: bool = True
    probe_frames: int = 30
    engine: dict = field(default_factory=dict)          # name -> address (documentation + handlers)
    pokes: dict = field(default_factory=dict)           # stand-in only: address -> bytes menus check the game for
    fonts_px: dict = field(default_factory=dict)
    dvars: dict = field(default_factory=dict)            # lowercase dvar name -> value (bool/float/int/str)
    xasset_material: tuple = (6,)                        # DB_FindXAssetHeader type numbers
    xasset_font: tuple = ()
    update_name: str = ""                                # "TU18": what the engine addresses belong to

    def exe_mismatch(self, gx):
        """Why a real game exe cannot back this profile's engine addresses (None = it can): the engine functions
        must be function starts in its code. Disc builds and other title updates fail this."""
        addrs = sorted(set(a for a in self.engine.values() if a))
        if not addrs:
            return None
        ranges = gx.text_ranges
        ok = 0
        for a in addrs:
            if not any(s <= a < e for s, e in ranges):
                continue
            o = a - gx.base
            w = struct.unpack_from(">I", gx.data, o)[0]
            prev = struct.unpack_from(">I", gx.data, o - 4)[0] if o >= 4 else 0
            if w == 0x7D8802A6 or prev in (0x4E800020, 0):
                ok += 1
        if ok * 2 >= len(addrs):
            return None
        return (f"game exe is version {gx.version:#x} but the menu profile targets {self.update_name or 'another build'}"
                f" ({ok}/{len(addrs)} engine addresses are function starts in it)")

    def find_game_exe(self, config):
        cands = []
        paths = getattr(config, "game_exe_paths", None) or {}
        if isinstance(paths, dict) and paths.get(self.key):
            cands.append(paths[self.key])
        env = os.environ.get("GUGAVIEW_GAMEEXE_" + self.key.upper())
        if env:
            cands.append(env)
        for c in cands:
            if c and os.path.isfile(c):
                return os.path.abspath(c)
        return None

    def install(self, s):
        raise NotImplementedError


# imports the stand-in title "has", so PatchModuleImport-style hooks on the game find them
DEFAULT_FAKE_IMPORTS = [
    ("xam.xex", 0x190), ("xam.xex", 0x191), ("xam.xex", 0x192), ("xam.xex", 0x193), ("xam.xex", 0x198),
    ("xam.xex", 0x1CF), ("xam.xex", 0x20A), ("xam.xex", 0x20E), ("xam.xex", 0x210), ("xam.xex", 0x290),
    ("xboxkrnl.exe", 0x5A), ("xboxkrnl.exe", 0x0D), ("xboxkrnl.exe", 0x03),
]


class Engine360:
    """Shared HLE for the IW/Treyarch engine boundary on the 360 (fonts, materials, draws). Profiles subclass it
    and register handlers at their own addresses."""

    DEFAULT_FONT_PX = 24

    def __init__(self, profile):
        self.p = profile

    def setup(self, s):
        self.s = s
        self.font_cache = {}
        self.mat_cache = {}
        self.va_bufs = [s.game_heap.alloc(0x400) for _ in range(8)]
        self.va_i = 0

    # ------------------------------------------------------------------ argument helpers
    def iarg(self, cpu, n):
        """Integer/pointer argument in parameter slot n (0-based; float arguments use up slots too)."""
        if n < 8:
            return cpu.r[3 + n] & M32
        return self.s.mem.u32(((cpu.r[1] & M32) + 0x54 + 8 * (n - 8)) & M32)

    def color(self, ptr):
        if not ptr:
            return (1.0, 1.0, 1.0, 1.0)
        try:
            c = struct.unpack(">4f", self.s.mem.read(ptr, 16))
            if all(x == x and -1.0 <= x <= 4.0 for x in c):
                return c
        except Exception:  # noqa: BLE001
            pass
        return (1.0, 1.0, 1.0, 1.0)

    def font_info(self, ptr):
        if not ptr:
            return "default", float(self.DEFAULT_FONT_PX)
        for name, fp in self.font_cache.items():
            if fp == ptr:
                return name, float(self.s.mem.s32(ptr + 4))
        try:
            name = self.s.mem.cstr(self.s.mem.u32(ptr), 64)
            px = float(self.s.mem.s32(ptr + 4))
            if name and name.isprintable() and 4 <= px <= 128:
                return name, px
        except Exception:  # noqa: BLE001
            pass
        return f"font@{ptr:#x}", float(self.DEFAULT_FONT_PX)

    def material_name(self, ptr):
        if not ptr:
            return None
        for name, mp in self.mat_cache.items():
            if mp == ptr:
                return name
        try:
            n = self.s.mem.cstr(self.s.mem.u32(ptr), 64)
            if n and n.isprintable():
                return n
        except Exception:  # noqa: BLE001
            pass
        return f"material@{ptr:#x}"

    # ------------------------------------------------------------------ draws
    def draw_text(self, s, cpu):
        """R_AddCmdDrawText(text, maxChars, font, x, y, xScale, yScale, rotation, color, style):
        slots 0-2 in r3-r5, floats f1-f5 (slots 3-7), color and style in stack slots 8 and 9."""
        r, f = cpu.r, cpu.f
        text = s.mem.cstr(r[3] & M32, 1024) if r[3] & M32 else ""
        maxc = r[4] & M32
        if maxc and maxc < len(text) and maxc < 0x7FFFFFFF:
            text = text[:maxc]
        font, px = self.font_info(r[5] & M32)
        s.add_draw(DrawCmd("text", f[1], f[2], text=text, font=font, font_px=px, scale_x=f[3], scale_y=f[4],
                           rot=f[5], max_chars=maxc, color=self.color(self.iarg(cpu, 8)), style=self.iarg(cpu, 9)),
                   cpu.lr)
        r[3] = 0

    def draw_pic(self, s, cpu):
        """R_AddCmdDrawStretchPic(x, y, w, h, s0, t0, s1, t1, color, material): floats f1-f8 (slots 0-7),
        color and material in stack slots 8 and 9."""
        f = cpu.f
        mat = self.material_name(self.iarg(cpu, 9))
        s.add_draw(DrawCmd("rect" if mat in (None, "white", "$white") else "pic", f[1], f[2], f[3], f[4],
                           color=self.color(self.iarg(cpu, 8)), material=mat, st=(f[5], f[6], f[7], f[8])),
                   cpu.lr)
        cpu.r[3] = 0

    def draw_rotated_pic(self, s, cpu):
        """CG_DrawRotatedPicPhysical(scrPlace, x, y, w, h, angle, color, material): color slot 6 (r9),
        material slot 7 (r10)."""
        f = cpu.f
        s.add_draw(DrawCmd("pic_rot", f[1], f[2], f[3], f[4], rot=f[5], color=self.color(cpu.r[9] & M32),
                           material=self.material_name(cpu.r[10] & M32)), cpu.lr)
        cpu.r[3] = 0

    # ------------------------------------------------------------------ assets
    def register_font(self, s, cpu, name_reg=3):
        a = cpu.r[name_reg] & M32
        name = s.mem.cstr(a, 64) if a else "default"
        if name not in self.font_cache:
            short = name.replace("\\", "/").split("/")[-1].lower()
            px = s.config_fonts().get(short, self.p.fonts_px.get(short, self.p.fonts.get(short, 24)))
            ptr = s.game_heap.alloc(0x40)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.write(ptr, struct.pack(">Ii", nm, int(px)))
            self.font_cache[name] = ptr
        cpu.r[3] = self.font_cache[name]

    def register_material(self, s, cpu, name_reg=3):
        a = cpu.r[name_reg] & M32
        name = s.mem.cstr(a, 64) if a else ""
        if name not in self.mat_cache:
            ptr = s.game_heap.alloc(0x40)
            nm = s.game_heap.alloc(len(name) + 1)
            s.mem.write(nm, name.encode("latin1") + b"\0")
            s.mem.w32(ptr, nm)
            self.mat_cache[name] = ptr
        cpu.r[3] = self.mat_cache[name]

    def text_width(self, s, cpu, text_reg=3, max_reg=4, font_reg=5):
        a = cpu.r[text_reg] & M32
        text = s.mem.cstr(a, 1024) if a else ""
        maxc = cpu.r[max_reg] & M32
        if 0 < maxc < len(text):
            text = text[:maxc]
        _n, px = self.font_info(cpu.r[font_reg] & M32)
        cpu.r[3] = int(round(text_width(text, px)))

    def text_height(self, s, cpu, font_reg=3):
        _n, px = self.font_info(cpu.r[font_reg] & M32)
        cpu.r[3] = int(px)

    def static_str(self, text):
        buf = self.va_bufs[self.va_i]
        self.va_i = (self.va_i + 1) % len(self.va_bufs)
        self.s.mem.write(buf, text.encode("latin1", "replace")[:0x3FF] + b"\0")
        return buf

    def sys_milliseconds(self, s, cpu):
        cpu.r[3] = s.clock_us // 1000

    def ret0(self, s, cpu):
        cpu.r[3] = 0

    def ret1(self, s, cpu):
        cpu.r[3] = 1

    # ------------------------------------------------------------------ shared engine services (IW/Treyarch)
    def db_find_xasset_header(self, s, cpu):
        """DB_FindXAssetHeader(type, name, allowCreateDefault): materials and fonts by the profile's type numbers
        (p.xasset_material / p.xasset_font), any other type -> a zeroed object whose first word is the name."""
        t = cpu.r[3] & M32
        if t in self.p.xasset_font:
            self.register_font(s, cpu, name_reg=4)
        elif t in self.p.xasset_material:
            self.register_material(s, cpu, name_reg=4)
        else:
            self.register_material(s, cpu, name_reg=4)          # name at +0, zeros after: enough for menus
            s.warn_once(f"DB_FindXAssetHeader type {t} served as a blank asset")

    DVAR_SIZE = 0x60
    DVAR_TYPES = {bool: 0, float: 1, int: 5, str: 7}

    def dvar(self, name, value=None):
        """Address of a stand-in dvar_t (name @0, type @0x10, current @0x18, latched @0x28, reset @0x38)."""
        s = self.s
        dv = getattr(self, "_dvars", None)
        if dv is None:
            dv = self._dvars = {}
        key = name.lower()
        if key in dv:
            return dv[key]
        if value is None:
            value = self.p.dvars.get(key, 0)
        a = s.game_heap.alloc(self.DVAR_SIZE)
        nm = s.game_heap.alloc(len(name) + 1)
        s.mem.write(nm, name.encode("latin1") + b"\0")
        s.mem.write(a, bytes(self.DVAR_SIZE))
        s.mem.w32(a, nm)
        s.mem.w8(a + 0x10, self.DVAR_TYPES.get(type(value), 5))
        for off in (0x18, 0x28, 0x38):
            if isinstance(value, bool):
                s.mem.w8(a + off, 1 if value else 0)
            elif isinstance(value, float):
                s.mem.write(a + off, struct.pack(">f", value))
            elif isinstance(value, str):
                sp = s.game_heap.alloc(len(value) + 1)
                s.mem.write(sp, value.encode("latin1") + b"\0")
                s.mem.w32(a + off, sp)
            else:
                s.mem.write(a + off, struct.pack(">i", int(value)))
        dv[key] = a
        return a

    def dvar_find_var(self, s, cpu):
        """Dvar_FindVar(name) -> dvar_t* (every name exists; values from the profile's `dvars`)."""
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128) if a else ""
        if name and name.lower() not in self.p.dvars and name.lower() not in getattr(self, "_dvars", {}):
            s.log_line(f"dvar {name} not in the profile (0)")
        cpu.r[3] = self.dvar(name) if name else 0

    def va(self, s, cpu):
        """va(fmt, ...) -> rotating static buffer."""
        from ..hle.printf import format_guest
        from ..hle.x360.kernel import GprArgs360
        out = format_guest(s.mem, cpu.r[3] & M32, GprArgs360(cpu, s.mem, 4))
        cpu.r[3] = self.static_str(out.decode("latin1", "replace"))

    def sl_get_string(self, s, cpu):
        """SL_GetString(str, user) -> scr_string_t (small stable ids)."""
        a = cpu.r[3] & M32
        text = s.mem.cstr(a, 256) if a else ""
        tab = getattr(self, "_sl", None)
        if tab is None:
            tab = self._sl = {}
        cpu.r[3] = tab.setdefault(text, 0x100 + len(tab))

    def cbuf_add_text(self, s, cpu):
        """Cbuf_AddText(localClientNum, text): logged (no console in the previewer)."""
        a = cpu.r[4] & M32
        s.log_line("cbuf: " + (s.mem.cstr(a, 512) if a else "").strip())
        cpu.r[3] = 0

    def game_message(self, s, cpu):
        """CG_GameMessage(localClientNum, text): the kill-feed style message, shown as a notification."""
        a = cpu.r[4] & M32
        s.notify("game message", s.mem.cstr(a, 512) if a else "")
        cpu.r[3] = 0

    def send_server_command(self, s, cpu):
        """SV_GameSendServerCommand(clientNum, type, text): logged."""
        a = cpu.r[5] & M32
        s.log_line(f"server command to {cpu.r[3] & M32:#x}: " + (s.mem.cstr(a, 512) if a else ""))
        cpu.r[3] = 0

    def poke(self, addr, data):
        """Write game memory (maps a zero page first if needed)."""
        m = self.s.mem
        for a in {addr & ~0xFFFF, (addr + len(data) - 1) & ~0xFFFF}:
            if not m.is_mapped(a, 1):
                m.map(a, 0x10000, "game memory (zero, on demand)", "rw")
        m.write(addr, data)
