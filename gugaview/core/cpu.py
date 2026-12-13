"""Cell PPU (PPC64, big-endian) user-mode interpreter.

Instructions are decoded straight from the instruction word and predecoded per address into small closures
(threaded code): each closure performs one instruction and returns the next pc. Decoded closures are cached
in `cpu.code`; writes to pages holding code (memory notifies us) and hook changes drop stale entries.

Registers: r[] hold unsigned 64-bit ints, f[] Python floats (an integer placed in an FPR by fctiw/fctid/mffs
is kept as the float with that bit pattern, as on hardware), v[] 16-byte `bytes`.
CR is a 32-bit int (field 0 in the top nibble; LT=8 GT=4 EQ=2 SO=1 inside a field). XER is split into
so/ov/ca (+ byte count) with an `xer` property. Effective addresses are truncated to 32 bits.
"""
from __future__ import annotations

import math
import struct

from .memory import MemoryFault, PAGE_BITS

M64 = (1 << 64) - 1
M32 = 0xFFFFFFFF
INF = float("inf")
NAN = float("nan")

MAGIC_RET = 0xFFFFFF00          # call() puts this in LR; run() stops when pc reaches it (never executed)

_F32 = struct.Struct(">f")
_F64 = struct.Struct(">d")
_U64 = struct.Struct(">Q")
_U32 = struct.Struct(">I")
_U16 = struct.Struct(">H")
_4F = struct.Struct(">4f")
_FMA = getattr(math, "fma", None)


class CPUError(Exception):
    def __init__(self, pc, msg):
        self.pc = pc & M32
        self.msg = msg
        super().__init__(f"{msg} at pc={self.pc:#010x}")


class StepLimit(CPUError):
    def __init__(self, pc, limit):
        super().__init__(pc, f"step limit of {limit} instructions reached")


class _Stop(Exception):
    def __init__(self, pc):
        self.pc = pc


HOOK_JUMP = object()    # hook return value: continue at cpu.pc instead of LR
PASS = object()         # hook return value: execute the real instruction at this address instead


# ---------------------------------------------------------------------------- helpers
def s64(x):
    x &= M64
    return x - (1 << 64) if x >> 63 else x


def s32(x):
    x &= M32
    return x - (1 << 32) if x >> 31 else x


def mask64(mb, me):
    """PPC MASK(mb, me), bit 0 = MSB."""
    if mb <= me:
        return ((1 << (64 - mb)) - 1) ^ ((1 << (63 - me)) - 1)
    return ((1 << (64 - mb)) - 1) | (M64 ^ ((1 << (63 - me)) - 1))


def rotl64(x, n):
    n &= 63
    return ((x << n) | (x >> (64 - n))) & M64 if n else x & M64


def f2b(x):
    return _U64.unpack(_F64.pack(x))[0]


def b2f(v):
    return _F64.unpack(_U64.pack(v & M64))[0]


def rnd32(x):
    """Round to single precision (what the *s instructions and stfs do)."""
    try:
        return _F32.unpack(_F32.pack(x))[0]
    except OverflowError:
        return INF if x > 0 else -INF


def fdiv(a, b):
    try:
        return a / b
    except ZeroDivisionError:
        if a != a or a == 0.0:
            return NAN
        return math.copysign(INF, a) * math.copysign(1.0, b)


def fma(a, c, b):
    if _FMA is not None:
        try:
            return _FMA(a, c, b)
        except (ValueError, OverflowError):
            pass
    try:
        return a * c + b
    except OverflowError:
        return NAN


def _sext16(x):
    x &= 0xFFFF
    return x - 0x10000 if x & 0x8000 else x


def _round_mode(x, mode):
    if mode == 0:        # nearest even
        return round(x)
    if mode == 1:        # toward zero
        return math.trunc(x)
    if mode == 2:        # +inf
        return math.ceil(x)
    return math.floor(x)


def _to_int_sat(x, bits, mode):
    lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    if x != x:
        return lo
    if x == INF:
        return hi
    if x == -INF:
        return lo
    v = _round_mode(x, mode)
    return hi if v > hi else lo if v < lo else v


class _HookDict(dict):
    """hooks: setting/removing an entry drops the predecoded instruction at that address."""

    def __init__(self, cpu):
        super().__init__()
        self._cpu = cpu

    def __setitem__(self, k, fn):
        super().__setitem__(k & M32, fn)
        self._cpu.code.pop(k & M32, None)

    def __delitem__(self, k):
        super().__delitem__(k & M32)
        self._cpu.code.pop(k & M32, None)

    def pop(self, k, *d):
        self._cpu.code.pop(k & M32, None)
        return super().pop(k & M32, *d)

    def setdefault(self, k, d=None):
        if (k & M32) not in self:
            self[k] = d
        return self[k & M32]

    def update(self, *a, **kw):
        for k, fn in dict(*a, **kw).items():
            self[k] = fn

    def clear(self):
        for k in list(self):
            self._cpu.code.pop(k, None)
        super().clear()

    def popitem(self):
        k, fn = super().popitem()
        self._cpu.code.pop(k, None)
        return k, fn


class _RangeHooks(list):
    """range_hooks: any change drops every predecoded instruction."""

    def __init__(self, cpu):
        super().__init__()
        self._cpu = cpu

    def _inv(self):
        self._cpu.code.clear()

    def append(self, x):
        super().append(x); self._inv()

    def extend(self, xs):
        super().extend(xs); self._inv()

    def insert(self, i, x):
        super().insert(i, x); self._inv()

    def remove(self, x):
        super().remove(x); self._inv()

    def pop(self, *a):
        x = super().pop(*a); self._inv(); return x

    def clear(self):
        super().clear(); self._inv()

    def __setitem__(self, i, x):
        super().__setitem__(i, x); self._inv()

    def __delitem__(self, i):
        super().__delitem__(i); self._inv()

    def __iadd__(self, xs):
        super().extend(xs); self._inv(); return self


class CPU:
    TB_FREQ = 79_800_000            # Cell time base frequency

    def __init__(self, mem):
        self.mem = mem
        self._r = [0] * 32
        self._f = [0.0] * 32
        self._v = [bytes(16)] * 32
        self.lr = 0
        self.ctr = 0
        self.cr = 0
        self.so = 0
        self.ov = 0
        self.ca = 0
        self.xer_bc = 0
        self.fpscr = 0
        self.vscr = 0x00010000      # NJ set, as the PS3 runs
        self.vrsave = 0
        self.pc = 0
        self.steps = 0
        self.code = {}
        self.reserve = None         # lwarx/ldarx reservation address
        self.stopped = False
        self._stop_req = False
        self._depth = 0
        self.stack_top = None       # default stack top for call() at depth 0 (None: map one on demand)
        self.time_base = lambda: self.steps * 4   # mftb source; the runtime may install a virtual clock
        self._hooks = _HookDict(self)
        self._range_hooks = _RangeHooks(self)
        self.syscall = self._no_syscall
        self.ret_f1 = 0.0
        mem.code_write_cb = self.invalidate
        self._builders = _make_builders(self)

    # ------------------------------------------------------------------ register views (identity is fixed)
    @property
    def r(self):
        return self._r

    @r.setter
    def r(self, vals):
        self._r[:] = [x & M64 for x in vals]

    @property
    def f(self):
        return self._f

    @f.setter
    def f(self, vals):
        self._f[:] = [float(x) for x in vals]

    @property
    def v(self):
        return self._v

    @v.setter
    def v(self, vals):
        self._v[:] = [bytes(x) for x in vals]

    @property
    def hooks(self):
        return self._hooks

    @hooks.setter
    def hooks(self, value):
        if value is not self._hooks:
            self._hooks.clear()
            self._hooks.update(value)

    @property
    def range_hooks(self):
        return self._range_hooks

    @range_hooks.setter
    def range_hooks(self, value):
        if value is not self._range_hooks:
            items = list(value)
            self._range_hooks.clear()
            self._range_hooks.extend(items)

    @property
    def xer(self):
        return (self.so << 31) | (self.ov << 30) | (self.ca << 29) | (self.xer_bc & 0x7F)

    @xer.setter
    def xer(self, x):
        self.so, self.ov, self.ca, self.xer_bc = (x >> 31) & 1, (x >> 30) & 1, (x >> 29) & 1, x & 0x7F

    def cr_field(self, n):
        return (self.cr >> (28 - 4 * n)) & 0xF

    def set_cr_field(self, n, val):
        sh = 28 - 4 * n
        self.cr = (self.cr & ~(0xF << sh) & M32) | ((val & 0xF) << sh)

    def _no_syscall(self, cpu):
        raise CPUError(self.pc, f"syscall {self._r[11]} with no syscall handler installed")

    # ------------------------------------------------------------------ control
    def request_stop(self):
        """From a hook or syscall: make run() return after it, with the resume pc."""
        self._stop_req = True

    def invalidate(self, addr, size=4):
        code = self.code
        if not code:
            return
        a = addr & ~3 & M32
        end = addr + size
        if size > 0x4000 and len(code) < size // 4:
            for k in [k for k in code if a <= k < end]:
                del code[k]
            return
        pop = code.pop
        while a < end:
            pop(a, None)
            a += 4

    def invalidate_all(self):
        self.code.clear()

    def snapshot(self):
        """Register state (for save/restore around nested calls or thread switches)."""
        return (list(self._r), list(self._f), list(self._v), self.lr, self.ctr, self.cr, self.so, self.ov,
                self.ca, self.xer_bc, self.fpscr, self.vscr, self.vrsave, self.pc, self.reserve)

    def restore(self, st):
        (r, f, v, self.lr, self.ctr, self.cr, self.so, self.ov, self.ca, self.xer_bc, self.fpscr, self.vscr,
         self.vrsave, self.pc, self.reserve) = st
        self._r[:] = r
        self._f[:] = f
        self._v[:] = v

    # ------------------------------------------------------------------ decode
    def _decode(self, pc):
        hooks = self.hooks
        if pc in hooks:
            fn = self._hook_closure(pc, hooks[pc])
        else:
            fn = None
            for start, end, h in self.range_hooks:
                if start <= pc < end:
                    fn = self._hook_closure(pc, h)
                    break
            if fn is None:
                fn = self._decode_real(pc)
        self.code[pc] = fn
        return fn

    def _decode_real(self, pc):
        mem = self.mem
        try:
            w = mem.u32(pc)
        except MemoryFault:
            raise CPUError(pc, "instruction fetch from unmapped memory") from None
        mem.code_pages.add(pc >> PAGE_BITS)
        b = self._builders[w >> 26]
        if b is None:
            raise CPUError(pc, f"undecodable instruction {w:08x} (primary opcode {w >> 26})")
        fn = b(w, pc)
        if fn is None:
            raise CPUError(pc, f"unsupported instruction {w:08x} (primary opcode {w >> 26})")
        return fn

    def _hook_closure(self, pc, h):
        cpu = self
        real = []

        def hook():
            cpu.pc = pc
            res = h(cpu)
            if res is None:
                nxt = cpu.lr & 0xFFFFFFFC
            elif res is HOOK_JUMP:
                nxt = cpu.pc & M32
            elif res is PASS:
                if not real:
                    real.append(cpu._decode_real(pc))
                return real[0]()
            else:
                nxt = cpu.lr & 0xFFFFFFFC
            if cpu._stop_req:
                raise _Stop(nxt)
            return nxt
        return hook

    def decode_word(self, w, pc=0):
        """Build (but do not cache) the closure for an instruction word; None if unsupported. For tests/tools."""
        b = self._builders[w >> 26]
        try:
            return b(w, pc) if b else None
        except CPUError:
            return None

    def supports(self, w):
        return self.decode_word(w, 0x10000) is not None

    # ------------------------------------------------------------------ execution
    def run(self, pc, stop, max_steps=50_000_000, trace=None):
        """Run from pc until pc == stop. Returns the pc where it stopped (stop, or a resume pc after
        request_stop()). Raises CPUError / StepLimit / MemoryFault (with .pc set)."""
        code = self.code
        get = code.get
        decode = self._decode
        pc &= M32
        stop &= M32
        n = 0
        lim = max_steps
        self.stopped = False
        self._stop_req = False
        self._depth += 1
        try:
            if trace is None:
                while pc != stop:
                    fn = get(pc)
                    if fn is None:
                        fn = decode(pc)
                    pc = fn()
                    n += 1
                    if n >= lim:
                        raise StepLimit(pc, lim)
            else:
                while pc != stop:
                    trace(pc)
                    fn = get(pc)
                    if fn is None:
                        fn = decode(pc)
                    pc = fn()
                    n += 1
                    if n >= lim:
                        raise StepLimit(pc, lim)
        except _Stop as s:
            pc = s.pc
            self.stopped = True
            self._stop_req = False
        except MemoryFault as e:
            if e.pc is None:
                e.pc = pc
            raise
        finally:
            self._depth -= 1
            self.steps += n
            self.pc = pc
        return pc

    def step(self, pc=None):
        """Execute one instruction at pc (default self.pc); returns and stores the next pc."""
        pc = self.pc if pc is None else pc & M32
        fn = self.code.get(pc) or self._decode(pc)
        self._depth += 1
        try:
            nxt = fn()
        except _Stop as s:
            nxt = s.pc
            self._stop_req = False
        finally:
            self._depth -= 1
        self.steps += 1
        self.pc = nxt
        return nxt

    def call(self, entry, toc=None, args=(), fargs=(), stack=None, max_steps=50_000_000, preserve=True):
        """Call a function: r2 = toc, r3.. = args (more than 8 go to the parameter save area), f1.. = fargs,
        LR = MAGIC_RET. Returns r3 (f1 is left in cpu.ret_f1). With preserve=True every register except the
        results is restored afterwards, so hooks can call back into guest code safely."""
        saved = self.snapshot() if preserve else None
        r = self._r
        if stack is None:
            if self._depth > 0:
                stack = (r[1] - 0x800) & ~0xF & M32
            else:
                stack = self._default_stack()
        nargs = max(8, len(args))
        sp = (stack - (0x30 + 8 * nargs + 0x40)) & ~0xF & M32
        mem = self.mem
        mem.w64(sp, 0)                                  # back chain
        for i, a in enumerate(args):
            if i < 8:
                r[3 + i] = a & M64
            else:
                mem.w64(sp + 0x30 + 8 * i, a)
        for i, x in enumerate(fargs[:13]):
            self._f[1 + i] = float(x)
        r[1] = sp
        if toc is not None:
            r[2] = toc & M64
        self.lr = MAGIC_RET
        try:
            pc = self.run(entry, MAGIC_RET, max_steps)
            if self.stopped:
                raise CPUError(pc, "request_stop() inside call(); use run() for code that must yield")
            ret = r[3]
            self.ret_f1 = self._f[1]
        finally:
            if saved is not None:
                ret_r3, ret_r4, ret_f1 = r[3], r[4], self._f[1]
                steps = self.steps
                self.restore(saved)
                self.steps = steps
                self.last_r4 = ret_r4
                self.ret_f1 = ret_f1
        return ret

    def call_opd(self, opd, args=(), fargs=(), **kw):
        """Call through a function descriptor {entry u32, toc u32}."""
        return self.call(self.mem.u32(opd), self.mem.u32(opd + 4), args, fargs, **kw)

    def _default_stack(self):
        if self.stack_top is not None:
            return self.stack_top
        base, size = 0xD0000000, 0x100000
        if not self.mem.is_mapped(base, size):
            self.mem.map(base, size, "cpu-call-stack", "rw")
        self.stack_top = base + size - 0x100
        return self.stack_top


