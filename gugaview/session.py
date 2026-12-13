"""Session: load a menu (PRX/SPRX) into a simulated BO2 process, boot it, and run game frames that return draw lists."""
from __future__ import annotations

import importlib
import os
import random
import shutil
import struct
import tempfile
import time
from dataclasses import dataclass, field

from .hle import imports as hle_imports
from .hle import syscalls as hle_syscalls
from .hle.nids import name_of
from .hle.threads import Thread, ThreadExit, Yield
from .hle.vfs import VFS
from .loader.elf import load_executable
from .loader.prx import is_prx, load_prx
from .loader.self import decrypt, is_sce
from .model import DrawCmd, Frame, PadState

from .core.cpu import CPU, CPUError, HOOK_JUMP, MAGIC_RET, StepLimit
from .core.memory import Memory, MemoryFault

CORE = "core"

M32 = 0xFFFFFFFF
DEMAND_LO, DEMAND_HI = 0x10000000, 0x40000000   # game runtime heap / RSX-mapped area: zero pages on demand
FRAME_US = 16_667
BLR = 0x4E800020


# ---------------------------------------------------------------------- small helpers
class Heap:
    """Bump allocator with per-size free lists. Deterministic addresses help diffs between runs."""

    def __init__(self, mem, start, size, name):
        mem.map(start, size, name, "rw")
        self.mem, self.start, self.end, self.top = mem, start, start + size, start
        self.sizes = {}
        self.free_lists = {}

    def alloc(self, n, align=16):
        n = max(16, (n + 15) & ~15)
        fl = self.free_lists.get(n)
        if fl and align <= 16:
            a = fl.pop()
            self.mem.write(a, bytes(n))
            self.sizes[a] = n
            return a
        a = (self.top + align - 1) & ~(align - 1)
        if a + n > self.end:
            raise MemoryError(f"guest heap exhausted ({self.end - self.start:#x} bytes)")
        self.top = a + n
        self.sizes[a] = n
        return a

    def free(self, a):
        n = self.sizes.pop(a, None)
        if n:
            self.free_lists.setdefault(n, []).append(a)


@dataclass
class Patch:
    addr: int
    size: int
    via: str
    data: bytes
    target: int = 0            # decoded jump target (handler code) if this is a detour
    target_sym: str = ""


@dataclass
class BootReport:
    module: str
    path: str
    core: str
    ok: bool
    virtual_ms: int
    wall_ms: float
    instructions: int
    threads: list = field(default_factory=list)
    detours: list = field(default_factory=list)          # (game addr, handler addr, symbol)
    patches: list = field(default_factory=list)          # (game addr, size, via)
    unresolved_imports: list = field(default_factory=list)
    unhandled_calls: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    log: list = field(default_factory=list)
    hint: dict = field(default_factory=dict)

    def summary(self):
        return (f"{self.module}: {'OK' if self.ok else 'FAILED'} boot {self.virtual_ms / 1000:.1f}s virtual "
                f"({self.wall_ms / 1000:.1f}s wall, {self.instructions / 1e6:.1f}M insns), {len(self.detours)} detours, "
                f"{len(self.patches)} patches, {len(self.unresolved_imports)} unresolved imports"
                + (f", errors: {self.errors[0]}" if self.errors else ""))


class _Cfg:
    def __init__(self, cfg):
        self._c = cfg

    def __getattr__(self, k):
        c = self._c
        if c is None:
            return None
        if isinstance(c, dict):
            return c.get(k)
        return getattr(c, k, None)


