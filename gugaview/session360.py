"""Session360: load an Xbox 360 menu plugin (XEX DLL) into a simulated title process, boot it, render frames.

Same model as the PS3 Session (session.py): the menu's own PowerPC code runs on the interpreter (with the Xenon
additions from core/vmx128.py), the game is a boundary of HLE'd engine functions, and every draw call the menu makes
is recorded. Differences from the PS3 side:
  * the menu is an XEX2 DLL at its own base (usually 0x90020000); DllMain runs as the first thread
  * kernel calls go through import thunks resolved by ordinal (hle/x360/kernel.py); no OPDs, no TOC, r13 = KPCR
  * menus patch game code with plain stores (PatchInJump / HookFunctionStart), so every write into game text is
    tracked as a patch
  * the game is either your decrypted default(_mp).xex (game_exe_paths in the config) or a stand-in image whose
    text is all `blr` (unknown engine calls return 0) with a small import table, so PatchModuleImport-style hooks
    (XamInputGetState etc.) find something to patch
"""
from __future__ import annotations

import importlib
import os
import random
import struct
import time
from dataclasses import dataclass, field

from .core import vmx128
from .core.cpu import CPU, CPUError, HOOK_JUMP, MAGIC_RET, StepLimit
from .core.memory import PAGE_BITS, Memory, MemoryFault
from .hle.threads import Thread, ThreadExit, Yield
from .hle.x360 import kernel as k360
from .hle.x360.exports import export_kind, export_name, ordinal_of
from .loader.xex import XexImage, load_xex, parse_header
from .model import Button, Frame, PadState
from .session import BootReport, Heap, Patch, Session, _Cfg

CORE = "core-x360"
M32 = 0xFFFFFFFF
BLR = 0x4E800020
KERNEL_LIBS = ("xboxkrnl.exe", "xam.xex")

KCODE, KCODE_SIZE = 0x80000000, 0x00100000      # HLE trampolines
KDATA, KDATA_SIZE = 0x80100000, 0x00700000      # kernel objects, LDR entries, headers, exported variables
HEAP, HEAP_SIZE = 0x40000000, 0x01000000        # pool / physical / virtual allocations
GHEAP, GHEAP_SIZE = 0x41000000, 0x00100000      # fake engine objects (fonts, materials, dvars)
STACKS, STACKS_SIZE = 0x70000000, 0x00400000

# fixed kernel-space words menus read directly (a retail console with kernel 2.0.17559)
CONSOLE_POKES = {
    0x8E038610: struct.pack(">I", 0x8000),      # bit 0x8000 set = retail (menus refuse to run on devkits)
}

XINPUT = {Button.UP: 0x0001, Button.DOWN: 0x0002, Button.LEFT: 0x0004, Button.RIGHT: 0x0008,
          Button.START: 0x0010, Button.SELECT: 0x0020, Button.L3: 0x0040, Button.R3: 0x0080,
          Button.L1: 0x0100, Button.R1: 0x0200, Button.CROSS: 0x1000, Button.CIRCLE: 0x2000,
          Button.SQUARE: 0x4000, Button.TRIANGLE: 0x8000}


@dataclass
class X360Thread(Thread):
    handle: int = 0
    kthread: int = 0
    pcr: int = 0
    tls_static: int = 0
    tls_dynamic: int = 0
    args: tuple = ()


@dataclass
class GameImage:
    """The title the menu attaches to: a real decrypted XEX or a stand-in."""
    name: str
    base: int
    size: int
    text_ranges: list
    data: bytes                          # original bytes of the first text range (for prologue analysis)
    data_base: int
    real: bool = False
    xex: object = None
    segments: list = field(default_factory=list)

    @property
    def start(self):
        return self.base

    @property
    def end(self):
        return self.base + self.size


@dataclass
class _Seg:
    vaddr: int
    filesz: int
    offset: int