# ============================================================================ instruction builders
def _make_builders(cpu):
    r = cpu._r
    f = cpu._f
    v = cpu._v
    mem = cpu.mem
    pages_get = mem.pages.get
    code_pages = mem.code_pages
    on_write = mem._on_write
    m_u8, m_u16, m_s16, m_u32, m_s32, m_u64 = mem.u8, mem.u16, mem.s16, mem.u32, mem.s32, mem.u64
    m_f32, m_f64 = mem.f32, mem.f64
    m_w8, m_w16, m_w32, m_w64 = mem.w8, mem.w16, mem.w32, mem.w64
    m_read, m_write = mem.read, mem.write
    u32_from, u64_from = _U32.unpack_from, _U64.unpack_from
    f32_from, f64_from = _F32.unpack_from, _F64.unpack_from
    u32_into, u64_into = _U32.pack_into, _U64.pack_into
    f64_into = _F64.pack_into
    f32_into = _F32.pack_into
    f32_pack, f32_unpack = _F32.pack, _F32.unpack

    def rec(val):
        """Set CR0 from a 64-bit result."""
        val &= M64
        c = 2 if val == 0 else (8 if val >> 63 else 4)
        cpu.cr = (cpu.cr & 0x0FFFFFFF) | ((c | cpu.so) << 28)

    def setcrf(field, c):
        sh = 28 - 4 * field
        cpu.cr = (cpu.cr & ~(0xF << sh) & M32) | ((c | cpu.so) << sh)

    B = [None] * 64

    # ---------------------------------------------------------------- traps
    def trap_cond(to, a, b, word=False):
        if word:
            a, b = a & M32, b & M32
            sa, sb = s32(a), s32(b)
        else:
            sa, sb = s64(a), s64(b)
        return ((to & 16 and sa < sb) or (to & 8 and sa > sb) or (to & 4 and a == b) or
                (to & 2 and a < b) or (to & 1 and a > b))

    def b_tdi(w, pc, word=False):
        to, ra, imm = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4

        def fn():
            if trap_cond(to, r[ra], imm & M64, word):
                raise CPUError(pc, f"trap ({'twi' if word else 'tdi'} {to},r{ra},{imm})")
            return nxt
        return fn
    B[2] = b_tdi
    B[3] = lambda w, pc: b_tdi(w, pc, True)

    # ---------------------------------------------------------------- integer immediates
    def b_mulli(w, pc):
        d, a, imm = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4

        def fn():
            r[d] = (s64(r[a]) * imm) & M64
            return nxt
        return fn
    B[7] = b_mulli

    def b_subfic(w, pc):
        d, a, imm = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        im = imm & M64

        def fn():
            res = ((~r[a]) & M64) + im + 1
            cpu.ca = res >> 64
            r[d] = res & M64
            return nxt
        return fn
    B[8] = b_subfic

    def b_cmpli(w, pc):
        crf, L, a, imm = (w >> 23) & 7, (w >> 21) & 1, (w >> 16) & 31, w & 0xFFFF
        nxt = pc + 4
        sh = 28 - 4 * crf
        keep = ~(0xF << sh) & M32
        m = M64 if L else M32

        def fn():
            x = r[a] & m
            c = 8 if x < imm else (4 if x > imm else 2)
            cpu.cr = (cpu.cr & keep) | ((c | cpu.so) << sh)
            return nxt
        return fn
    B[10] = b_cmpli

    def b_cmpi(w, pc):
        crf, L, a, imm = (w >> 23) & 7, (w >> 21) & 1, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        sh = 28 - 4 * crf
        keep = ~(0xF << sh) & M32
        if L:
            def fn():
                x = r[a]
                if x >> 63:
                    x -= 1 << 64
                c = 8 if x < imm else (4 if x > imm else 2)
                cpu.cr = (cpu.cr & keep) | ((c | cpu.so) << sh)
                return nxt
        else:
            def fn():
                x = r[a] & M32
                if x >> 31:
                    x -= 1 << 32
                c = 8 if x < imm else (4 if x > imm else 2)
                cpu.cr = (cpu.cr & keep) | ((c | cpu.so) << sh)
                return nxt
        return fn
    B[11] = b_cmpi

    def b_addic(w, pc, record=False):
        d, a, imm = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        im = imm & M64

        def fn():
            res = r[a] + im
            cpu.ca = res >> 64
            res &= M64
            r[d] = res
            if record:
                rec(res)
            return nxt
        return fn
    B[12] = b_addic
    B[13] = lambda w, pc: b_addic(w, pc, True)

    def b_addi(w, pc):
        d, a, imm = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if a == 0:
            val = imm & M64

            def fn():
                r[d] = val
                return nxt
        else:
            def fn():
                r[d] = (r[a] + imm) & M64
                return nxt
        return fn
    B[14] = b_addi

    def b_addis(w, pc):
        d, a = (w >> 21) & 31, (w >> 16) & 31
        imm = _sext16(w) << 16
        nxt = pc + 4
        if a == 0:
            val = imm & M64

            def fn():
                r[d] = val
                return nxt
        else:
            def fn():
                r[d] = (r[a] + imm) & M64
                return nxt
        return fn
    B[15] = b_addis

    # ---------------------------------------------------------------- branches
    def b_bc(w, pc):
        bo, bi = (w >> 21) & 31, (w >> 16) & 31
        bd = w & 0xFFFC
        if bd & 0x8000:
            bd -= 0x10000
        aa, lk = (w >> 1) & 1, w & 1
        target = (bd if aa else pc + bd) & M32
        nxt = pc + 4
        return _mk_cond_branch(bo, bi, lambda: target, nxt, lk, pc, const_target=target)

    def _mk_cond_branch(bo, bi, tgt, nxt, lk, pc, const_target=None):
        bit = 1 << (31 - bi)
        want = bool(bo & 8)
        use_ctr = not (bo & 4)
        ctr_zero = bool(bo & 2)
        use_cond = not (bo & 16)
        if const_target is not None and not lk:
            t = const_target
            if not use_ctr and use_cond:
                if want:
                    def fn():
                        return t if cpu.cr & bit else nxt
                else:
                    def fn():
                        return nxt if cpu.cr & bit else t
                return fn
            if not use_ctr and not use_cond:
                return lambda: t
            if use_ctr and not use_cond:
                if ctr_zero:
                    def fn():
                        c = (cpu.ctr - 1) & M64
                        cpu.ctr = c
                        return t if c == 0 else nxt
                else:
                    def fn():
                        c = (cpu.ctr - 1) & M64
                        cpu.ctr = c
                        return t if c else nxt
                return fn

        def fn():
            if use_ctr:
                c = (cpu.ctr - 1) & M64
                cpu.ctr = c
                ok = (c == 0) == ctr_zero
            else:
                ok = True
            if ok and use_cond:
                ok = bool(cpu.cr & bit) == want
            t = tgt()
            if lk:
                cpu.lr = nxt
            return t if ok else nxt
        return fn
    B[16] = b_bc

    def b_sc(w, pc):
        if not (w & 2):
            return None
        nxt = pc + 4

        def fn():
            cpu.pc = pc
            res = cpu.syscall(cpu)
            t = cpu.pc & M32 if res is HOOK_JUMP else nxt
            if cpu._stop_req:
                raise _Stop(t)
            return t
        return fn
    B[17] = b_sc

    def b_b(w, pc):
        li = w & 0x03FFFFFC
        if li & 0x02000000:
            li -= 0x04000000
        aa, lk = (w >> 1) & 1, w & 1
        t = (li if aa else pc + li) & M32
        nxt = pc + 4
        if lk:
            def fn():
                cpu.lr = nxt
                return t
            return fn
        return lambda: t
    B[18] = b_b

    def b_op19(w, pc):
        xo = (w >> 1) & 0x3FF
        nxt = pc + 4
        if xo == 16 or xo == 528:            # bclr / bcctr
            bo, bi, lk = (w >> 21) & 31, (w >> 16) & 31, w & 1
            if xo == 528 and not (bo & 4):
                return None                  # bcctr with CTR decrement is an invalid form
            if xo == 16:
                if bo & 0x14 == 0x14:        # blr / blrl
                    if lk:
                        def fn():
                            t = cpu.lr & 0xFFFFFFFC
                            cpu.lr = nxt
                            return t
                    else:
                        def fn():
                            return cpu.lr & 0xFFFFFFFC
                    return fn
                return _mk_cond_branch(bo, bi, lambda: cpu.lr & 0xFFFFFFFC, nxt, lk, pc)
            if bo & 0x14 == 0x14:            # bctr / bctrl
                if lk:
                    def fn():
                        cpu.lr = nxt
                        return cpu.ctr & 0xFFFFFFFC
                else:
                    def fn():
                        return cpu.ctr & 0xFFFFFFFC
                return fn
            return _mk_cond_branch(bo, bi, lambda: cpu.ctr & 0xFFFFFFFC, nxt, lk, pc)
        if xo == 0:                          # mcrf
            d, s = (w >> 23) & 7, (w >> 18) & 7

            def fn():
                val = (cpu.cr >> (28 - 4 * s)) & 0xF
                sh = 28 - 4 * d
                cpu.cr = (cpu.cr & ~(0xF << sh) & M32) | (val << sh)
                return nxt
            return fn
        if xo == 150:                        # isync
            return lambda: nxt
        crops = {257: lambda a, b: a & b, 449: lambda a, b: a | b, 193: lambda a, b: a ^ b,
                 225: lambda a, b: 1 - (a & b), 33: lambda a, b: 1 - (a | b), 289: lambda a, b: 1 - (a ^ b),
                 129: lambda a, b: a & (1 - b), 417: lambda a, b: a | (1 - b)}
        if xo in crops:
            op = crops[xo]
            bt, ba, bb = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
            mt = 1 << (31 - bt)
            sa, sb = 31 - ba, 31 - bb

            def fn():
                c = cpu.cr
                if op((c >> sa) & 1, (c >> sb) & 1):
                    cpu.cr = c | mt
                else:
                    cpu.cr = c & ~mt & M32
                return nxt
            return fn
        return None
    B[19] = b_op19

    # ---------------------------------------------------------------- rotates (32-bit)
    def b_rlwinm(w, pc):
        s, a, sh, mb, me, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31, (w >> 1) & 31, w & 1
        m = mask64(mb + 32, me + 32)
        nxt = pc + 4
        rsh = 32 - sh
        if mb <= me:                         # result fits in the low word
            if sh == 0:
                def fn():
                    r[a] = r[s] & m
                    if rc:
                        rec(r[a])
                    return nxt
            else:
                def fn():
                    x = r[s] & M32
                    res = ((x << sh) | (x >> rsh)) & m
                    r[a] = res
                    if rc:
                        rec(res)
                    return nxt
        else:
            def fn():
                x = r[s] & M32
                rot = ((x << sh) | (x >> rsh)) & M32
                res = (rot | (rot << 32)) & m
                r[a] = res
                if rc:
                    rec(res)
                return nxt
        return fn
    B[21] = b_rlwinm

    def b_rlwimi(w, pc):
        s, a, sh, mb, me, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31, (w >> 1) & 31, w & 1
        m = mask64(mb + 32, me + 32)
        nm = ~m & M64
        nxt = pc + 4
        rsh = 32 - sh

        def fn():
            x = r[s] & M32
            rot = ((x << sh) | (x >> rsh)) & M32
            res = ((rot | (rot << 32)) & m) | (r[a] & nm)
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn
    B[20] = b_rlwimi

    def b_rlwnm(w, pc):
        s, a, b, mb, me, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31, (w >> 1) & 31, w & 1
        m = mask64(mb + 32, me + 32)
        nxt = pc + 4

        def fn():
            n = r[b] & 31
            x = r[s] & M32
            rot = ((x << n) | (x >> (32 - n))) & M32
            res = (rot | (rot << 32)) & m
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn
    B[23] = b_rlwnm

    # ---------------------------------------------------------------- logical immediates
    def b_logi(w, pc, kind):
        s, a, imm = (w >> 21) & 31, (w >> 16) & 31, w & 0xFFFF
        nxt = pc + 4
        if kind == "ori":
            if s == a and imm == 0:
                return lambda: nxt          # nop
            def fn():
                r[a] = r[s] | imm
                return nxt
        elif kind == "oris":
            im = imm << 16

            def fn():
                r[a] = r[s] | im
                return nxt
        elif kind == "xori":
            def fn():
                r[a] = r[s] ^ imm
                return nxt
        elif kind == "xoris":
            im = imm << 16

            def fn():
                r[a] = r[s] ^ im
                return nxt
        elif kind == "andi":
            def fn():
                res = r[s] & imm
                r[a] = res
                cpu.cr = (cpu.cr & 0x0FFFFFFF) | (((2 if res == 0 else 4) | cpu.so) << 28)
                return nxt
        else:
            im = imm << 16

            def fn():
                res = r[s] & im
                r[a] = res
                cpu.cr = (cpu.cr & 0x0FFFFFFF) | (((2 if res == 0 else 4) | cpu.so) << 28)
                return nxt
        return fn
    B[24] = lambda w, pc: b_logi(w, pc, "ori")
    B[25] = lambda w, pc: b_logi(w, pc, "oris")
    B[26] = lambda w, pc: b_logi(w, pc, "xori")
    B[27] = lambda w, pc: b_logi(w, pc, "xoris")
    B[28] = lambda w, pc: b_logi(w, pc, "andi")
    B[29] = lambda w, pc: b_logi(w, pc, "andis")

    # ---------------------------------------------------------------- rotates (64-bit)
    def b_op30(w, pc):
        s, a, rc = (w >> 21) & 31, (w >> 16) & 31, w & 1
        sh = ((w >> 11) & 31) | (((w >> 1) & 1) << 5)
        mbf = (w >> 5) & 0x3F
        mb = ((mbf & 1) << 5) | (mbf >> 1)
        xo3 = (w >> 2) & 7
        nxt = pc + 4
        if xo3 in (0, 1, 2, 3):
            if xo3 == 0:
                m = mask64(mb, 63)
            elif xo3 == 1:
                m = mask64(0, mb)              # me field has the same layout
            elif xo3 == 2:
                m = mask64(mb, 63 - sh)
            else:
                m = mask64(mb, 63 - sh)
            rsh = 64 - sh
            if xo3 == 3:
                nm = ~m & M64

                def fn():
                    x = r[s]
                    rot = ((x << sh) | (x >> rsh)) & M64
                    res = (rot & m) | (r[a] & nm)
                    r[a] = res
                    if rc:
                        rec(res)
                    return nxt
            elif sh == 0:
                def fn():
                    res = r[s] & m
                    r[a] = res
                    if rc:
                        rec(res)
                    return nxt
            else:
                def fn():
                    x = r[s]
                    res = ((x << sh) | (x >> rsh)) & m
                    r[a] = res
                    if rc:
                        rec(res)
                    return nxt
            return fn
        xo4 = (w >> 1) & 15
        if xo4 in (8, 9):
            b = (w >> 11) & 31
            m = mask64(mb, 63) if xo4 == 8 else mask64(0, mb)

            def fn():
                res = rotl64(r[s], r[b] & 63) & m
                r[a] = res
                if rc:
                    rec(res)
                return nxt
            return fn
        return None
    B[30] = b_op30

    # ---------------------------------------------------------------- D-form loads / stores
    def ea_d(a, d):
        """Return a function computing the D-form effective address."""
        if a == 0:
            k = d & M32
            return lambda: k
        return lambda: (r[a] + d) & M32

    def b_lwz(w, pc, update=False):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update:
            if a == 0 or a == t:
                return None

            def fn():
                ea = (r[a] + d) & M32
                r[t] = m_u32(ea)
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                r[t] = m_u32(k)
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            p = pages_get(ea >> 16)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFFC:
                r[t] = u32_from(p, o)[0]
            else:
                r[t] = m_u32(ea)
            return nxt
        return fn
    B[32] = b_lwz
    B[33] = lambda w, pc: b_lwz(w, pc, True)

    def b_lbz(w, pc, update=False):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and (a == 0 or a == t):
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                r[t] = m_u8(ea)
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32
            return lambda: (r.__setitem__(t, m_u8(k)), nxt)[1]

        def fn():
            ea = (r[a] + d) & M32
            p = pages_get(ea >> 16)
            if p is not None:
                r[t] = p[ea & 0xFFFF]
            else:
                r[t] = m_u8(ea)
            return nxt
        return fn
    B[34] = b_lbz
    B[35] = lambda w, pc: b_lbz(w, pc, True)

    def b_ld_generic(w, pc, loader, update, conv=None):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and (a == 0 or a == t):
            return None
        eaf = ea_d(a, d)
        if update:
            def fn():
                ea = (r[a] + d) & M32
                r[t] = loader(ea) & M64
                r[a] = ea
                return nxt
        else:
            def fn():
                r[t] = loader(eaf()) & M64
                return nxt
        return fn
    B[40] = lambda w, pc: b_ld_generic(w, pc, m_u16, False)
    B[41] = lambda w, pc: b_ld_generic(w, pc, m_u16, True)
    B[42] = lambda w, pc: b_ld_generic(w, pc, m_s16, False)
    B[43] = lambda w, pc: b_ld_generic(w, pc, m_s16, True)

    def b_stw(w, pc, update=False):
        s, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update:
            if a == 0:
                return None

            def fn():
                ea = (r[a] + d) & M32
                m_w32(ea, r[s])
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                m_w32(k, r[s])
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            pi = ea >> 16
            p = pages_get(pi)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFFC and pi not in code_pages and not on_write:
                u32_into(p, o, r[s] & M32)
            else:
                m_w32(ea, r[s])
            return nxt
        return fn
    B[36] = b_stw
    B[37] = lambda w, pc: b_stw(w, pc, True)

    def b_stb(w, pc, update=False):
        s, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                m_w8(ea, r[s])
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                m_w8(k, r[s])
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            pi = ea >> 16
            p = pages_get(pi)
            if p is not None and pi not in code_pages and not on_write:
                p[ea & 0xFFFF] = r[s] & 0xFF
            else:
                m_w8(ea, r[s])
            return nxt
        return fn
    B[38] = b_stb
    B[39] = lambda w, pc: b_stb(w, pc, True)

    def b_st_generic(w, pc, writer, update):
        s, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        eaf = ea_d(a, d)
        if update:
            def fn():
                ea = (r[a] + d) & M32
                writer(ea, r[s])
                r[a] = ea
                return nxt
        else:
            def fn():
                writer(eaf(), r[s])
                return nxt
        return fn
    B[44] = lambda w, pc: b_st_generic(w, pc, m_w16, False)
    B[45] = lambda w, pc: b_st_generic(w, pc, m_w16, True)

    def b_lmw(w, pc):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        eaf = ea_d(a, d)

        def fn():
            ea = eaf()
            for i in range(t, 32):
                r[i] = m_u32(ea)
                ea = (ea + 4) & M32
            return nxt
        return fn
    B[46] = b_lmw

    def b_stmw(w, pc):
        s, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        eaf = ea_d(a, d)

        def fn():
            ea = eaf()
            for i in range(s, 32):
                m_w32(ea, r[i])
                ea = (ea + 4) & M32
            return nxt
        return fn
    B[47] = b_stmw

    # FP loads/stores
    def b_lfs(w, pc, update=False):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                f[t] = m_f32(ea)
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                f[t] = m_f32(k)
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            p = pages_get(ea >> 16)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFFC:
                f[t] = f32_from(p, o)[0]
            else:
                f[t] = m_f32(ea)
            return nxt
        return fn
    B[48] = b_lfs
    B[49] = lambda w, pc: b_lfs(w, pc, True)

    def b_lfd(w, pc, update=False):
        t, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                f[t] = m_f64(ea)
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                f[t] = m_f64(k)
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            p = pages_get(ea >> 16)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFF8:
                f[t] = f64_from(p, o)[0]
            else:
                f[t] = m_f64(ea)
            return nxt
        return fn
    B[50] = b_lfd
    B[51] = lambda w, pc: b_lfd(w, pc, True)

    def st_f32(ea, x):
        try:
            b = f32_pack(x)
        except OverflowError:
            b = f32_pack(INF if x > 0 else -INF)
        m_write(ea, b)

    def st_f64(ea, x):
        m_write(ea, _F64.pack(x))

    def b_stfs(w, pc, update=False):
        s_, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                st_f32(ea, f[s_])
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                st_f32(k, f[s_])
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            pi = ea >> 16
            p = pages_get(pi)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFFC and pi not in code_pages and not on_write:
                try:
                    f32_into(p, o, f[s_])
                except OverflowError:
                    f32_into(p, o, INF if f[s_] > 0 else -INF)
            else:
                st_f32(ea, f[s_])
            return nxt
        return fn
    B[52] = b_stfs
    B[53] = lambda w, pc: b_stfs(w, pc, True)

    def b_stfd(w, pc, update=False):
        s_, a, d = (w >> 21) & 31, (w >> 16) & 31, _sext16(w)
        nxt = pc + 4
        if update and a == 0:
            return None
        if update:
            def fn():
                ea = (r[a] + d) & M32
                st_f64(ea, f[s_])
                r[a] = ea
                return nxt
            return fn
        if a == 0:
            k = d & M32

            def fn():
                st_f64(k, f[s_])
                return nxt
            return fn

        def fn():
            ea = (r[a] + d) & M32
            pi = ea >> 16
            p = pages_get(pi)
            o = ea & 0xFFFF
            if p is not None and o <= 0xFFF8 and pi not in code_pages and not on_write:
                f64_into(p, o, f[s_])
            else:
                st_f64(ea, f[s_])
            return nxt
        return fn
    B[54] = b_stfd
    B[55] = lambda w, pc: b_stfd(w, pc, True)

    # DS-form 64-bit
    def b_op58(w, pc):
        t, a, kind = (w >> 21) & 31, (w >> 16) & 31, w & 3
        d = w & 0xFFFC
        if d & 0x8000:
            d -= 0x10000
        nxt = pc + 4
        if kind == 0:          # ld
            if a == 0:
                k = d & M32
                return lambda: (r.__setitem__(t, m_u64(k)), nxt)[1]

            def fn():
                ea = (r[a] + d) & M32
                p = pages_get(ea >> 16)
                o = ea & 0xFFFF
                if p is not None and o <= 0xFFF8:
                    r[t] = u64_from(p, o)[0]
                else:
                    r[t] = m_u64(ea)
                return nxt
            return fn
        if kind == 1:          # ldu
            if a == 0 or a == t:
                return None

            def fn():
                ea = (r[a] + d) & M32
                r[t] = m_u64(ea)
                r[a] = ea
                return nxt
            return fn
        if kind == 2:          # lwa
            eaf = ea_d(a, d)

            def fn():
                r[t] = m_s32(eaf()) & M64
                return nxt
            return fn
        return None
    B[58] = b_op58

    def b_op62(w, pc):
        s, a, kind = (w >> 21) & 31, (w >> 16) & 31, w & 3
        d = w & 0xFFFC
        if d & 0x8000:
            d -= 0x10000
        nxt = pc + 4
        if kind == 0:          # std
            if a == 0:
                k = d & M32

                def fn():
                    m_w64(k, r[s])
                    return nxt
                return fn

            def fn():
                ea = (r[a] + d) & M32
                pi = ea >> 16
                p = pages_get(pi)
                o = ea & 0xFFFF
                if p is not None and o <= 0xFFF8 and pi not in code_pages and not on_write:
                    u64_into(p, o, r[s])
                else:
                    m_w64(ea, r[s])
                return nxt
            return fn
        if kind == 1:          # stdu
            if a == 0:
                return None

            def fn():
                ea = (r[a] + d) & M32
                m_w64(ea, r[s])
                r[a] = ea
                return nxt
            return fn
        return None
    B[62] = b_op62

    # ---------------------------------------------------------------- opcode 31
    X31 = {}

    def x31(*xos):
        def deco(fn):
            for xo in xos:
                X31[xo] = fn
            return fn
        return deco

    def ea_x(a, b):
        if a == 0:
            return lambda: r[b] & M32
        return lambda: (r[a] + r[b]) & M32

    # compares
    @x31(0, 32)
    def _(w, pc, xo):
        crf, L, a, b = (w >> 23) & 7, (w >> 21) & 1, (w >> 16) & 31, (w >> 11) & 31
        nxt = pc + 4
        sh = 28 - 4 * crf
        keep = ~(0xF << sh) & M32
        signed = xo == 0
        m = M64 if L else M32
        top = 63 if L else 31

        def fn():
            x, y = r[a] & m, r[b] & m
            if signed:
                if x >> top:
                    x -= m + 1
                if y >> top:
                    y -= m + 1
            c = 8 if x < y else (4 if x > y else 2)
            cpu.cr = (cpu.cr & keep) | ((c | cpu.so) << sh)
            return nxt
        return fn

    @x31(4, 68)
    def _(w, pc, xo):
        to, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        nxt = pc + 4
        word = xo == 4

        def fn():
            if trap_cond(to, r[a], r[b], word):
                raise CPUError(pc, f"trap ({'tw' if word else 'td'} {to},r{a},r{b})")
            return nxt
        return fn

    # XO-form arithmetic (OE handled)
    def xo_arith(w, pc, op):
        d, a, b, oe, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 10) & 1, w & 1
        nxt = pc + 4
        simple = not oe and not rc
        if op == "add" and simple:
            def fn():
                r[d] = (r[a] + r[b]) & M64
                return nxt
            return fn
        if op == "subf" and simple:
            def fn():
                r[d] = (r[b] - r[a]) & M64
                return nxt
            return fn

        def ov64(val):
            return 0 if -(1 << 63) <= val < (1 << 63) else 1

        def ov32(val):
            return 0 if -(1 << 31) <= val < (1 << 31) else 1

        def fn():
            ra_, rb_ = r[a], r[b]
            ovf = 0
            if op == "add":
                res = ra_ + rb_
                ovf = ov64(s64(ra_) + s64(rb_))
            elif op == "subf":
                res = rb_ - ra_
                ovf = ov64(s64(rb_) - s64(ra_))
            elif op == "addc":
                res = ra_ + rb_
                cpu.ca = res >> 64
                ovf = ov64(s64(ra_) + s64(rb_))
            elif op == "subfc":
                res = ((~ra_) & M64) + rb_ + 1
                cpu.ca = res >> 64
                ovf = ov64(s64(rb_) - s64(ra_))
            elif op == "adde":
                res = ra_ + rb_ + cpu.ca
                ovf = ov64(s64(ra_) + s64(rb_) + cpu.ca)
                cpu.ca = res >> 64
            elif op == "subfe":
                res = ((~ra_) & M64) + rb_ + cpu.ca
                ovf = ov64(s64(~ra_ & M64) + s64(rb_) + cpu.ca)
                cpu.ca = res >> 64
            elif op == "addze":
                res = ra_ + cpu.ca
                ovf = ov64(s64(ra_) + cpu.ca)
                cpu.ca = res >> 64
            elif op == "addme":
                res = ra_ + cpu.ca + M64
                ovf = ov64(s64(ra_) + cpu.ca - 1)
                cpu.ca = res >> 64
            elif op == "subfze":
                res = ((~ra_) & M64) + cpu.ca
                ovf = ov64(s64(~ra_ & M64) + cpu.ca)
                cpu.ca = res >> 64
            elif op == "subfme":
                res = ((~ra_) & M64) + cpu.ca + M64
                ovf = ov64(s64(~ra_ & M64) + cpu.ca - 1)
                cpu.ca = res >> 64
            elif op == "neg":
                res = (-ra_) & M64
                ovf = 1 if ra_ == 1 << 63 else 0
            elif op == "mullw":
                prod = s32(ra_) * s32(rb_)
                res = prod
                ovf = ov32(prod)
            elif op == "mulld":
                prod = s64(ra_) * s64(rb_)
                res = prod
                ovf = ov64(prod)
            elif op == "mulhw":
                res = ((s32(ra_) * s32(rb_)) >> 32)
            elif op == "mulhwu":
                res = ((ra_ & M32) * (rb_ & M32)) >> 32
            elif op == "mulhd":
                res = (s64(ra_) * s64(rb_)) >> 64
            elif op == "mulhdu":
                res = (ra_ * rb_) >> 64
            elif op == "divw":
                x, y = s32(ra_), s32(rb_)
                if y == 0 or (x == -(1 << 31) and y == -1):
                    res, ovf = 0, 1
                else:
                    q = abs(x) // abs(y)
                    res = (q if (x >= 0) == (y >= 0) else -q) & M32
            elif op == "divwu":
                x, y = ra_ & M32, rb_ & M32
                if y == 0:
                    res, ovf = 0, 1
                else:
                    res = x // y
            elif op == "divd":
                x, y = s64(ra_), s64(rb_)
                if y == 0 or (x == -(1 << 63) and y == -1):
                    res, ovf = 0, 1
                else:
                    q = abs(x) // abs(y)
                    res = q if (x >= 0) == (y >= 0) else -q
            elif op == "divdu":
                if rb_ == 0:
                    res, ovf = 0, 1
                else:
                    res = ra_ // rb_
            else:
                raise CPUError(pc, op)
            res &= M64
            r[d] = res
            if oe:
                cpu.ov = ovf
                if ovf:
                    cpu.so = 1
            if rc:
                if op in ("mulhw", "mulhwu", "divw", "divwu"):
                    x = res & M32               # 32-bit results: CR0 from the low word (high word undefined)
                    rec(s32(x) & M64)
                else:
                    rec(res)
            return nxt
        return fn

    ARITH = {266: "add", 40: "subf", 10: "addc", 8: "subfc", 138: "adde", 136: "subfe", 202: "addze",
             234: "addme", 200: "subfze", 232: "subfme", 104: "neg", 235: "mullw", 233: "mulld", 75: "mulhw",
             11: "mulhwu", 73: "mulhd", 9: "mulhdu", 491: "divw", 459: "divwu", 489: "divd", 457: "divdu"}

    # logical
    def x_logic(w, pc, xo):
        s, a, b, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, w & 1
        nxt = pc + 4
        if xo == 444:                       # or / mr
            if s == b:
                if rc:
                    def fn():
                        r[a] = r[s]
                        rec(r[a])
                        return nxt
                else:
                    def fn():
                        r[a] = r[s]
                        return nxt
                return fn
            op = lambda x, y: x | y
        elif xo == 28:
            op = lambda x, y: x & y
        elif xo == 316:
            op = lambda x, y: x ^ y
        elif xo == 124:
            op = lambda x, y: ~(x | y) & M64
        elif xo == 60:
            op = lambda x, y: x & ~y & M64
        elif xo == 412:
            op = lambda x, y: (x | ~y) & M64
        elif xo == 476:
            op = lambda x, y: ~(x & y) & M64
        elif xo == 284:
            op = lambda x, y: ~(x ^ y) & M64
        else:
            return None

        def fn():
            res = op(r[s], r[b])
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn
    for _xo in (444, 28, 316, 124, 60, 412, 476, 284):
        X31[_xo] = x_logic

    @x31(24, 536, 792, 27, 539, 794)
    def _(w, pc, xo):
        s, a, b, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, w & 1
        nxt = pc + 4

        def fn():
            x = r[s]
            if xo == 24:            # slw
                n = r[b] & 63
                res = ((x & M32) << n) & M32 if n < 32 else 0
            elif xo == 536:         # srw
                n = r[b] & 63
                res = (x & M32) >> n if n < 32 else 0
            elif xo == 792:         # sraw
                n = r[b] & 63
                sx = s32(x)
                if n >= 32:
                    res = -1 if sx < 0 else 0
                    cpu.ca = 1 if sx < 0 else 0
                else:
                    res = sx >> n
                    cpu.ca = 1 if sx < 0 and (sx & ((1 << n) - 1)) else 0
                res &= M64
            elif xo == 27:          # sld
                n = r[b] & 127
                res = (x << n) & M64 if n < 64 else 0
            elif xo == 539:         # srd
                n = r[b] & 127
                res = x >> n if n < 64 else 0
            else:                   # srad
                n = r[b] & 127
                sx = s64(x)
                if n >= 64:
                    res = -1 if sx < 0 else 0
                    cpu.ca = 1 if sx < 0 else 0
                else:
                    res = sx >> n
                    cpu.ca = 1 if sx < 0 and (sx & ((1 << n) - 1)) else 0
                res &= M64
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn

    @x31(824)
    def _(w, pc, xo):           # srawi
        s, a, n, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, w & 1
        nxt = pc + 4
        lowmask = (1 << n) - 1

        def fn():
            sx = r[s] & M32
            if sx >> 31:
                sx -= 1 << 32
            res = (sx >> n) & M64
            cpu.ca = 1 if sx < 0 and (sx & lowmask) else 0
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn

    @x31(826, 827)
    def _(w, pc, xo):           # sradi
        s, a, rc = (w >> 21) & 31, (w >> 16) & 31, w & 1
        n = ((w >> 11) & 31) | (((w >> 1) & 1) << 5)
        nxt = pc + 4
        lowmask = (1 << n) - 1

        def fn():
            sx = s64(r[s])
            res = (sx >> n) & M64
            cpu.ca = 1 if sx < 0 and (sx & lowmask) else 0
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn

    @x31(26, 58, 122, 922, 954, 986)
    def _(w, pc, xo):
        s, a, rc = (w >> 21) & 31, (w >> 16) & 31, w & 1
        nxt = pc + 4

        def fn():
            x = r[s]
            if xo == 26:
                res = 32 - (x & M32).bit_length()
            elif xo == 58:
                res = 64 - x.bit_length()
            elif xo == 122:
                res = 0
                for i in range(8):
                    res |= bin((x >> (8 * i)) & 0xFF).count("1") << (8 * i)
            elif xo == 922:
                res = _sext16(x) & M64
            elif xo == 954:
                y = x & 0xFF
                res = (y - 0x100 if y & 0x80 else y) & M64
            else:
                res = s32(x) & M64
            r[a] = res
            if rc:
                rec(res)
            return nxt
        return fn

    # CR / SPR moves
    @x31(19)
    def _(w, pc, xo):
        d = (w >> 21) & 31
        nxt = pc + 4

        def fn():
            r[d] = cpu.cr
            return nxt
        return fn

    @x31(144)
    def _(w, pc, xo):
        s = (w >> 21) & 31
        fxm = (w >> 12) & 0xFF
        m = 0
        for i in range(8):
            if fxm & (0x80 >> i):
                m |= 0xF << (28 - 4 * i)
        nm = ~m & M32
        nxt = pc + 4

        def fn():
            cpu.cr = (cpu.cr & nm) | (r[s] & m)
            return nxt
        return fn

    def spr_num(w):
        return ((w >> 16) & 31) | (((w >> 11) & 31) << 5)

    @x31(339)
    def _(w, pc, xo):
        d, spr = (w >> 21) & 31, spr_num(w)
        nxt = pc + 4
        if spr == 8:
            def fn():
                r[d] = cpu.lr & M64
                return nxt
        elif spr == 9:
            def fn():
                r[d] = cpu.ctr & M64
                return nxt
        elif spr == 1:
            def fn():
                r[d] = cpu.xer
                return nxt
        elif spr == 256:
            def fn():
                r[d] = cpu.vrsave & M32
                return nxt
        elif spr in (268, 269):
            hi = spr == 269

            def fn():
                tb = cpu.time_base() & M64
                r[d] = tb >> 32 if hi else tb
                return nxt
        else:
            raise CPUError(pc, f"mfspr of unsupported SPR {spr}")
        return fn

    @x31(467)
    def _(w, pc, xo):
        s, spr = (w >> 21) & 31, spr_num(w)
        nxt = pc + 4
        if spr == 8:
            def fn():
                cpu.lr = r[s]
                return nxt
        elif spr == 9:
            def fn():
                cpu.ctr = r[s]
                return nxt
        elif spr == 1:
            def fn():
                cpu.xer = r[s]
                return nxt
        elif spr == 256:
            def fn():
                cpu.vrsave = r[s] & M32
                return nxt
        else:
            raise CPUError(pc, f"mtspr to unsupported SPR {spr}")
        return fn

    @x31(371)
    def _(w, pc, xo):
        d, tbr = (w >> 21) & 31, spr_num(w)
        nxt = pc + 4
        hi = tbr == 269

        def fn():
            tb = cpu.time_base() & M64
            r[d] = tb >> 32 if hi else tb
            return nxt
        return fn

    @x31(512)
    def _(w, pc, xo):           # mcrxr
        crf = (w >> 23) & 7
        nxt = pc + 4

        def fn():
            setcrf(crf, (cpu.so << 3) | (cpu.ov << 2) | (cpu.ca << 1))
            cpu.so = cpu.ov = cpu.ca = 0
            return nxt
        return fn

    # cache / sync hints
    for _xo in (54, 86, 246, 278, 982, 598, 854, 342, 374, 822, 470):   # dcbst dcbf dcbtst dcbt icbi sync eieio dst dstst dss dcbi
        X31[_xo] = lambda w, pc, xo: (lambda nxt: (lambda: nxt))(pc + 4)

    @x31(1014)
    def _(w, pc, xo):           # dcbz: Cell cache line is 128 bytes
        a, b = (w >> 16) & 31, (w >> 11) & 31
        eaf = ea_x(a, b)
        nxt = pc + 4
        zero = bytes(128)

        def fn():
            m_write(eaf() & ~127, zero)
            return nxt
        return fn

    # indexed integer loads/stores
    def x_load(loader, update=False):
        def build(w, pc, xo):
            t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
            nxt = pc + 4
            if update and (a == 0 or a == t):
                return None
            eaf = ea_x(a, b)
            if update:
                def fn():
                    ea = (r[a] + r[b]) & M32
                    r[t] = loader(ea) & M64
                    r[a] = ea
                    return nxt
            else:
                def fn():
                    r[t] = loader(eaf()) & M64
                    return nxt
            return fn
        return build

    def x_store(writer, update=False):
        def build(w, pc, xo):
            s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
            nxt = pc + 4
            if update and a == 0:
                return None
            eaf = ea_x(a, b)
            if update:
                def fn():
                    ea = (r[a] + r[b]) & M32
                    writer(ea, r[s])
                    r[a] = ea
                    return nxt
            else:
                def fn():
                    writer(eaf(), r[s])
                    return nxt
            return fn
        return build

    def lwbr(ea):
        return int.from_bytes(m_read(ea, 4), "little")

    def lhbr(ea):
        return int.from_bytes(m_read(ea, 2), "little")

    def ldbr(ea):
        return int.from_bytes(m_read(ea, 8), "little")

    def stwbr(ea, x):
        m_write(ea, (x & M32).to_bytes(4, "little"))

    def sthbr(ea, x):
        m_write(ea, (x & 0xFFFF).to_bytes(2, "little"))

    def stdbr(ea, x):
        m_write(ea, (x & M64).to_bytes(8, "little"))

    X31.update({
        23: x_load(m_u32), 55: x_load(m_u32, True), 87: x_load(m_u8), 119: x_load(m_u8, True),
        279: x_load(m_u16), 311: x_load(m_u16, True), 343: x_load(m_s16), 375: x_load(m_s16, True),
        341: x_load(m_s32), 373: x_load(m_s32, True), 21: x_load(m_u64), 53: x_load(m_u64, True),
        534: x_load(lwbr), 790: x_load(lhbr), 532: x_load(ldbr),
        151: x_store(m_w32), 183: x_store(m_w32, True), 215: x_store(m_w8), 247: x_store(m_w8, True),
        407: x_store(m_w16), 439: x_store(m_w16, True), 149: x_store(m_w64), 181: x_store(m_w64, True),
        662: x_store(stwbr), 918: x_store(sthbr), 660: x_store(stdbr),
    })

    # reservations
    @x31(20, 84)
    def _(w, pc, xo):
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf = ea_x(a, b)
        nxt = pc + 4
        loader = m_u32 if xo == 20 else m_u64

        def fn():
            ea = eaf()
            r[t] = loader(ea)
            cpu.reserve = ea
            return nxt
        return fn

    @x31(150, 214)
    def _(w, pc, xo):
        if not w & 1:
            return None
        s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf = ea_x(a, b)
        nxt = pc + 4
        writer = m_w32 if xo == 150 else m_w64

        def fn():
            ea = eaf()
            if cpu.reserve is not None:
                writer(ea, r[s])
                ok = 2
            else:
                ok = 0
            cpu.reserve = None
            cpu.cr = (cpu.cr & 0x0FFFFFFF) | ((ok | cpu.so) << 28)
            return nxt
        return fn

    # string load/store
    @x31(597, 533, 725, 661)
    def _(w, pc, xo):
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        nxt = pc + 4
        imm = xo in (597, 725)
        load = xo in (597, 533)

        def fn():
            if imm:
                ea = r[a] & M32 if a else 0
                n = b if b else 32
            else:
                ea = ((r[a] if a else 0) + r[b]) & M32
                n = cpu.xer_bc & 0x7F
            reg = t
            if load:
                data = m_read(ea, n) if n else b""
                for i in range(0, n, 4):
                    chunk = data[i:i + 4].ljust(4, b"\0")
                    r[reg] = int.from_bytes(chunk, "big")
                    reg = (reg + 1) & 31
            else:
                out = bytearray()
                while len(out) < n:
                    out += (r[reg] & M32).to_bytes(4, "big")
                    reg = (reg + 1) & 31
                if n:
                    m_write(ea, bytes(out[:n]))
            return nxt
        return fn

    # FP indexed
    def xf_load(single, update=False):
        def build(w, pc, xo):
            t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
            nxt = pc + 4
            if update and a == 0:
                return None
            eaf = ea_x(a, b)
            loader = m_f32 if single else m_f64

            def fn():
                ea = eaf()
                f[t] = loader(ea)
                if update:
                    r[a] = ea
                return nxt
            return fn
        return build

    def xf_store(kind, update=False):
        def build(w, pc, xo):
            s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
            nxt = pc + 4
            if update and a == 0:
                return None
            eaf = ea_x(a, b)

            def fn():
                ea = eaf()
                if kind == "s":
                    st_f32(ea, f[s])
                elif kind == "d":
                    st_f64(ea, f[s])
                else:
                    m_w32(ea, f2b(f[s]) & M32)
                if update:
                    r[a] = ea
                return nxt
            return fn
        return build

    X31.update({535: xf_load(True), 567: xf_load(True, True), 599: xf_load(False), 631: xf_load(False, True),
                663: xf_store("s"), 695: xf_store("s", True), 727: xf_store("d"), 759: xf_store("d", True),
                983: xf_store("iw")})

    # VMX loads/stores (opcode 31)
    def vea(a, b):
        return ea_x(a, b)

    @x31(103, 359)
    def _(w, pc, xo):
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            v[t] = m_read(eaf() & ~15, 16)
            return nxt
        return fn

    @x31(231, 487)
    def _(w, pc, xo):
        s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            m_write(eaf() & ~15, v[s])
            return nxt
        return fn

    @x31(7, 39, 71)
    def _(w, pc, xo):       # lvebx / lvehx / lvewx: load the element into its slot (rest: the aligned block)
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4
        size = {7: 1, 39: 2, 71: 4}[xo]

        def fn():
            ea = eaf() & ~(size - 1)
            o = ea & 15
            cur = bytearray(v[t])
            cur[o:o + size] = m_read(ea, size)
            v[t] = bytes(cur)
            return nxt
        return fn

    @x31(135, 167, 199)
    def _(w, pc, xo):
        s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4
        size = {135: 1, 167: 2, 199: 4}[xo]

        def fn():
            ea = eaf() & ~(size - 1)
            o = ea & 15
            m_write(ea, v[s][o:o + size])
            return nxt
        return fn

    @x31(6, 38)
    def _(w, pc, xo):
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4
        right = xo == 38

        def fn():
            sh = eaf() & 15
            base = 16 - sh if right else sh
            v[t] = bytes((base + i) & 0xFF for i in range(16))
            return nxt
        return fn

    @x31(519, 775)
    def _(w, pc, xo):       # lvlx
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            ea = eaf()
            n = 16 - (ea & 15)
            v[t] = m_read(ea, n) + bytes(16 - n)
            return nxt
        return fn

    @x31(551, 807)
    def _(w, pc, xo):       # lvrx
        t, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            ea = eaf()
            n = ea & 15
            v[t] = bytes(16 - n) + (m_read(ea & ~15, n) if n else b"")
            return nxt
        return fn

    @x31(647, 903)
    def _(w, pc, xo):       # stvlx
        s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            ea = eaf()
            n = 16 - (ea & 15)
            m_write(ea, v[s][:n])
            return nxt
        return fn

    @x31(679, 935)
    def _(w, pc, xo):       # stvrx
        s, a, b = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = vea(a, b), pc + 4

        def fn():
            ea = eaf()
            n = ea & 15
            if n:
                m_write(ea & ~15, v[s][16 - n:])
            return nxt
        return fn

    def b_op31(w, pc):
        xo = (w >> 1) & 0x3FF
        bld = X31.get(xo)
        if bld is not None:
            return bld(w, pc, xo)
        op = ARITH.get(xo & 0x1FF)
        if op is not None:
            return xo_arith(w, pc, op)
        return None
    B[31] = b_op31

    # ---------------------------------------------------------------- floating point
    def fp_rc(rc):
        if rc:
            sh = 24
            cpu.cr = (cpu.cr & ~(0xF << sh) & M32) | (((cpu.fpscr >> 28) & 0xF) << sh)

    def b_op59(w, pc):
        d, a, b, c, xo, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31, (w >> 1) & 31, w & 1
        nxt = pc + 4
        if xo == 21:
            def calc():
                return f[a] + f[b]
        elif xo == 20:
            def calc():
                return f[a] - f[b]
        elif xo == 25:
            def calc():
                return f[a] * f[c]
        elif xo == 18:
            def calc():
                return fdiv(f[a], f[b])
        elif xo == 22:
            def calc():
                x = f[b]
                return math.sqrt(x) if x >= 0 else (x if x != x else NAN)
        elif xo == 24:
            def calc():
                return fdiv(1.0, f[b])
        elif xo == 26:          # frsqrtes (not on Cell, harmless)
            def calc():
                x = f[b]
                return fdiv(1.0, math.sqrt(x)) if x > 0 else (INF if x == 0 else NAN)
        elif xo == 29:
            def calc():
                return fma(f[a], f[c], f[b])
        elif xo == 28:
            def calc():
                return fma(f[a], f[c], -f[b])
        elif xo == 31:
            def calc():
                return -fma(f[a], f[c], f[b])
        elif xo == 30:
            def calc():
                return -fma(f[a], f[c], -f[b])
        else:
            return None
        if xo in (29, 28, 30, 31, 18) and not rc and _FMA is not None:
            neg = xo in (30, 31)
            sub = xo in (28, 30)

            if xo == 18:
                def fn():
                    try:
                        x = f[a] / f[b]
                    except ZeroDivisionError:
                        x = fdiv(f[a], f[b])
                    try:
                        f[d] = f32_unpack(f32_pack(x))[0]
                    except OverflowError:
                        f[d] = INF if x > 0 else -INF
                    return nxt
                return fn

            def fn():
                try:
                    x = _FMA(f[a], f[c], -f[b] if sub else f[b])
                except (ValueError, OverflowError):
                    x = fma(f[a], f[c], -f[b] if sub else f[b])
                if neg:
                    x = -x
                try:
                    f[d] = f32_unpack(f32_pack(x))[0]
                except OverflowError:
                    f[d] = INF if x > 0 else -INF
                return nxt
            return fn
        if xo in (21, 20, 25) and not rc:     # hot paths, rounding inlined
            if xo == 21:
                def fn():
                    x = f[a] + f[b]
                    try:
                        f[d] = f32_unpack(f32_pack(x))[0]
                    except OverflowError:
                        f[d] = INF if x > 0 else -INF
                    return nxt
            elif xo == 20:
                def fn():
                    x = f[a] - f[b]
                    try:
                        f[d] = f32_unpack(f32_pack(x))[0]
                    except OverflowError:
                        f[d] = INF if x > 0 else -INF
                    return nxt
            else:
                def fn():
                    try:
                        x = f[a] * f[c]
                        f[d] = f32_unpack(f32_pack(x))[0]
                    except OverflowError:
                        x = f[a] * f[c]
                        f[d] = INF if x > 0 else -INF
                    return nxt
            return fn

        def fn():
            f[d] = rnd32(calc())
            fp_rc(rc)
            return nxt
        return fn
    B[59] = b_op59

    def setfcmp(crf, x, y):
        if x != x or y != y:
            c = 1
        elif x < y:
            c = 8
        elif x > y:
            c = 4
        else:
            c = 2
        sh = 28 - 4 * crf
        cpu.cr = (cpu.cr & ~(0xF << sh) & M32) | (c << sh)
        cpu.fpscr = (cpu.fpscr & ~0xF000) | (c << 12)

    def b_op63(w, pc):
        d, a, b, c, rc = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31, w & 1
        xo5 = (w >> 1) & 31
        nxt = pc + 4
        if xo5 >= 18:
            if xo5 == 21:
                def calc():
                    return f[a] + f[b]
            elif xo5 == 20:
                def calc():
                    return f[a] - f[b]
            elif xo5 == 25:
                def calc():
                    return f[a] * f[c]
            elif xo5 == 18:
                def calc():
                    return fdiv(f[a], f[b])
            elif xo5 == 22:
                def calc():
                    x = f[b]
                    return math.sqrt(x) if x >= 0 else (x if x != x else NAN)
            elif xo5 == 23:
                def calc():
                    x = f[a]
                    return f[c] if x >= 0.0 else f[b]
            elif xo5 == 24:
                def calc():
                    return fdiv(1.0, f[b])
            elif xo5 == 26:
                def calc():
                    x = f[b]
                    if x != x:
                        return x
                    if x == 0:
                        return math.copysign(INF, x)
                    if x < 0:
                        return NAN
                    if x == INF:
                        return 0.0
                    return 1.0 / math.sqrt(x)
            elif xo5 == 29:
                def calc():
                    return fma(f[a], f[c], f[b])
            elif xo5 == 28:
                def calc():
                    return fma(f[a], f[c], -f[b])
            elif xo5 == 31:
                def calc():
                    return -fma(f[a], f[c], f[b])
            elif xo5 == 30:
                def calc():
                    return -fma(f[a], f[c], -f[b])
            else:
                return None

            def fn():
                try:
                    f[d] = calc()
                except OverflowError:
                    f[d] = NAN
                fp_rc(rc)
                return nxt
            return fn
        xo = (w >> 1) & 0x3FF
        if xo in (0, 32):
            crf = (w >> 23) & 7

            def fn():
                setfcmp(crf, f[a], f[b])
                return nxt
            return fn
        if xo == 72:
            def fn():
                f[d] = f[b]
                fp_rc(rc)
                return nxt
            return fn
        if xo == 40:
            def fn():
                f[d] = -f[b]
                fp_rc(rc)
                return nxt
            return fn
        if xo == 264:
            def fn():
                f[d] = math.fabs(f[b]) if f[b] == f[b] else b2f(f2b(f[b]) & ~(1 << 63))
                fp_rc(rc)
                return nxt
            return fn
        if xo == 136:
            def fn():
                f[d] = -math.fabs(f[b]) if f[b] == f[b] else b2f(f2b(f[b]) | (1 << 63))
                fp_rc(rc)
                return nxt
            return fn
        if xo == 12:
            def fn():
                f[d] = rnd32(f[b])
                fp_rc(rc)
                return nxt
            return fn
        if xo in (14, 15, 814, 815):
            bits = 32 if xo in (14, 15) else 64
            zero = xo in (15, 815)

            def fn():
                mode = 1 if zero else cpu.fpscr & 3
                val = _to_int_sat(f[b], bits, mode)
                f[d] = b2f(val & M32 if bits == 32 else val & M64)
                fp_rc(rc)
                return nxt
            return fn
        if xo == 846:
            def fn():
                f[d] = float(s64(f2b(f[b])))
                fp_rc(rc)
                return nxt
            return fn
        if xo == 583:
            def fn():
                f[d] = b2f(cpu.fpscr & M32)
                fp_rc(rc)
                return nxt
            return fn
        if xo == 711:
            fm = (w >> 17) & 0xFF
            m = 0
            for i in range(8):
                if fm & (0x80 >> i):
                    m |= 0xF << (28 - 4 * i)

            def fn():
                val = f2b(f[b]) & M32
                cpu.fpscr = (cpu.fpscr & ~m & M32) | (val & m)
                fp_rc(rc)
                return nxt
            return fn
        if xo == 134:           # mtfsfi
            crf, imm = (w >> 23) & 7, (w >> 12) & 15
            sh = 28 - 4 * crf

            def fn():
                cpu.fpscr = (cpu.fpscr & ~(0xF << sh) & M32) | (imm << sh)
                fp_rc(rc)
                return nxt
            return fn
        if xo in (38, 70):      # mtfsb1 / mtfsb0
            bt = (w >> 21) & 31
            m = 1 << (31 - bt)
            on = xo == 38

            def fn():
                cpu.fpscr = (cpu.fpscr | m) if on else (cpu.fpscr & ~m & M32)
                fp_rc(rc)
                return nxt
            return fn
        if xo == 64:            # mcrfs
            crfd, crfs = (w >> 23) & 7, (w >> 18) & 7

            def fn():
                val = (cpu.fpscr >> (28 - 4 * crfs)) & 0xF
                sh = 28 - 4 * crfd
                cpu.cr = (cpu.cr & ~(0xF << sh) & M32) | (val << sh)
                return nxt
            return fn
        return None
    B[63] = b_op63

    # ---------------------------------------------------------------- VMX (opcode 4)
    B[4] = _make_vmx(cpu, v)
    return B