# ---------------------------------------------------------------------- session
class Session:
    def __init__(self, path, game="bo2_119", config=None):
        self.path = os.path.abspath(path)
        self.game = game
        self.cfg = _Cfg(config)
        self.profile = importlib.import_module(f".game.{game}", __package__).PROFILE
        self.pad = PadState()
        self.rng = random.Random(1234)
        self.player_name = self.cfg.player_name or "GugaView"
        self.fps = self.cfg.fps or 60
        self.frame_us = int(1_000_000 / self.fps)
        self._vfs_root = None
        self._load()

    # ------------------------------------------------------------------ loading
    def _read_input(self):
        data = open(self.path, "rb").read()
        if is_sce(data):
            data = decrypt(data, self.cfg.scetool_path, os.path.basename(self.path), self.cfg.scetool_wsl_distro)
        return data

    def _load(self):
        self.mem = mem = Memory()
        self.cpu = cpu = CPU(mem)
        self.log = []
        self._tty_buf = ""
        self.notifications = []
        self.warnings = []
        self._warned = set()
        self.unhandled_map = {}
        self.patches = []
        self.detours = {}                 # game function addr -> Patch
        self._patched_ranges = []         # merged [start, end)
        self._continuations = {}          # addr -> epilogue info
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
        self.faults = []                 # {pc, sym, msg, frame, thread}
        self.guard_writes = []           # {addr, size, pc, sym, region}
        self._in_game_write = False
        self._loading = True

        # Synthetic EBOOT: a stand-in executable the game profile builds itself (no game code or data copied
        # from the real EBOOT), used when the visitor has no game file or when forced with
        # GUGAVIEW_SYNTH=1 / config "synthetic_eboot": true. A profile opts in by defining
        # synthetic_eboot(cfg) -> bytes (an ELF64 image the normal loader accepts).
        extra = getattr(self.cfg._c, "extra", None) or {}
        force_synth = (os.environ.get("GUGAVIEW_SYNTH") == "1" or bool(self.cfg.synthetic_eboot)
                       or bool(extra.get("synthetic_eboot")))
        make_synth = getattr(self.profile, "synthetic_eboot", None)
        eboot = None if force_synth else self.profile.find_eboot(self.cfg)
        self.synthetic = False
        if eboot:
            self.eboot_path = eboot
            self.eboot_data = open(eboot, "rb").read()
        elif callable(make_synth):
            self.synthetic = True
            self.eboot_path = "<synthetic %s>" % self.profile.key
            self.eboot_data = make_synth(self.cfg)
        else:
            raise FileNotFoundError(f"no EBOOT.elf for {self.profile.title}: set eboot_path in the config "
                                    f"or GUGAVIEW_EBOOT (decrypted {self.profile.title_id} EBOOT)")
        self.exe = load_executable(mem, self.eboot_path, self.eboot_data)
        if self.cfg.null_page is not False and not mem.is_mapped(0, 1) and self.exe.start >= 0x10000:
            # empty game state: menus that follow null game pointers read zeros instead of faulting
            mem.map(0, 0x10000, "null page (zeros)", "rw")
        top = (self.exe.end + 0xFFFFF) & ~0xFFFFF
        L = self.layout = {
            "prx": top,                         # menu image
            "heap": top + 0x00400000,           # 8 MB guest heap (_sys_malloc)
            "game_heap": top + 0x00C00000,      # 1 MB fake engine objects (fonts, materials, dvars, va)
            "stacks": top + 0x00D00000,         # 2 MB thread + frame stacks
            "hle": top + 0x00F00000,            # HLE trampolines and OPDs
            "magic": top + 0x00FFFFF0,
        }
        self.heap = Heap(mem, L["heap"], 0x00800000, "guest heap")
        self.game_heap = Heap(mem, L["game_heap"], 0x00100000, "fake engine objects")
        mem.map(L["stacks"], 0x00200000, "stacks", "rw")
        self._stack_top = L["stacks"] + 0x00200000
        mem.map(L["hle"], 0x000FF000, "hle trampolines", "rx")
        self._hle_next = L["hle"]
        self._hle_by_key = {}
        self.thread_ret = self._new_trampoline("thread_return", self._thread_return)
        self.errno_addr = self.game_heap.alloc(16)
        self.pad_buf = self.game_heap.alloc(0x100)
        self.frame_stack_top = self._alloc_stack(0x40000)

        # EBOOT imports -> HLE (so trampolines that fall back into game import stubs reach our HLE)
        self.eboot_imports = self._resolve_stub_table_from_eboot()
        self.stub_range = self._find_stub_range()

        cpu.syscall = self._syscall
        cpu.time_base = lambda: self.clock_us * 798 // 10
        cpu.stack_top = self.frame_stack_top
        self.profile.install(self)
        for addr, fn in self.game_hle.items():
            cpu.hooks[addr] = self._wrap_game(fn)
        self._rebuild_eboot_range_hooks()

        data = self._read_input()
        if not is_prx(data):
            raise ValueError("input is not a PRX (decrypted ELF type 0xFFA4) or SPRX")
        self.module = load_prx(mem, self.path, data, L["prx"], self._resolve_import)
        for w in self.module.warnings:
            self.warn(w)
        inner_cb = mem.code_write_cb

        def code_write(addr, n, _inner=inner_cb):
            self._on_code_write(addr, n)
            if _inner is not None:
                _inner(addr, n)
        mem.code_write_cb = code_write
        self._loading = False

    def _alloc_stack(self, size):
        self._stack_top -= size
        if self._stack_top < self.layout["stacks"]:
            raise MemoryError("out of thread stack space")
        return self._stack_top + size - 0x80

    # ------------------------------------------------------------------ HLE plumbing
    def _new_trampoline(self, key, fn):
        """Code slot (blr) + OPD {code, 0}; returns the OPD address. The CPU hook runs fn."""
        if key in self._hle_by_key:
            return self._hle_by_key[key]
        code = self._hle_next
        opd = code + 8
        self._hle_next += 16
        self.mem.w32(code, BLR)
        self.mem.w32(opd, code)
        self.mem.w32(opd + 4, 0)
        self.cpu.hooks[code] = fn
        self._hle_by_key[key] = opd
        return opd

    def _resolve_import(self, library, nid, imp=None):
        name = name_of(nid, library)
        if imp is not None:
            imp.name = name
        handler = hle_imports.HANDLERS.get(name)
        resolved = handler is not None

        def call(cpu, _h=handler, _n=name):
            self.current_import = _n
            self.import_calls[_n] = self.import_calls.get(_n, 0) + 1
            if _h is None:
                self.warn_once(f"import {_n} not emulated (returned 0)")
                cpu.r[3] = 0
                return
            _h(self, cpu)
        opd = self._new_trampoline(("imp", library, nid), call)
        if imp is not None:
            imp.resolved = resolved
        return opd

    def _resolve_stub_table_from_eboot(self):
        """Parse the EBOOT's process PRX param (PT 0x60000002) and point its import slots at our HLE."""
        from .loader.elf import parse_segments
        out = []
        for p_type, _f, off, va, _pa, fsz, _msz in parse_segments(self.eboot_data):
            if p_type != 0x60000002 or fsz < 0x20:
                continue
            _size, magic, _ver, _sdk, _les, _lee, lss, lse = struct.unpack_from(">8I", self.eboot_data, off)
            if magic != 0x1B434CEC:
                continue
            a = lss
            m = self.mem
            while a < lse:
                sz = m.u8(a) or 0x2C
                nfunc = m.u16(a + 6)
                libname_p, fnid_t, fstub_t = struct.unpack(">III", m.read(a + 0x10, 12))
                lib = m.cstr(libname_p)
                for i in range(nfunc):
                    nid = m.u32(fnid_t + 4 * i)
                    slot = fstub_t + 4 * i
                    m.w32(slot, self._resolve_import(lib, nid))
                    out.append((lib, nid, slot))
                a += sz
        return out

    def _find_stub_range(self):
        """Import stub code (li r12,0; oris r12,r12,hi; lwz r12,lo(r12); ...) runs natively."""
        lo = hi = None
        for s in self.exe.segments:
            if not s.executable:
                continue
            d = self.eboot_data[s.offset:s.offset + s.filesz]
            i = d.find(b"\x39\x80\x00\x00\x65\x8c")
            while i >= 0:
                if i % 4 == 0 and d[i + 8:i + 10] == b"\x81\x8c":
                    va = s.vaddr + i
                    lo = va if lo is None else min(lo, va)
                    hi = va + 0x38 if hi is None else max(hi, va + 0x38)
                i = d.find(b"\x39\x80\x00\x00\x65\x8c", i + 4)
        return (lo, hi) if lo is not None else (0, 0)

    def _wrap_game(self, fn):
        def h(cpu):
            fn(self, cpu)
        return h

    def _rebuild_eboot_range_hooks(self):
        """Every EBOOT text address is a stubbed game function, except import stubs and menu-patched bytes."""
        holes = sorted([self.stub_range] + list(self.profile.native) + self._patched_ranges)
        hooks = []
        for start, end in self.exe.text_ranges:
            cur = start
            for hs, he in holes:
                if he <= cur or hs >= end:
                    continue
                if hs > cur:
                    hooks.append((cur, hs, self._unknown_game_call))
                cur = max(cur, he)
            if cur < end:
                hooks.append((cur, end, self._unknown_game_call))
        self.cpu.range_hooks = hooks

    def _unknown_game_call(self, cpu):
        pc = cpu.pc & M32
        lr = cpu.lr & M32
        e = self.unhandled_map.get(pc)
        if e is None:
            e = self.unhandled_map[pc] = {"addr": pc, "count": 0, "caller": lr, "caller_sym": self.sym(lr),
                                          "args": [cpu.r[i] & M32 for i in range(3, 7)]}
        e["count"] += 1
        cpu.r[3] = 0
        cpu.f[1] = 0.0

    # ------------------------------------------------------------------ guest memory writes into the game
    def game_write(self, addr, data, via="write"):
        mem = self.mem
        self._in_game_write = True
        try:
            mem.write(addr, data)
        finally:
            self._in_game_write = False
        try:
            self.cpu.invalidate(addr, len(data))
        except Exception:  # noqa: BLE001
            pass
        if not any(s <= addr < e for s, e in self.exe.text_ranges):
            return
        p = Patch(addr, len(data), via, bytes(data))
        self.patches.append(p)
        self._merge_patch(addr, addr + len(data))

    def _merge_patch(self, start, end):
        rs = self._patched_ranges + [(start, end)]
        rs.sort()
        merged = []
        for s, e in rs:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        self._patched_ranges = merged
        # (re)install continuation hooks at the end of every multi-instruction patch (detour trampolines return there)
        for k in list(self._continuations):
            self.cpu.hooks.pop(k, None)
        self._continuations.clear()
        self.detours.clear()
        for s, e in merged:
            tgt = self._decode_jump(s, e)
            if not tgt or any(ts <= tgt < te for ts, te in self.exe.text_ranges):
                continue
            p = Patch(s, e - s, "merged", self.mem.read(s, e - s), tgt, self.sym(tgt))
            self.detours[s] = p
            if self.stub_range[0] <= e < self.stub_range[1]:
                continue                      # trampoline continues inside import stub code: run it natively
            if s in self.game_hle:
                self.warn_once(f"menu detoured an emulated engine function at {s:#x} ({self.sym(tgt)})")
            info = self._analyze_prologue(s, e)
            self._continuations[e] = info
            self.cpu.hooks[e] = self._make_continuation(s, e, info)
        self._rebuild_eboot_range_hooks()

    def _decode_jump(self, s, e):
        """Decode lis/addis/ori/addi/lwz/mtctr/bctr or b sequences at the start of a patch -> target code address."""
        regs = {}
        a = s
        while a < e:
            w = self.mem.u32(a)
            op = w >> 26
            rt, ra, imm = (w >> 21) & 31, (w >> 16) & 31, w & 0xFFFF
            simm = imm - 0x10000 if imm & 0x8000 else imm
            if op == 15:                                   # addis / lis
                regs[rt] = ((0 if ra == 0 else regs.get(ra, 0)) + (simm << 16)) & M32
            elif op == 14:                                 # addi / li
                regs[rt] = ((0 if ra == 0 else regs.get(ra, 0)) + simm) & M32
            elif op == 24:                                 # ori
                regs[ra] = regs.get(rt, 0) | imm
            elif op == 25:                                 # oris
                regs[ra] = regs.get(rt, 0) | (imm << 16)
            elif op == 32:                                 # lwz
                try:
                    regs[rt] = self.mem.u32(((0 if ra == 0 else regs.get(ra, 0)) + simm) & M32)
                except Exception:  # noqa: BLE001
                    return 0
            elif op == 31 and ((w >> 1) & 0x3FF) == 467 and ((w >> 11) & 0x3FF) == 0x120:   # mtctr
                regs["ctr"] = regs.get(rt, 0)
            elif op == 19 and ((w >> 1) & 0x3FF) == 528:   # bcctr
                return regs.get("ctr", 0)
            elif op == 18:                                 # b
                li = w & 0x03FFFFFC
                if li & 0x02000000:
                    li -= 0x04000000
                return (li if w & 2 else a + li) & M32
            a += 4
        return 0

    def _analyze_prologue(self, s, e):
        """Undo what the original first instructions (now copied into the menu's trampoline) did to the stack."""
        info = {"frame": 0, "lr_off": None, "gprs": {}, "fprs": {}, "bl": False}
        r0_is_lr = False
        for a in range(s, e, 4):
            off = self._eboot_file_off(a)
            if off is None:
                break
            w = struct.unpack_from(">I", self.eboot_data, off)[0]
            op = w >> 26
            rt, ra, imm = (w >> 21) & 31, (w >> 16) & 31, w & 0xFFFF
            simm = imm - 0x10000 if imm & 0x8000 else imm
            if op == 62 and ra == 1 and rt == 1 and (w & 3) == 1:          # stdu r1,-X(r1)
                info["frame"] = -((imm & 0xFFFC) - 0x10000) if imm & 0x8000 else -(imm & 0xFFFC)
            elif op == 37 and ra == 1 and rt == 1:                       # stwu r1,-X(r1)
                info["frame"] = -simm
            elif w == 0x7C0802A6:                                        # mflr r0
                r0_is_lr = True
            elif op == 62 and ra == 1 and (w & 3) == 0:                  # std rT, d(r1)
                d = simm & ~3
                if rt == 0 and r0_is_lr:
                    info["lr_off"] = d
                elif rt >= 14:
                    info["gprs"][rt] = d
            elif op == 54 and ra == 1:                                   # stfd fT, d(r1)
                if rt >= 14:
                    info["fprs"][rt] = simm
            elif op == 18 and w & 1:                                     # bl
                info["bl"] = True
        return info

    def _eboot_file_off(self, va):
        for sg in self.exe.segments:
            if sg.vaddr <= va < sg.vaddr + sg.filesz:
                return sg.offset + va - sg.vaddr
        return None

    def _make_continuation(self, s, e, info):
        def cont(cpu):
            sp = cpu.r[1] & M32
            if info["lr_off"] is not None:
                ret = self.mem.u64((sp + info["lr_off"]) & M32) & M32
            else:
                ret = cpu.lr & M32
            for reg, off in info["gprs"].items():
                cpu.r[reg] = self.mem.u64((sp + off) & M32)
            for reg, off in info["fprs"].items():
                cpu.f[reg] = self.mem.f64((sp + off) & M32)
            cpu.r[1] = (sp + info["frame"]) & 0xFFFFFFFFFFFFFFFF
            cpu.r[3] = 0
            if s in self.game_hle:                      # the menu wrapped an emulated function: run its HLE now
                cpu.lr = ret
                self.game_hle[s](self, cpu)
            cpu.pc = ret
            cpu.lr = ret
            return HOOK_JUMP
        return cont

    def _on_code_write(self, addr, size):
        """Called by memory for writes to pages holding executed code. Flags writes into game code that did not
        come through a debug/PS3MAPI write, and writes into the HLE trampolines (stray pointers)."""
        if self._loading or self._in_game_write:
            return
        region = None
        if any(s <= addr < e for s, e in self.exe.text_ranges):
            region = "game code"
        elif self.layout["hle"] <= addr < self.layout["hle"] + 0x100000:
            region = "emulator trampolines"
        if region is None or len(self.guard_writes) > 500:
            return
        pc = self.cpu.pc & M32
        self.guard_writes.append({"addr": addr & M32, "size": size, "pc": pc, "sym": self.sym(pc),
                                  "region": region, "frame": self.frame_index})

    # ------------------------------------------------------------------ syscalls, logging
    def _syscall(self, cpu):
        hle_syscalls.handle(self, cpu)

    def tty(self, text):
        self._tty_buf += text
        while "\n" in self._tty_buf:
            line, self._tty_buf = self._tty_buf.split("\n", 1)
            self.log_line("tty: " + line)

    def log_line(self, line):
        self.log.append(line)
        if len(self.log) > 5000:
            del self.log[:1000]
        self._frame_log.append(line) if hasattr(self, "_frame_log") else None

    def notify(self, kind, text):
        self.notifications.append((self.clock_us // 1000, kind, text))
        self.log_line(f"[{kind}] {text}")

    def warn(self, msg):
        self.warnings.append(msg)
        self.log_line("warning: " + msg)
        if hasattr(self, "_frame_warn"):
            self._frame_warn.append(msg)

    def warn_once(self, msg):
        if msg not in self._warned:
            self._warned.add(msg)
            self.warn(msg)

    def sym(self, addr):
        addr &= M32
        m = getattr(self, "module", None)
        if m and m.contains(addr):
            return f"{m.name}+{addr - m.base:#x}"
        if any(s <= addr < e for s, e in self.exe.text_ranges):
            return f"game:{addr:#x}"
        return f"{addr:#x}"

    def config_fonts(self):
        return {k.lower(): v for k, v in (self.cfg.fonts or {}).items()}

    def config_dvars(self):
        return {k.lower(): v for k, v in (self.cfg.dvars or {}).items()}

    def add_draw(self, cmd: DrawCmd, caller):
        caller &= M32
        cmd.caller = self.module.image_addr(caller) if self.module.contains(caller) else caller
        cmd.caller_sym = self.sym(caller)
        cmd.seq = len(self.frame_draws)
        self.frame_draws.append(cmd)

    # ------------------------------------------------------------------ threads
    def current_tid(self):
        return self.cur.tid if self.cur else 0x01000000

    def create_thread(self, opd, arg, prio, stack_size, name):
        entry, toc = self.mem.u32(opd), self.mem.u32(opd + 4)
        stack_size = max(0x4000, min(stack_size or 0x10000, 0x80000))
        top = self._alloc_stack(stack_size)
        t = Thread(0x01000010 + len(self.threads), name or f"thread{len(self.threads)}", entry, toc, arg, top,
                   stack_size, prio, wake_us=self.clock_us)
        self.threads.append(t)
        self.log_line(f"thread created: {t.name} entry={self.sym(entry)} stack={stack_size:#x}")
        return t

    def maybe_yield(self, us):
        if self.cur is not None:
            raise Yield(wake_us=self.clock_us + max(1, int(us)), result=0)
        # called outside a thread (frame path): sleeping is not possible; continue immediately

    def _thread_return(self, cpu):
        raise ThreadExit(cpu.r[3])

    def call_opd(self, opd, *args):
        return self.cpu.call(self.mem.u32(opd), self.mem.u32(opd + 4), args)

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
                cpu.r[2] = t.toc
                cpu.r[3] = t.arg
                cpu.r[13] = 0
                cpu.lr = self.mem.u32(self.thread_ret)
                pc = t.entry
            else:
                cpu.restore(t.regs)
                pc = t.resume_pc
            t.wakes += 1
            try:
                self._run_demand(pc, 0xFFFFFFFC, budget)
            except Yield as y:
                t.resume_pc = ((cpu.pc + 4) if self._in_sc(cpu) else cpu.lr) & M32
                cpu.r[3] = y.result
                t.regs = cpu.snapshot()
                t.state, t.wake_us = "sleeping", y.wake_us
            except ThreadExit as x:
                t.state, t.exit_code = "exited", x.code
                self.log_line(f"thread exited: {t.name} ({x.code})")
            except StepLimit:
                t.resume_pc = cpu.pc & M32
                t.regs = cpu.snapshot()
                t.state, t.wake_us = "sleeping", self.clock_us + 1000     # busy loop: let time pass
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

    def _demand_map(self, e):
        """Map a zero page for a fault in the game's runtime memory. Returns True if the access can be retried."""
        a = e.addr & M32
        if not (DEMAND_LO <= a < DEMAND_HI) or len(self.demand_pages) >= 2048:
            return False
        for addr in {a & ~0xFFFF, (a + max(1, e.size) - 1) & ~0xFFFF}:
            if not self.mem.is_mapped(addr, 1):
                self.mem.map(addr, 0x10000, "game runtime memory (zero, on demand)", "rw")
                self.demand_pages.append(addr)
        return True

    def _run_demand(self, pc, stop, budget):
        """cpu.run that maps zero pages for faults in game runtime memory and retries the faulting instruction."""
        cpu = self.cpu
        left = budget
        while True:
            s0 = cpu.steps
            try:
                return cpu.run(pc, stop, max(1, left))
            except MemoryFault as e:
                left -= cpu.steps - s0
                if left <= 0 or not self._demand_map(e):
                    raise
                pc = e.pc

    def guest_call(self, entry, toc, args=(), stack=None, max_steps=30_000_000):
        """Like cpu.call, with demand paging. Registers are restored afterwards; returns r3."""
        cpu = self.cpu
        saved = cpu.snapshot()
        try:
            sp = ((stack or self.frame_stack_top) - 0x200) & ~0xF
            self.mem.w64(sp, 0)
            for i, v in enumerate(args):
                cpu.r[3 + i] = v & 0xFFFFFFFFFFFFFFFF
            cpu.r[1] = sp
            cpu.r[2] = toc
            cpu.lr = MAGIC_RET
            self._run_demand(entry, MAGIC_RET, max_steps)
            return cpu.r[3]
        finally:
            steps = cpu.steps
            cpu.restore(saved)
            cpu.steps = steps

    def _in_sc(self, cpu):
        try:
            return self.mem.u32(cpu.pc & M32) == 0x44000002
        except Exception:  # noqa: BLE001
            return False

    def _schedule_until(self, until_us, budget=20_000_000, max_slices=100_000):
        slices = 0
        while slices < max_slices:
            live = [t for t in self.threads if t.state in ("ready", "sleeping")]
            if not live:
                return
            t = min(live, key=lambda x: (x.wake_us, x.prio))
            if t.wake_us > until_us:
                return
            if t.wake_us > self.clock_us:
                self.clock_us = t.wake_us
            t.state = "ready"
            self._run_thread(t, budget)
            slices += 1

    # ------------------------------------------------------------------ public API
    def boot(self, max_virtual_seconds=None, settle_seconds=5.0) -> BootReport:
        max_virtual_seconds = max_virtual_seconds or self.cfg.max_boot_seconds or 120
        t0 = time.perf_counter()
        steps0 = self.cpu.steps
        errors = []
        if self.module.module_start:
            ms = self.create_thread(self.module.module_start, 0, 1000, 0x10000, "module_start")
            ms.wake_us = self.clock_us
        else:
            errors.append("module has no module_start export")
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
        hint = self.profile.menu_hints.get(self.module.name, {})
        rep = BootReport(
            module=self.module.name, path=self.path, core=CORE, ok=bool(self.detours) and not errors,
            virtual_ms=(self.clock_us - 1_000_000) // 1000, wall_ms=(time.perf_counter() - t0) * 1000,
            instructions=self.cpu.steps - steps0,
            threads=[(t.name, t.state, self.sym(t.entry), t.steps) for t in self.threads],
            detours=[(a, p.target, p.target_sym) for a, p in sorted(self.detours.items())],
            patches=[(p.addr, p.size, p.via) for p in self.patches],
            unresolved_imports=[f"{i.library}:{i.name}" for i in self.module.imports if not i.resolved],
            unhandled_calls=self.unhandled,
            warnings=list(self.warnings), errors=errors, log=list(self.log[-200:]), hint=hint)
        self.boot_report = rep
        return rep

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
        err = None
        errs = []
        cpu = self.cpu
        for fc in self.profile.frame_calls:
            if fc.when == "hooked" and fc.entry not in self.detours:
                continue
            args = tuple(self.pad_buf if a == "PAD" else a for a in fc.args)
            if fc.kind == "pad":
                hle_imports.write_pad_data(self, self.pad_buf)
            try:
                self.guest_call(fc.entry, self.profile.toc, args)
            except (CPUError, MemoryFault, Yield, ThreadExit) as e:
                fpc = (getattr(e, "pc", None) or cpu.pc) & M32
                err = f"{fc.name}: {e} (pc {self.sym(fpc)})"
                errs.append(err)
                self.faults.append({"pc": fpc, "sym": self.sym(fpc), "msg": str(e), "frame": self.frame_index,
                                    "thread": fc.name})
                self.warn(err)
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
                  error="; ".join(errs) if errs else None)
        del self._frame_log, self._frame_warn
        self.frame_index += 1
        return f

    def run_frames(self, n, pad: PadState = None):
        f = None
        for _ in range(n):
            f = self.frame(pad)
        return f

    def reload(self):
        pad = self.pad
        self._load()
        self.pad = pad
        return self.boot()

    @property
    def hooks(self):
        return [(a, p.target, p.target_sym) for a, p in sorted(self.detours.items())]

    @property
    def unhandled(self):
        return sorted(self.unhandled_map.values(), key=lambda e: -e["count"])

    @property
    def time_ms(self):
        return self.clock_us // 1000

    def peek(self, addr, n):
        return self.mem.read(addr & M32, n)

    def poke(self, addr, data):
        self.mem.write(addr & M32, data)
        try:
            self.cpu.invalidate(addr & M32, len(data))
        except Exception:  # noqa: BLE001
            pass

    def prx_addr(self, image_addr):
        """PRX image address (as in IDA/Ghidra, base 0) -> runtime address."""
        return self.module.base + image_addr

    def vfs_root(self):
        return self.fs.root

    @property
    def fs(self):
        if self._vfs_root is None:
            root = self.cfg.vfs_root or tempfile.mkdtemp(prefix="gugaview_hdd_")
            self._vfs_root = VFS(root)
        return self._vfs_root