class Session360(Session):
    platform = "x360"

    def __init__(self, path, game=None, config=None):
        self.path = os.path.abspath(path)
        self.cfg = _Cfg(config)
        self._xex_cache = None
        if not game or game == "auto":
            from .game.x360_games import detect_game
            game = self.cfg.x360_game or detect_game(self._peek_names())
        self.game = game
        self.profile = importlib.import_module(f".game.{game}", __package__).PROFILE
        self.pad = PadState()
        self.rng = random.Random(1234)
        self.player_name = self.cfg.player_name or "GugaView"
        self.fps = self.cfg.fps or 60
        self.frame_us = int(1_000_000 / self.fps)
        self._vfs_root = None
        self._load()

    def _peek_names(self):
        names = [os.path.basename(self.path)]
        try:
            data = open(self.path, "rb").read(0x4000)
            _f, _hs, _so, hdrs = parse_header(data)
            o = hdrs.get(0x000183FF)
            if o and o + 4 < len(data):
                n = struct.unpack_from(">I", data, o)[0]
                names.append(data[o + 4:o + n].split(b"\0")[0].decode("latin1", "replace"))
        except Exception:  # noqa: BLE001
            pass
        return names

    # ------------------------------------------------------------------ loading
    def _read_input(self):
        return load_xex(self.path, xextool=self.cfg.xextool_path)

    def _load(self):
        self.mem = mem = Memory()
        self.cpu = cpu = CPU(mem)
        vmx128.install(cpu)
        self.log = []
        self._tty_buf = ""
        self.notifications = []
        self.warnings = []
        self._warned = set()
        self.unhandled_map = {}
        self.patches = []
        self.detours = {}
        self._patched_ranges = []
        self._continuations = {}
        self.syscall_counts = {}
        self.import_calls = {}
        self.threads = []
        self.cur = None
        self.clock_us = 1_000_000
        self.wall_epoch_us = int(time.time()) * 1_000_000 - self.clock_us
        self.frame_index = 0
        self.frame_draws = []
        self.current_import = ""
        self.game_hle = {}
        self.frame_end_hooks = []
        self.frame_start_hooks = []
        self.booted = False
        self.demand_pages = []
        self.faults = []
        self.guard_writes = []
        self._in_game_write = False
        self._loading = True
        self.handles = {}
        self._next_handle = 0xF8000010
        self.tls_next = 0
        self.timestamp_bundle = 0
        self.packet = 0
        self._last_pad = None
        self.ldr = {}                    # lowercase module name -> LDR entry address
        self._ldr_info = {}              # LDR address -> (name, base, size, header guest addr, header bytes)
        self._exports = {}               # (lib, ordinal) -> address
        self._probe = {}                 # auto render discovery: detour addr -> stats
        self._patch_bytes = {}           # game code bytes the menu stored (to ignore identical re-patches)
        self.title_id = self.profile.title_id_num
        self.layout = {"kernel_code": KCODE, "kernel_data": KDATA, "heap": HEAP, "game_heap": GHEAP,
                       "stacks": STACKS, "hle": KCODE}

        mem.map(0, 0x10000, "null page (zeros)", "rw")
        mem.map(KCODE, KCODE_SIZE, "kernel HLE trampolines", "rx")
        self._hle_next = KCODE
        self._hle_by_key = {}
        self.kheap = Heap(mem, KDATA, KDATA_SIZE, "kernel objects")
        self.heap = Heap(mem, HEAP, HEAP_SIZE, "guest heap")
        self.game_heap = Heap(mem, GHEAP, GHEAP_SIZE, "fake engine objects")
        mem.map(STACKS, STACKS_SIZE, "thread stacks", "rw")
        for a, data in CONSOLE_POKES.items():
            if not mem.is_mapped(a, len(data)):
                mem.map(a & ~0xFFFF, 0x10000, "console kernel memory (fixed values)", "rw")
            mem.write(a, data)
        self._stack_top = STACKS + STACKS_SIZE
        self.thread_ret = self._new_trampoline("thread_return", self._thread_return)
        self.pad_buf = self.game_heap.alloc(0x40)
        self.frame_stack_top = self._alloc_stack(0x40000)
        self.errno_addr = self.game_heap.alloc(16)

        cpu.syscall = self._syscall360
        cpu.time_base = lambda: self.clock_us * 50          # Xenon time base: 50 MHz
        cpu.stack_top = self.frame_stack_top

        self.exe = self._load_game()
        self.eboot_data = self.exe.data
        self.eboot_path = self.exe.xex.path if self.exe.real else ""
        self.eboot_imports = []
        for s, e in self.exe.text_ranges:
            for p in range(s >> PAGE_BITS, ((e - 1) >> PAGE_BITS) + 1):
                mem.code_pages.add(p)          # writes into game code reach _on_code_write

        self.profile.install(self)
        for addr, fn in self.game_hle.items():
            cpu.hooks[addr] = self._wrap_game(fn)
        self._rebuild_eboot_range_hooks()

        self.module = x = self._read_input()
        for w in x.warnings:
            self.warn(w)
        if mem.is_mapped(x.base, 1):
            raise ValueError(f"menu base {x.base:#x} collides with {mem.region_at(x.base)}")
        mem.map(x.base, max(x.image_size, 0x1000), f"menu {x.name}", "rwx")
        mem.write(x.base, x.data)
        self._resolve_module_imports(x)
        self.menu_ldr = self._make_ldr(x.name, os.path.basename(self.path), x.base, x.image_size, x.entry, x.header,
                                       flags=0x8)
        self.ldr[os.path.basename(self.path).lower()] = self.menu_ldr
        self.ldr[x.name.lower()] = self.menu_ldr
        self._init_variables()

        inner_cb = mem.code_write_cb

        def code_write(addr, n, _inner=inner_cb):
            self._on_code_write(addr, n)
            if _inner is not None:
                _inner(addr, n)
        mem.code_write_cb = code_write
        self._loading = False

    # ------------------------------------------------------------------ the game image
    def _load_game(self):
        p = self.profile
        path = p.find_game_exe(self.cfg)
        gx = None
        if path:
            gx = load_xex(path, xextool=self.cfg.xextool_path)
            why = p.exe_mismatch(gx)
            if why:
                # its code is not the build the menu targets: running it at the profile's addresses would execute
                # unrelated functions, so the stand-in (HLE engine at the profile's addresses) is used instead
                self.warn(f"{why}; using the stand-in engine at {p.update_name or 'the profile'} addresses "
                          f"({os.path.basename(path)} ignored)")
                gx = None
        if gx is not None:
            self.mem.map(gx.base, gx.image_size, f"game {gx.name}", "rwx")
            self.mem.write(gx.base, gx.data)
            g = GameImage(gx.name, gx.base, gx.image_size, gx.text_ranges, gx.data, gx.base, True, gx,
                          [_Seg(gx.base, len(gx.data), 0)])
            self.stub_range = self._thunk_range(gx)
            # the LDR entry first: resolving imports can build variables (XexExecutableModuleHandle) that need it
            self.game_ldr = self._make_ldr(gx.name, p.launch_name, gx.base, gx.image_size, gx.entry, gx.header,
                                           flags=0x1)
            self._resolve_module_imports(gx)
            self._game_header_addr = self.mem.u32(self.game_ldr + 0x58)
            self.log_line(f"game image: {path} ({gx.name}, title {gx.title_id:08X})")
            for alias in p.module_names:
                self.ldr[alias.lower()] = self.game_ldr
            return g
        # stand-in title: text is all blr, data zero pages on demand, plus a small import table
        base, size = p.image_base, p.image_size
        ts, te = p.text_range
        self.mem.map(ts, te - ts, f"game code (stand-in for {p.title})", "rwx")
        blr_page = struct.pack(">I", BLR) * (0x10000 // 4)
        for a in range(ts, te, 0x10000):
            self.mem.write(a, blr_page[:min(0x10000, te - a)])
        imp_lo = te - 0x2000
        header, records = self._fake_game_header(imp_lo)
        self.stub_range = (imp_lo, imp_lo + 0x2000)
        self.game_ldr = self._make_ldr(p.exe_name, p.launch_name, base, size, ts, header, flags=0x1)
        self._game_header_addr = self.mem.u32(self.game_ldr + 0x58)
        for alias in p.module_names:
            self.ldr[alias.lower()] = self.game_ldr
        self.fake_thunks = records
        for a, data in p.pokes.items():           # version fingerprints menus look for (strings, words)
            if not self.mem.is_mapped(a, len(data)):
                self.mem.map(a & ~0xFFFF, 0x10000, "game memory (zero, on demand)", "rw")
            self.mem.write(a, data)
        text = bytes(blr_page) * ((te - ts) // 0x10000 + 1)
        return GameImage(p.exe_name, base, size, [(ts, te)], text[:te - ts], ts, False, None, [_Seg(ts, te - ts, 0)])

    def _thunk_range(self, gx):
        th = [i.record for i in gx.imports if i.kind == "thunk"]
        return (min(th), max(th) + 16) if th else (0, 0)

    def _fake_game_header(self, area):
        """XEX2 header for the stand-in title: entry, base, title id, original name and an import table whose
        records live at `area` (var slot + 16-byte thunk per import, already resolved like the real loader does)."""
        p = self.profile
        libs = {}
        for lib, ordinal in p.fake_imports:
            libs.setdefault(lib, []).append(ordinal)
        names = list(libs)
        strtab = b"".join(n.encode() + b"\0" for n in names)
        strtab += bytes((-len(strtab)) % 4)
        lib_blobs = []
        a = area
        records = {}
        for li, lib in enumerate(names):
            recs = []
            for ordinal in libs[lib]:
                tramp = self._resolve_import(lib, ordinal)
                self.mem.w32(a, tramp)                                     # var slot
                self._write_thunk(a + 4, tramp)                            # thunk
                records[(lib, ordinal)] = (a, a + 4)
                recs += [a, a + 4]
                a += 0x14
            blob = struct.pack(">I", 0x28 + 4 * len(recs)) + bytes(20) + struct.pack(">IIIHH", 0, 0x20000000,
                                                                                   0x20000000, li, len(recs))
            blob += b"".join(struct.pack(">I", r) for r in recs)
            lib_blobs.append(blob)
        imp = struct.pack(">II", len(strtab), len(names)) + strtab + b"".join(lib_blobs)
        imp = struct.pack(">I", 4 + len(imp)) + imp
        pe_name = p.exe_name.encode() + b"\0"
        pe_name += bytes((-len(pe_name)) % 4)
        pe_blob = struct.pack(">I", 4 + len(pe_name)) + pe_name
        exec_info = struct.pack(">IIIIBBBBI", 0, 0, 0, p.title_id_num, 0, 0, 1, 1, 0)
        hdrs = [(0x00010100, p.text_range[0]), (0x00010201, p.image_base)]
        blobs = [(0x000103FF, imp), (0x000183FF, pe_blob), (0x00040006, exec_info)]
        count = len(hdrs) + len(blobs)
        off = 0x18 + 8 * count
        sec_off = off
        sec = bytearray(0x184)
        struct.pack_into(">I", sec, 4, p.image_size)
        struct.pack_into(">I", sec, 0x110, p.image_base)
        off += len(sec)
        entries = [struct.pack(">II", k, v) for k, v in hdrs]
        body = bytes(sec)
        for k, blob in blobs:
            entries.append(struct.pack(">II", k, off))
            body += blob
            off += len(blob)
        head = b"XEX2" + struct.pack(">IIIII", 1, off, 0, sec_off, count) + b"".join(entries)
        return head + body, records

    def _write_thunk(self, at, target):
        self.mem.write(at, struct.pack(">IIII", 0x3D600000 | (target >> 16), 0x616B0000 | (target & 0xFFFF),
                                       0x7D6903A6, 0x4E800420))

    def game_import_thunk(self, lib, ordinal):
        """Address of the game's import thunk for (lib, ordinal), or 0 (real image: searched; stand-in: built)."""
        if not self.exe.real:
            r = getattr(self, "fake_thunks", {}).get((lib, ordinal))
            return r[1] if r else 0
        for i in self.exe.xex.imports:
            if i.library.lower() == lib and i.ordinal == ordinal and i.kind == "thunk":
                return i.record
        return 0

    # ------------------------------------------------------------------ imports, trampolines, modules
    def _new_trampoline(self, key, fn):
        if key in self._hle_by_key:
            return self._hle_by_key[key]
        code = self._hle_next
        self._hle_next += 8
        self.mem.w32(code, BLR)
        self.cpu.hooks[code] = fn
        self._hle_by_key[key] = code
        return code

    def _resolve_import(self, library, ordinal, imp=None):
        lib = library.lower()
        name = export_name(lib, ordinal)
        if imp is not None:
            imp.name = name
        handler = k360.HANDLERS.get(name)
        if imp is not None:
            imp.resolved = handler is not None

        def call(cpu, _h=handler, _n=name):
            self.current_import = _n
            self.import_calls[_n] = self.import_calls.get(_n, 0) + 1
            if _h is None:
                self.warn_once(f"import {_n} not emulated (returned 0)")
                cpu.r[3] = 0
                return
            _h(self, cpu)
        a = self._new_trampoline(("imp", lib, ordinal), call)
        self._exports[(lib, ordinal)] = a
        return a

    def _variable_address(self, lib, ordinal):
        key = ("var", lib, ordinal)
        if key in self._hle_by_key:
            return self._hle_by_key[key]
        name = export_name(lib, ordinal)
        builder = k360.VARIABLES.get(name)
        a = builder(self) if builder else self.kdata(bytes(0x100))
        if builder is None:
            self.log_line(f"kernel variable {name} not modelled (zeros)")
        self._hle_by_key[key] = a
        return a

    def _resolve_module_imports(self, x: XexImage):
        for imp in x.imports:
            lib = imp.library.lower()
            if lib in KERNEL_LIBS:
                kind = export_kind(lib, imp.ordinal)
            else:
                kind = "f"
            if imp.kind == "var":
                if kind == "v":
                    addr = self._variable_address(lib, imp.ordinal)
                    imp.name, imp.resolved = export_name(lib, imp.ordinal), True
                else:
                    addr = self._resolve_import(lib, imp.ordinal, imp)
                self.mem.w32(imp.record, addr)
            else:
                addr = self._resolve_import(lib, imp.ordinal, imp)
                self._write_thunk(imp.record, addr)

    def kdata(self, data):
        a = self.kheap.alloc(max(16, len(data)))
        self.mem.write(a, data)
        return a

    def kalloc(self, n):
        a = self.kheap.alloc(max(16, n))
        self.mem.write(a, bytes(max(16, n)))
        return a

    def new_handle(self, obj):
        h = self._next_handle
        self._next_handle += 4
        self.handles[h] = obj
        return h

    def _make_ldr(self, pe_name, file_name, base, size, entry, header, flags=0):
        m = self.mem
        hdr = self.kdata(header)
        ent = self.kalloc(0x80)
        full = self.kdata(file_name.encode("utf-16-be") + b"\0\0")
        short = self.kdata(file_name.encode("utf-16-be") + b"\0\0")
        n = 2 * len(file_name)
        for off in (0, 8, 0x10):                 # empty circular lists
            m.w32(ent + off, ent + off)
            m.w32(ent + off + 4, ent + off)
        m.w32(ent + 0x18, base)
        m.w32(ent + 0x1C, base)
        m.w32(ent + 0x20, size)
        m.write(ent + 0x24, struct.pack(">HHI", n, n + 2, full))
        m.write(ent + 0x2C, struct.pack(">HHI", n, n + 2, short))
        m.w32(ent + 0x34, flags)
        m.w32(ent + 0x38, size)
        m.w32(ent + 0x3C, entry)
        m.w16(ent + 0x40, 1)
        m.w32(ent + 0x44, base)
        m.w32(ent + 0x58, hdr)
        self._ldr_info[ent] = (pe_name, base, size, hdr, header)
        self._link_ldr(ent)
        self.ldr[file_name.lower()] = ent
        return ent

    def _link_ldr(self, ent):
        """Chain InLoadOrderLinks of all LDR entries (menus walk it to find modules by name)."""
        m = self.mem
        head = getattr(self, "_ldr_head", None)
        if head is None:
            head = self._ldr_head = self.kalloc(16)
            m.w32(head, head)
            m.w32(head + 4, head)
        last = m.u32(head + 4)
        m.w32(ent, head)
        m.w32(ent + 4, last)
        m.w32(last, ent)
        m.w32(head + 4, ent)

    def module_handle(self, name):
        if not name:
            return self.game_ldr
        key = name.lower().replace("\\", "/").split("/")[-1].split(":")[-1]
        if key in self.ldr:
            return self.ldr[key]
        if key in KERNEL_LIBS:
            if key not in self.ldr:
                hdr = b"XEX2" + struct.pack(">IIIII", 0x2, 0x18, 0, 0, 0)
                self._make_ldr(key, key, KCODE, KCODE_SIZE, 0, hdr, flags=0x8)
            return self.ldr[key]
        return 0

    def procedure_address(self, handle, ordinal):
        for lib in KERNEL_LIBS:
            if self.ldr.get(lib) == handle:
                if export_kind(lib, ordinal) == "v":
                    return self._variable_address(lib, ordinal)
                return self._resolve_import(lib, ordinal)
        if handle == self.menu_ldr and self.module.export_table:
            try:
                return self._menu_export(ordinal)
            except Exception:  # noqa: BLE001
                return 0
        return 0

    def _menu_export(self, ordinal):
        et = self.module.export_table
        m = self.mem
        base_ord, count = m.u32(et + 0x10), m.u32(et + 0x14)
        base = m.u32(et + 0x18)
        i = ordinal - base_ord
        if 0 <= i < count:
            v = m.u32(et + 0x1C + 4 * i)
            return (base + v) & M32 if v else 0
        return 0

    def ldr_for_address(self, addr):
        for ent, (_n, base, size, _h, _b) in self._ldr_info.items():
            if base <= addr < base + size:
                return ent
        return 0

    def xex_header_field(self, base, key):
        for ent, (_n, _b, _s, hdr, raw) in self._ldr_info.items():
            if hdr == base:
                count = struct.unpack_from(">I", raw, 0x14)[0]
                for i in range(count):
                    k, v = struct.unpack_from(">II", raw, 0x18 + 8 * i)
                    if k == key or (k >> 8) == (key >> 8):
                        if (k & 0xFF) == 0:
                            return v
                        if (k & 0xFF) == 1:
                            return hdr + 0x18 + 8 * i + 4
                        return hdr + v
                return 0
        return 0

    def _init_variables(self):
        if self.timestamp_bundle:
            self.frame_start_hooks.append(lambda s: s._update_timestamps())

    def _update_timestamps(self):
        a = self.timestamp_bundle
        if a:
            self.mem.w64(a, self.clock_us * 10)
            self.mem.w64(a + 8, self.filetime())
            self.mem.w32(a + 0x10, self.clock_us // 1000)

    def filetime(self):
        return (self.wall_epoch_us + self.clock_us) * 10 + 116444736000000000

    def game_launch_path(self):
        return self.profile.launch_path

    def execution_id_ptr(self):
        if not hasattr(self, "_exec_id"):
            self._exec_id = self.kdata(struct.pack(">IIIIBBBBI", 0, 0, 0, self.title_id, 0, 0, 1, 1, 0))
        return self._exec_id

    def address_valid(self, a):
        if self.mem.is_mapped(a, 1):
            return True
        if self.exe.base <= a < self.exe.end:
            return True
        return False

    # ------------------------------------------------------------------ demand paging
    def _demand_map(self, e):
        a = e.addr & M32
        ok = self.exe.base <= a < self.exe.end or any(lo <= a < hi for lo, hi in self.profile.demand_ranges)
        if not ok or len(self.demand_pages) >= 4096:
            return False
        for addr in {a & ~0xFFFF, (a + max(1, e.size) - 1) & ~0xFFFF}:
            if not self.mem.is_mapped(addr, 1):
                self.mem.map(addr, 0x10000, "game memory (zero, on demand)", "rw")
                self.demand_pages.append(addr)
        return True

    # ------------------------------------------------------------------ patches: plain stores into game code
    def _on_code_write(self, addr, size):
        if self._loading:
            return
        if any(s <= addr < e for s, e in self.exe.text_ranges):
            data = self.mem.read(addr, size)
            known = self._patch_bytes
            if all(known.get(addr + i) == data[i] for i in range(size)):
                return                              # same bytes stored again (menus re-patch in their loops)
            for i in range(size):
                known[addr + i] = data[i]
            self.patches.append(Patch(addr, size, "store", data))
            self._merge_patch(addr, addr + size)
            return
        if KCODE <= addr < KCODE + KCODE_SIZE and len(self.guard_writes) < 500:
            pc = self.cpu.pc & M32
            self.guard_writes.append({"addr": addr & M32, "size": size, "pc": pc, "sym": self.sym(pc),
                                      "region": "emulator trampolines", "frame": self.frame_index})

    def game_write(self, addr, data, via="write"):
        self._in_game_write = True
        try:
            self.mem.write(addr, data)
        finally:
            self._in_game_write = False

    def _syscall360(self, cpu):
        n = cpu.r[0] & M32
        self.syscall_counts[n] = self.syscall_counts.get(n, 0) + 1
        self.warn_once(f"menu made a system call (sc, r0={n:#x}): hypervisor calls are not emulated (returned 0)")
        cpu.r[3] = 0

    # ------------------------------------------------------------------ naming
    def sym(self, addr):
        addr &= M32
        m = getattr(self, "module", None)
        if m is not None and m.contains(addr):
            return f"{m.name}:{addr:#x}"
        if getattr(self, "exe", None) is not None and any(s <= addr < e for s, e in self.exe.text_ranges):
            return f"game:{addr:#x}"
        if KCODE <= addr < KCODE + KCODE_SIZE:
            for k, a in self._hle_by_key.items():
                if a == addr and k[0] == "imp":
                    return export_name(k[1], k[2])
        return f"{addr:#x}"

    def add_draw(self, cmd, caller):
        caller &= M32
        cmd.caller = caller                 # 360 tools load XEX images at their base: keep absolute addresses
        cmd.caller_sym = self.sym(caller)
        cmd.seq = len(self.frame_draws)
        self.frame_draws.append(cmd)

    # ------------------------------------------------------------------ threads
    def create_thread360(self, start, param, stack_size=0, startup=0, suspended=False, name=None, args=None):
        stack_size = max(0x4000, min(stack_size or self.module.stack_size or 0x10000, 0x80000))
        top = self._alloc_stack(stack_size)
        tid = 0x10 + 4 * len(self.threads)
        if args is None:
            args = (start, param) if startup else (param,)
        entry = startup or start
        t = X360Thread(tid, name or f"thread{len(self.threads)}", entry, 0, args[0] if args else 0, top, stack_size,
                       wake_us=self.clock_us, args=tuple(args))
        t.state = "suspended" if suspended else "ready"
        m = self.mem
        slot_count, raw_addr, data_size, raw_size = self.module.tls
        slots = slot_count or 1024
        t.tls_static = self.kalloc(slots * 4 + data_size)
        t.tls_dynamic = t.tls_static + data_size
        if data_size and raw_addr:
            m.write(t.tls_static, m.read(raw_addr, raw_size))
        t.pcr = self.kalloc(0x300)
        t.kthread = self.kalloc(0x200)
        m.w32(t.pcr + 0x00, t.tls_static)
        m.w32(t.pcr + 0x30, t.pcr)
        m.w32(t.pcr + 0x70, top + 0x80)
        m.w32(t.pcr + 0x74, top + 0x80 - stack_size)
        m.w32(t.pcr + 0x100, t.kthread)
        m.w32(t.kthread + 0x5C, top + 0x80)
        m.w32(t.kthread + 0x68, t.tls_static)
        m.w32(t.kthread + 0x14C, tid)
        t.handle = self.new_handle({"type": "thread", "thread": t})
        self.threads.append(t)
        self.log_line(f"thread created: {t.name} entry={self.sym(entry)} stack={stack_size:#x}"
                      + (" (suspended)" if suspended else ""))
        return t

    def thread_by_handle(self, h):
        o = self.handles.get(h)
        return o["thread"] if o and o.get("type") == "thread" else None

    def thread_by_kthread(self, kt):
        for t in self.threads:
            if t.kthread == kt:
                return t
        return None

    def resume_thread(self, t):
        if t.state == "suspended":
            t.state = "ready"
            t.wake_us = self.clock_us

    def _thread_return(self, cpu):
        raise ThreadExit(cpu.r[3] & M32)

    def _run_thread(self, t, budget):
        cpu = self.cpu
        outer = cpu.snapshot()
        self.cur = t
        start_steps = cpu.steps
        try:
            if not t.started:
                t.started = True
                cpu.r = [0] * 32
                cpu.f = [0.0] * 32
                cpu.r[1] = t.stack_top
                for i, a in enumerate(t.args[:8]):
                    cpu.r[3 + i] = a & 0xFFFFFFFFFFFFFFFF
                cpu.r[13] = t.pcr
                cpu.lr = self.thread_ret
                pc = t.entry
            else:
                cpu.restore(t.regs)
                pc = t.resume_pc
            t.wakes += 1
            try:
                self._run_demand(pc, 0xFFFFFFFC, budget)
            except Yield as y:
                t.resume_pc = cpu.lr & M32
                cpu.r[3] = y.result
                t.regs = cpu.snapshot()
                t.state, t.wake_us = "sleeping", y.wake_us
            except ThreadExit as x:
                t.state, t.exit_code = "exited", x.code
                self.log_line(f"thread exited: {t.name} ({x.code})")
            except StepLimit:
                t.resume_pc = cpu.pc & M32
                t.regs = cpu.snapshot()
                t.state, t.wake_us = "sleeping", self.clock_us + 1000
            except (CPUError, MemoryFault) as e:
                fpc = (getattr(e, "pc", None) or cpu.pc) & M32
                t.state, t.error = "faulted", f"{e} (in {self.sym(fpc)})"
                self.faults.append({"pc": fpc, "sym": self.sym(fpc), "msg": str(e), "frame": self.frame_index,
                                    "thread": t.name})
                self.warn(f"thread {t.name} faulted: {t.error}")
        finally:
            t.steps += cpu.steps - start_steps
            self.cur = None
            cpu.restore(outer)

    def guest_call(self, entry, toc=0, args=(), stack=None, max_steps=30_000_000):
        cpu = self.cpu
        saved = cpu.snapshot()
        try:
            sp = ((stack or self.frame_stack_top) - 0x200) & ~0xF
            self.mem.w64(sp, 0)
            for i, v in enumerate(args):
                cpu.r[3 + i] = v & 0xFFFFFFFFFFFFFFFF
            cpu.r[1] = sp
            cpu.r[13] = self._frame_pcr()
            cpu.lr = MAGIC_RET
            self._run_demand(entry, MAGIC_RET, max_steps)
            return cpu.r[3]
        finally:
            steps = cpu.steps
            cpu.restore(saved)
            cpu.steps = steps

    def _frame_pcr(self):
        """The game's main (render) thread context for per-frame calls."""
        if not hasattr(self, "_main_thread"):
            self._main_thread = self.create_thread360(0, 0, 0x10000, name="game main thread (frame calls)")
            self._main_thread.state = "exited"
        return self._main_thread.pcr

    # ------------------------------------------------------------------ input
    def write_xinput_state(self, p):
        pad = self.pad
        b = 0
        for flag, bit in XINPUT.items():
            if pad.buttons & flag:
                b |= bit
        lt = 0xFF if pad.buttons & Button.L2 else 0
        rt = 0xFF if pad.buttons & Button.R2 else 0

        def axis(v, invert=False):
            x = (v - 0x80) * 256
            if invert:
                x = -x
            return max(-32768, min(32767, x))
        state = (b, lt, rt, pad.lx, pad.ly, pad.rx, pad.ry)
        if state != self._last_pad:
            self._last_pad = state
            self.packet += 1
        self.mem.write(p, struct.pack(">IHBBhhhh", self.packet, b, lt, rt, axis(pad.lx), axis(pad.ly, True),
                                      axis(pad.rx), axis(pad.ry, True)))

    # ------------------------------------------------------------------ boot and frames
    def boot(self, max_virtual_seconds=None, settle_seconds=5.0) -> BootReport:
        max_virtual_seconds = max_virtual_seconds or self.cfg.max_boot_seconds or 120
        t0 = time.perf_counter()
        steps0 = self.cpu.steps
        errors = []
        x = self.module
        if x.entry:
            self.create_thread360(x.entry, 0, 0x10000, name="DllMain", args=(self.menu_ldr, 1, 0))
        else:
            errors.append("module has no entry point")
        deadline = self.clock_us + int(max_virtual_seconds * 1_000_000)
        last_patch_count, last_change = 0, self.clock_us
        wakes_at_change = {}
        while self.clock_us < deadline:
            step_to = min(deadline, self.clock_us + 250_000)
            self._schedule_until(step_to)
            if self.clock_us < step_to:
                self.clock_us = step_to
            changed = len(self.patches) != last_patch_count
            if changed:
                last_patch_count, last_change = len(self.patches), self.clock_us
                wakes_at_change = {t.tid: t.wakes for t in self.threads}
            live = [t for t in self.threads if t.state in ("ready", "sleeping")]
            if not live:
                break
            if self.detours and not changed and self.clock_us - last_change > settle_seconds * 1_000_000 and all(
                    t.wakes - wakes_at_change.get(t.tid, 0) >= 3 or t.wake_us > deadline for t in live):
                break
        for t in self.threads:
            if t.state == "faulted":
                errors.append(f"thread {t.name}: {t.error}")
        self.booted = True
        hint = self.profile.menu_hints.get(x.name.lower(), {}) or self.profile.menu_hints.get(
            os.path.basename(self.path).lower(), {})
        rep = BootReport(
            module=x.name, path=self.path, core=CORE, ok=bool(self.detours) and not errors,
            virtual_ms=(self.clock_us - 1_000_000) // 1000, wall_ms=(time.perf_counter() - t0) * 1000,
            instructions=self.cpu.steps - steps0,
            threads=[(t.name, t.state, self.sym(t.entry), t.steps) for t in self.threads],
            detours=[(a, p.target, p.target_sym) for a, p in sorted(self.detours.items())],
            patches=[(p.addr, p.size, p.via) for p in self.patches],
            unresolved_imports=sorted({f"{i.library}:{i.name}" for i in x.imports if not i.resolved}),
            unhandled_calls=self.unhandled,
            warnings=list(self.warnings), errors=errors, log=list(self.log[-200:]), hint=hint)
        self.boot_report = rep
        return rep

    def _frame_calls(self):
        """Known per-frame calls from the profile (only if the menu hooked them), then auto-discovered ones."""
        calls = []
        known = set()
        for fc in self.profile.frame_calls:
            entry = fc.entry(self) if callable(fc.entry) else fc.entry
            if not entry:
                continue
            known.add(entry)
            if fc.when == "hooked" and entry not in self.detours:
                continue
            calls.append((fc.name, entry, fc.args, fc.kind))
        if self.profile.auto_render:
            for a in sorted(self.detours):
                if a in known or self.stub_range[0] <= a < self.stub_range[1]:
                    continue
                if a in self.game_hle:          # a detoured engine function the profile emulates (a draw call):
                    continue                    # the menu calls it, it is not a frame entry point
                st = self._probe.setdefault(a, {"frames": 0, "draws": 0, "faults": 0})
                if st["faults"] >= 2:
                    continue
                if st["frames"] >= self.profile.probe_frames and st["draws"] == 0:
                    continue
                calls.append((f"hook@{a:#x}", a, (0, 0, 0, 0), "probe"))
        return calls

    def frame(self, pad: PadState = None) -> Frame:
        if not self.booted:
            self.boot()
        if pad is not None:
            self.pad = pad
        t0 = time.perf_counter()
        steps0 = self.cpu.steps
        self.frame_draws = []
        self._frame_log = []
        self._frame_warn = []
        for hk in self.frame_start_hooks:
            hk(self)
        errs = []
        cpu = self.cpu
        for name, entry, args, kind in self._frame_calls():
            args = tuple(self.pad_buf if a == "PAD" else a for a in args)
            if kind == "pad":
                self.write_xinput_state(self.pad_buf)
            n0 = len(self.frame_draws)
            try:
                for i in range(1, 9):
                    cpu.f[i] = 0.0
                self.guest_call(entry, 0, args)
            except (CPUError, MemoryFault, Yield, ThreadExit) as e:
                fpc = (getattr(e, "pc", None) or cpu.pc) & M32
                err = f"{name}: {e} (pc {self.sym(fpc)})"
                if kind == "probe":
                    self._probe[entry]["faults"] += 1
                    self.log_line("probe " + err)
                else:
                    errs.append(err)
                    self.faults.append({"pc": fpc, "sym": self.sym(fpc), "msg": str(e), "frame": self.frame_index,
                                        "thread": name})
                    self.warn(err)
            if kind == "probe":
                st = self._probe[entry]
                st["frames"] += 1
                st["draws"] += len(self.frame_draws) - n0
        for hk in self.frame_end_hooks:
            hk(self)
        for d in self.frame_draws:
            if d.kind == "raw":
                self.warn_once(f"{d.material} written directly by the menu (not drawn)")
        self.frame_draws = [d for d in self.frame_draws if d.kind not in ("pending", "raw")]
        for i, d in enumerate(self.frame_draws):
            d.seq = i
        end = self.clock_us + self.frame_us
        self._schedule_until(end, budget=5_000_000, max_slices=200)
        self.clock_us = end
        f = Frame(self.frame_index, self.clock_us // 1000, list(self.frame_draws), self._frame_log, self._frame_warn,
                  self.cpu.steps - steps0, (time.perf_counter() - t0) * 1000, *self.profile.screen,
                  error="; ".join(errs) if errs else None, platform="x360")
        del self._frame_log, self._frame_warn
        self.frame_index += 1
        return f

    def reload(self):
        pad = self.pad
        self._load()
        self.pad = pad
        return self.boot()

    def prx_addr(self, image_addr):
        return image_addr

    @property
    def render_hooks(self):
        """Detours the auto-discovery found drawing (address -> draws so far)."""
        return {a: st["draws"] for a, st in self._probe.items() if st["draws"]}