# ============================================================================ VMX
_V16B = struct.Struct(">16B")
_V16b = struct.Struct(">16b")
_V8H = struct.Struct(">8H")
_V8h = struct.Struct(">8h")
_V4I = struct.Struct(">4I")
_V4i = struct.Struct(">4i")
_V4f = struct.Struct(">4f")
_LANES = {"B": _V16B, "b": _V16b, "H": _V8H, "h": _V8h, "I": _V4I, "i": _V4i}
_RANGE = {"B": (0, 0xFF), "b": (-0x80, 0x7F), "H": (0, 0xFFFF), "h": (-0x8000, 0x7FFF),
          "I": (0, M32), "i": (-(1 << 31), (1 << 31) - 1)}
_BITS = {"B": 8, "b": 8, "H": 16, "h": 16, "I": 32, "i": 32}


def _pack4f(vals):
    out = []
    for x in vals:
        try:
            _F32.pack(x)
            out.append(x)
        except OverflowError:
            out.append(INF if x > 0 else -INF)
    return _V4f.pack(*out)


def _vf(x):
    return _V4f.unpack(x)


def _make_vmx(cpu, v):
    def lanes(x, fmt):
        return _LANES[fmt].unpack(x)

    def pack_mod(vals, fmt):
        m = (1 << _BITS[fmt]) - 1
        uf = fmt.upper()
        return _LANES[uf].pack(*[x & m for x in vals])

    def sat(x, fmt):
        lo, hi = _RANGE[fmt]
        if x < lo:
            cpu.vscr |= 1
            return lo
        if x > hi:
            cpu.vscr |= 1
            return hi
        return x

    def pack_sat(vals, fmt):
        return _LANES[fmt].pack(*[sat(x, fmt) for x in vals])

    def toint(x):
        return int.from_bytes(x, "big")

    def frint(n):
        return (n & ((1 << 128) - 1)).to_bytes(16, "big")

    VX = {}

    def lanewise(fmt, func, saturate=False):
        def op(a, b, w):
            la, lb = lanes(a, fmt), lanes(b, fmt)
            res = [func(x, y) for x, y in zip(la, lb)]
            return pack_sat(res, fmt) if saturate else pack_mod(res, fmt)
        return op

    add, sub = (lambda x, y: x + y), (lambda x, y: x - y)
    for xo, fmt in ((0, "B"), (64, "H"), (128, "I")):
        VX[xo] = lanewise(fmt, add)
        VX[xo + 1024] = lanewise(fmt, sub)
    for xo, fmt in ((512, "B"), (576, "H"), (640, "I"), (768, "b"), (832, "h"), (896, "i")):
        VX[xo] = lanewise(fmt, add, True)
        VX[xo + 1024] = lanewise(fmt, sub, True)
    VX[384] = lambda a, b, w: _V4I.pack(*[(x + y) >> 32 for x, y in zip(lanes(a, "I"), lanes(b, "I"))])   # vaddcuw
    VX[1408] = lambda a, b, w: _V4I.pack(*[1 if x >= y else 0 for x, y in zip(lanes(a, "I"), lanes(b, "I"))])  # vsubcuw
    for xo, fmt in ((2, "B"), (66, "H"), (130, "I"), (258, "b"), (322, "h"), (386, "i")):
        VX[xo] = lanewise(fmt, max)
        VX[xo + 512] = lanewise(fmt, min)
    for xo, fmt in ((1026, "B"), (1090, "H"), (1154, "I"), (1282, "b"), (1346, "h"), (1410, "i")):
        VX[xo] = lanewise(fmt, lambda x, y: (x + y + 1) >> 1)

    def shift_op(fmt, kind):
        bits = _BITS[fmt]
        m = (1 << bits) - 1

        def op(a, b, w):
            la, lb = lanes(a, fmt), lanes(b, fmt.upper())
            out = []
            for x, n in zip(la, lb):
                n &= bits - 1
                if kind == "rl":
                    ux = x & m
                    out.append(((ux << n) | (ux >> (bits - n))) & m)
                elif kind == "sl":
                    out.append((x << n) & m)
                elif kind == "sr":
                    out.append((x & m) >> n)
                else:
                    out.append((x >> n) & m)
            return _LANES[fmt.upper()].pack(*out)
        return op
    for base, fmt in ((4, "B"), (68, "H"), (132, "I")):
        VX[base] = shift_op(fmt, "rl")
        VX[base + 256] = shift_op(fmt, "sl")
        VX[base + 512] = shift_op(fmt, "sr")
        VX[base + 768] = shift_op(fmt.lower(), "sra")

    VX[1028] = lambda a, b, w: frint(toint(a) & toint(b))
    VX[1092] = lambda a, b, w: frint(toint(a) & ~toint(b))
    VX[1156] = lambda a, b, w: frint(toint(a) | toint(b))
    VX[1220] = lambda a, b, w: frint(toint(a) ^ toint(b))
    VX[1284] = lambda a, b, w: frint(~(toint(a) | toint(b)))
    VX[452] = lambda a, b, w: frint(toint(a) << (b[15] & 7))         # vsl
    VX[708] = lambda a, b, w: frint(toint(a) >> (b[15] & 7))         # vsr
    VX[1036] = lambda a, b, w: frint(toint(a) << (8 * ((b[15] >> 3) & 15)))   # vslo
    VX[1100] = lambda a, b, w: frint(toint(a) >> (8 * ((b[15] >> 3) & 15)))   # vsro

    # multiply even / odd
    def mul_eo(fmt, even):
        wide = {"B": "H", "b": "h", "H": "I", "h": "i"}[fmt]

        def op(a, b, w):
            la, lb = lanes(a, fmt), lanes(b, fmt)
            start = 0 if even else 1
            return pack_mod([la[i] * lb[i] for i in range(start, len(la), 2)], wide)
        return op
    VX[8], VX[72], VX[264], VX[328] = mul_eo("B", False), mul_eo("H", False), mul_eo("b", False), mul_eo("h", False)
    VX[520], VX[584], VX[776], VX[840] = mul_eo("B", True), mul_eo("H", True), mul_eo("b", True), mul_eo("h", True)

    # sums
    def vsum4ubs(a, b, w):
        la, lb = lanes(a, "B"), lanes(b, "I")
        return pack_sat([sum(la[4 * i:4 * i + 4]) + lb[i] for i in range(4)], "I")

    def vsum4sbs(a, b, w):
        la, lb = lanes(a, "b"), lanes(b, "i")
        return pack_sat([sum(la[4 * i:4 * i + 4]) + lb[i] for i in range(4)], "i")

    def vsum4shs(a, b, w):
        la, lb = lanes(a, "h"), lanes(b, "i")
        return pack_sat([sum(la[2 * i:2 * i + 2]) + lb[i] for i in range(4)], "i")

    def vsum2sws(a, b, w):
        la, lb = lanes(a, "i"), lanes(b, "i")
        r1 = sat(la[0] + la[1] + lb[1], "i")
        r3 = sat(la[2] + la[3] + lb[3], "i")
        return _V4i.pack(0, r1, 0, r3)

    def vsumsws(a, b, w):
        la, lb = lanes(a, "i"), lanes(b, "i")
        return _V4i.pack(0, 0, 0, sat(sum(la) + lb[3], "i"))
    VX[1544], VX[1800], VX[1608], VX[1672], VX[1928] = vsum4ubs, vsum4sbs, vsum4shs, vsum2sws, vsumsws

    # float
    def fbin(func):
        def op(a, b, w):
            return _pack4f([func(x, y) for x, y in zip(_vf(a), _vf(b))])
        return op

    def fun(func):
        def op(a, b, w):
            return _pack4f([func(y) for y in _vf(b)])
        return op

    def fmax(x, y):
        if x != x or y != y:
            return NAN
        return x if x > y else y

    def fmin(x, y):
        if x != x or y != y:
            return NAN
        return x if x < y else y

    def safe(func):
        def g(x):
            try:
                return func(x)
            except (ValueError, OverflowError, ZeroDivisionError):
                return NAN
        return g

    VX[10] = fbin(lambda x, y: x + y)
    VX[74] = fbin(lambda x, y: x - y)
    VX[1034] = fbin(fmax)
    VX[1098] = fbin(fmin)
    VX[266] = fun(lambda y: fdiv(1.0, y))
    VX[330] = fun(lambda y: (fdiv(1.0, math.sqrt(y)) if y > 0 else (math.copysign(INF, y) if y == 0 else NAN)))
    VX[394] = fun(safe(lambda y: 2.0 ** y))
    VX[458] = fun(lambda y: (math.log2(y) if y > 0 else (-INF if y == 0 else NAN)))
    VX[522] = fun(lambda y: float(round(y)) if math.isfinite(y) else y)
    VX[586] = fun(lambda y: float(math.trunc(y)) if math.isfinite(y) else y)
    VX[650] = fun(lambda y: float(math.ceil(y)) if math.isfinite(y) else y)
    VX[714] = fun(lambda y: float(math.floor(y)) if math.isfinite(y) else y)

    def cvt(kind):
        def op(a, b, w):
            uimm = (w >> 16) & 31
            if kind == "cfux":
                return _pack4f([x / (1 << uimm) for x in lanes(b, "I")])
            if kind == "cfsx":
                return _pack4f([x / (1 << uimm) for x in lanes(b, "i")])
            out = []
            for x in _vf(b):
                y = x * (1 << uimm)
                if kind == "ctsxs":
                    val = _to_int_sat(y, 32, 1)
                    if y != y:
                        val = 0
                    out.append(sat(val, "i") & M32)
                else:
                    if y != y:
                        val = 0
                    elif y >= 4294967296.0:
                        val = M32
                        cpu.vscr |= 1
                    elif y < 0:
                        val = 0
                        if y <= -1:
                            cpu.vscr |= 1
                    else:
                        val = int(y)
                    out.append(val)
            return _V4I.pack(*out)
        return op
    VX[778], VX[842], VX[906], VX[970] = cvt("cfux"), cvt("cfsx"), cvt("ctuxs"), cvt("ctsxs")

    # merges / splats / packs
    def merge(size, high):
        def op(a, b, w):
            n = 16 // size
            half = n // 2
            start = 0 if high else half
            out = bytearray()
            for i in range(start, start + half):
                out += a[i * size:(i + 1) * size] + b[i * size:(i + 1) * size]
            return bytes(out)
        return op
    VX[12], VX[76], VX[140] = merge(1, True), merge(2, True), merge(4, True)
    VX[268], VX[332], VX[396] = merge(1, False), merge(2, False), merge(4, False)

    def splat(size):
        def op(a, b, w):
            idx = ((w >> 16) & 31) & (16 // size - 1)
            return b[idx * size:(idx + 1) * size] * (16 // size)
        return op
    VX[524], VX[588], VX[652] = splat(1), splat(2), splat(4)

    def splat_imm(fmt):
        def op(a, b, w):
            x = (w >> 16) & 31
            if x & 0x10:
                x -= 0x20
            n = 16 * 8 // _BITS[fmt]
            return pack_mod([x] * n, fmt)
        return op
    VX[780], VX[844], VX[908] = splat_imm("B"), splat_imm("H"), splat_imm("I")

    def vpack(src, dst, saturate):
        def op(a, b, w):
            vals = list(lanes(a, src)) + list(lanes(b, src))
            if saturate:
                return pack_sat(vals, dst)
            return pack_mod(vals, dst)
        return op
    VX[14] = vpack("H", "B", False)
    VX[78] = vpack("I", "H", False)
    VX[142] = vpack("H", "B", True)
    VX[206] = vpack("I", "H", True)
    VX[270] = vpack("h", "B", True)
    VX[334] = vpack("i", "H", True)
    VX[398] = vpack("h", "b", True)
    VX[462] = vpack("i", "h", True)

    def vunpack(src, dst, high):
        def op(a, b, w):
            lb = lanes(b, src)
            half = len(lb) // 2
            vals = lb[:half] if high else lb[half:]
            return pack_mod(vals, dst)
        return op
    VX[526], VX[590], VX[654], VX[718] = vunpack("b", "H", True), vunpack("h", "I", True), \
        vunpack("b", "H", False), vunpack("h", "I", False)

    def vpkpx(a, b, w):
        out = []
        for x in list(lanes(a, "I")) + list(lanes(b, "I")):
            out.append(((x >> 9) & 0x8000) | ((x >> 9) & 0x7C00) | ((x >> 6) & 0x3E0) | ((x >> 3) & 0x1F))
        return _V8H.pack(*out)

    def vupkpx(high):
        def op(a, b, w):
            lb = lanes(b, "H")
            vals = lb[:4] if high else lb[4:]
            out = []
            for x in vals:
                aa = 0xFF if x & 0x8000 else 0
                out.append((aa << 24) | (((x >> 10) & 0x1F) << 16) | (((x >> 5) & 0x1F) << 8) | (x & 0x1F))
            return _V4I.pack(*out)
        return op
    VX[782], VX[846], VX[974] = vpkpx, vupkpx(True), vupkpx(False)

    # compares (VC form)
    def cmp_int(fmt, kind):
        def op(a, b):
            la, lb = lanes(a, fmt), lanes(b, fmt)
            m = (1 << _BITS[fmt]) - 1
            res = [m if (x == y if kind == "eq" else x > y) else 0 for x, y in zip(la, lb)]
            return _LANES[fmt.upper()].pack(*res)
        return op

    def cmp_f(kind):
        def op(a, b):
            la, lb = _vf(a), _vf(b)
            out = []
            for x, y in zip(la, lb):
                if kind == "eq":
                    t = x == y
                elif kind == "ge":
                    t = x >= y
                elif kind == "gt":
                    t = x > y
                else:            # bounds: bit0 = x > y, bit1 = x < -y
                    if x != x or y != y:
                        out.append(0xC0000000)
                        continue
                    out.append((0x80000000 if not x <= y else 0) | (0x40000000 if not x >= -y else 0))
                    continue
                out.append(M32 if t else 0)
            return _V4I.pack(*out)
        return op

    VC = {6: cmp_int("B", "eq"), 70: cmp_int("H", "eq"), 134: cmp_int("I", "eq"),
          518: cmp_int("B", "gt"), 582: cmp_int("H", "gt"), 646: cmp_int("I", "gt"),
          774: cmp_int("b", "gt"), 838: cmp_int("h", "gt"), 902: cmp_int("i", "gt"),
          198: cmp_f("eq"), 454: cmp_f("ge"), 710: cmp_f("gt"), 966: cmp_f("b")}

    # VA form
    def va_op(xo):
        if xo == 43:        # vperm
            def op(a, b, c):
                ab = a + b
                return bytes(ab[x & 31] for x in c)
        elif xo == 42:      # vsel
            def op(a, b, c):
                ia, ib, ic = toint(a), toint(b), toint(c)
                return frint((ia & ~ic) | (ib & ic))
        elif xo == 46:      # vmaddfp vD = a*c + b
            def op(a, b, c):
                return _pack4f([fma(x, z, y) for x, y, z in zip(_vf(a), _vf(b), _vf(c))])
        elif xo == 47:      # vnmsubfp vD = -(a*c - b)
            def op(a, b, c):
                return _pack4f([-fma(x, z, -y) for x, y, z in zip(_vf(a), _vf(b), _vf(c))])
        elif xo == 34:      # vmladduhm
            def op(a, b, c):
                return pack_mod([x * y + z for x, y, z in zip(lanes(a, "H"), lanes(b, "H"), lanes(c, "H"))], "H")
        elif xo == 32:      # vmhaddshs
            def op(a, b, c):
                return pack_sat([((x * y) >> 15) + z for x, y, z in zip(lanes(a, "h"), lanes(b, "h"), lanes(c, "h"))], "h")
        elif xo == 33:      # vmhraddshs
            def op(a, b, c):
                return pack_sat([((x * y + 0x4000) >> 15) + z for x, y, z in
                                 zip(lanes(a, "h"), lanes(b, "h"), lanes(c, "h"))], "h")
        elif xo in (36, 37, 38, 39, 40, 41):
            src = {36: ("B", "B"), 37: ("b", "B"), 38: ("H", "H"), 39: ("H", "H"), 40: ("h", "h"), 41: ("h", "h")}[xo]
            n = 4 if xo in (36, 37) else 2
            dst = "I" if xo in (36, 38, 39) else "i"
            saturate = xo in (39, 41)

            def op(a, b, c):
                la, lb, lc = lanes(a, src[0]), lanes(b, src[1]), lanes(c, dst)
                vals = [sum(la[n * i + k] * lb[n * i + k] for k in range(n)) + lc[i] for i in range(4)]
                return pack_sat(vals, dst) if saturate else pack_mod(vals, dst)
        else:
            return None
        return op

    def build(w, pc):
        d, a, b, c = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31, (w >> 6) & 31
        nxt = pc + 4
        low6 = w & 0x3F
        if low6 >= 32:
            if low6 == 44:       # vsldoi
                sh = (w >> 6) & 15

                def fn():
                    v[d] = (v[a] + v[b])[sh:sh + 16]
                    return nxt
                return fn
            op = va_op(low6)
            if op is None:
                return None

            def fn():
                v[d] = op(v[a], v[b], v[c])
                return nxt
            return fn
        xo = w & 0x7FF
        cmp = VC.get(xo & 0x3FF)
        if cmp is not None and (xo & 0x3FF) not in VX:
            record = bool(xo & 0x400)

            def fn():
                res = cmp(v[a], v[b])
                v[d] = res
                if record:
                    allt = res == b"\xff" * 16
                    nonet = res == bytes(16)
                    if xo & 0x3FF == 966:
                        cr6 = 2 if nonet else 0
                    else:
                        cr6 = (8 if allt else 0) | (2 if nonet else 0)
                    cpu.cr = (cpu.cr & ~(0xF << 4) & M32) | (cr6 << 4)
                return nxt
            return fn
        if xo == 1540:          # mfvscr
            def fn():
                v[d] = bytes(12) + (cpu.vscr & M32).to_bytes(4, "big")
                return nxt
            return fn
        if xo == 1604:          # mtvscr
            def fn():
                cpu.vscr = int.from_bytes(v[b][12:], "big")
                return nxt
            return fn
        op = VX.get(xo)
        if op is None:
            return None

        def fn():
            v[d] = op(v[a], v[b], w)
            return nxt
        return fn

    build.VX = VX
    build.VC = VC
    return build
