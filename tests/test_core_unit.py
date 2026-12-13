"""Unit tests for gugaview.core: memory, control features, carries, rotates, VMX and FP corner cases.
usage: python tests/test_core_unit.py      (also works under pytest)
"""
import math
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from gugaview.core.cpu import CPU, CPUError, HOOK_JUMP, MAGIC_RET, PASS, StepLimit, b2f, f2b  # noqa: E402
from gugaview.core.memory import Memory, MemoryFault  # noqa: E402

M64 = (1 << 64) - 1
CODE = 0x10000


def mk(words, data=None):
    m = Memory()
    m.map(CODE, 0x10000, "code")
    m.map(0x20000, 0x20000, "data")
    m.write(CODE, b"".join(struct.pack(">I", w) for w in words))
    if data:
        m.write(0x20000, data)
    return m, CPU(m)


def run1(words, setup=None):
    m, c = mk(list(words) + [0x4E800020])
    if setup:
        setup(c, m)
    c.lr = MAGIC_RET
    c.run(CODE, MAGIC_RET)
    return c, m


def vreg(*words):
    return struct.pack(">4I", *words)


def vf(*xs):
    return struct.pack(">4f", *xs)


# ---------------------------------------------------------------- memory
def test_memory_basic():
    m = Memory()
    m.map(0x1000, 0x20000, "a")
    m.w32(0x1000, 0xDEADBEEF)
    assert m.u32(0x1000) == 0xDEADBEEF and m.u8(0x1000) == 0xDE and m.u16(0x1002) == 0xBEEF
    m.w64(0x10FFC, 0x0102030405060708)            # crosses a 64 KiB page
    assert m.u64(0x10FFC) == 0x0102030405060708
    m.wf32(0x2000, 1.5)
    assert m.f32(0x2000) == 1.5
    m.wcstr(0x3000, "hello")
    assert m.cstr(0x3000) == "hello"
    try:
        m.u32(0x900000)
        assert False
    except MemoryFault as e:
        assert e.addr == 0x900000 and not e.write
    try:
        m.write(0x2FFF0, b"x" * 0x20)               # crosses into an unmapped page: nothing may change
        assert False
    except MemoryFault:
        assert m.read(0x2FFF0, 0x10) == bytes(0x10)
    seen = []
    m.on_write = [lambda a, n: seen.append((a, n))]
    m.w16(0x4000, 7)
    assert seen == [(0x4000, 2)]
    assert m.region_at(0x1500)[2] == "a" and m.region_at(0x900000) is None


# ---------------------------------------------------------------- integer
def test_carry_and_rotates():
    # li r3,-1 ; addic r4,r3,1 (CA=1, r4=0) ; adde r5,r0,r0 with r0=0 -> r5 = CA = 1
    c, _ = run1([0x3860FFFF, 0x30830001, 0x38000000, 0x7CA00114])
    assert c.r[4] == 0 and c.r[5] == 1
    # srawi r4,r3,4 with r3 = -17 -> -2, CA=1 (bits shifted out)
    c, _ = run1([0x3860FFEF, 0x7C642670])
    assert c.r[4] == (-2) & M64 and c.ca == 1
    # rlwinm r4,r3,0,28,3 (wrap mask) with r3 = 0xF000000F: architected result has the word copied high
    def st(c_, m_):
        c_.r[3] = 0xF000000F
    c, _ = run1([0x54640706], st)
    assert c.r[4] == 0xF000000FF000000F, hex(c.r[4])
    # rldicl r4,r3,8,56 -> top byte
    def st2(c_, m_):
        c_.r[3] = 0xAB00000000000000
    c, _ = run1([0x78644020], st2)
    assert c.r[4] == 0xAB, hex(c.r[4])
    # divw by zero -> 0 ; divdu
    c, _ = run1([0x38600007, 0x38800000, 0x7CA323D6])
    assert c.r[5] == 0
    # cntlzd / popcntb / mulhdu
    def st3(c_, m_):
        c_.r[3] = 1 << 40
        c_.r[4] = M64
    c, _ = run1([0x7C650074, 0x7C6600F4, 0x7CE32012], st3)
    assert c.r[5] == 23 and c.r[6] == 0x0000010000000000 and c.r[7] == (1 << 40) - 1


def test_record_and_cr():
    # li r3,-5 ; or. r4,r3,r3 -> CR0 LT ; cmplwi cr7,r3,0 -> GT
    c, _ = run1([0x3860FFFB, 0x7C641B79, 0x2B830000])
    assert c.cr_field(0) == 8 and c.cr_field(7) == 4
    # mtcrf 0x80,r3 then mfcr r5
    def st(c_, m_):
        c_.r[3] = 0xA0000000
    c, _ = run1([0x7C680120, 0x7CA00026], st)
    assert c.r[5] == 0xA0000000


def test_loads_stores_vmx_mem():
    data = bytes(range(64))
    # lis r3,2 (0x20000); lvx v1,0,r3 ; li r4,3 ; lvlx v2,r3,r4 ; lvrx v3,r3,r4 ; lvsl v4,r3,r4 ; stvx v1,r3,r5(r5=16)
    c, m = run1([0x3C600002, 0x7C2018CE, 0x38800003, 0x7C43240E, 0x7C63244E, 0x7C83200C, 0x38A00010, 0x7C2329CE],
                lambda c_, m_: m_.write(0x20000, data))
    assert c.v[1] == data[:16]
    assert c.v[2] == data[3:16] + bytes(3)
    assert c.v[3] == bytes(13) + data[0:3]
    assert c.v[4] == bytes(range(3, 19))
    assert m.read(0x20010, 16) == data[:16]
    # lwbrx / stwbrx
    c, m = run1([0x3C600002, 0x7C801C2C, 0x7C801D2C],
                lambda c_, m_: m_.write(0x20000, b"\x01\x02\x03\x04"))
    assert c.r[4] == 0x04030201 and m.read(0x20000, 4) == b"\x01\x02\x03\x04"


def test_vmx_ops():
    m, c = mk([0x4E800020])
    def op(w, va=None, vb=None, vc=None):
        if va is not None:
            c.v[1] = va
        if vb is not None:
            c.v[2] = vb
        if vc is not None:
            c.v[3] = vc
        fn = c.decode_word(w, CODE)
        assert fn is not None, hex(w)
        fn()
        return c.v[4]
    VX = lambda xo: (4 << 26) | (4 << 21) | (1 << 16) | (2 << 11) | xo
    VA = lambda xo: (4 << 26) | (4 << 21) | (1 << 16) | (2 << 11) | (3 << 6) | xo
    a, b = vreg(1, 2, 3, 0xFFFFFFFF), vreg(10, 20, 30, 1)
    assert op(VX(128), a, b) == vreg(11, 22, 33, 0)                 # vadduwm
    assert op(VX(640), a, b) == vreg(11, 22, 33, 0xFFFFFFFF)        # vadduws saturates
    assert op(VX(1220), a, b) == bytes(x ^ y for x, y in zip(a, b))  # vxor
    assert op(VX(140), a, b) == vreg(1, 10, 2, 20)                  # vmrghw
    assert op(VX(396), a, b) == vreg(3, 30, 0xFFFFFFFF, 1)          # vmrglw
    w = (4 << 26) | (4 << 21) | (2 << 16) | (2 << 11) | 652            # vspltw v4,v2,2
    assert op(w, None, b) == vreg(30, 30, 30, 30)
    w = (4 << 26) | (4 << 21) | (0x1D << 16) | 908                   # vspltisw v4,-3
    assert op(w) == vreg(*[(-3) & 0xFFFFFFFF] * 4)
    assert op(VX(10), vf(1, 2, 3, 4), vf(.5, .5, .5, .5)) == vf(1.5, 2.5, 3.5, 4.5)   # vaddfp
    assert op(VA(46), vf(2, 2, 2, 2), vf(1, 1, 1, 1), vf(3, 4, 5, 6)) == vf(7, 9, 11, 13)  # vmaddfp a*c+b
    perm = bytes([31 - i for i in range(16)])
    assert op(VA(43), bytes(range(16)), bytes(range(16, 32)), perm) == bytes(range(31, 15, -1))  # vperm
    sld = (4 << 26) | (4 << 21) | (1 << 16) | (2 << 11) | (4 << 6) | 44   # vsldoi v4,v1,v2,4
    assert op(sld, bytes(range(16)), bytes(range(16, 32))) == bytes(range(4, 20))
    # vcmpeqfp. -> CR6 all-true
    w = VX(198 | 1024)
    op(w, vf(1, 2, 3, 4), vf(1, 2, 3, 4))
    assert c.cr_field(6) == 8
    # vctsxs / vcfsx round trip
    VB = lambda xo: (4 << 26) | (4 << 21) | (2 << 11) | xo          # uimm (vA field) = 0
    assert op(VB(970), None, vf(1.9, -2.9, 1e20, -1e20)) == vreg(1, (-2) & 0xFFFFFFFF, 0x7FFFFFFF, 0x80000000)
    assert op(VB(842), None, vreg(7, (-8) & 0xFFFFFFFF, 0, 1)) == vf(7, -8, 0, 1)


# ---------------------------------------------------------------- FP
def test_fp():
    m, c = mk([0x4E800020])
    def fop(w, fa=0.0, fb=0.0, fc=0.0):
        c.f[1], c.f[2], c.f[3] = fa, fb, fc
        fn = c.decode_word(w, CODE)
        fn()
        return c.f[4]
    A = lambda op, xo: (op << 26) | (4 << 21) | (1 << 16) | (2 << 11) | (3 << 6) | (xo << 1)
    X = lambda xo: (63 << 26) | (4 << 21) | (2 << 11) | (xo << 1)
    assert fop(A(59, 21), 0.1, 0.2) == struct.unpack(">f", struct.pack(">f", 0.1 + 0.2))[0]
    assert fop(A(63, 18), 1.0, -0.0) == -math.inf
    assert math.isnan(fop(A(63, 18), 0.0, 0.0))
    assert fop(A(59, 25), 3.4e38, 0, 10.0) == math.inf          # fmuls overflow -> inf
    assert f2b(fop(X(15), 0, 3.99e9)) & 0xFFFFFFFF == 0x7FFFFFFF  # fctiwz saturates
    assert f2b(fop(X(15), 0, -7.9)) & 0xFFFFFFFF == (-7) & 0xFFFFFFFF
    assert f2b(fop(X(815), 0, float("nan"))) == 0x8000000000000000
    assert fop(X(846), 0, b2f((-5) & M64)) == -5.0                # fcfid
    assert fop(A(63, 23), -0.0, 9.0, 4.0) == 4.0                   # fsel: -0 >= 0 -> c
    assert fop(A(63, 23), float("nan"), 9.0, 4.0) == 9.0
    # fcmpu cr1: unordered
    c.f[1], c.f[2] = float("nan"), 1.0
    c.decode_word((63 << 26) | (1 << 23) | (1 << 16) | (2 << 11), CODE)()
    assert c.cr_field(1) == 1


# ---------------------------------------------------------------- control
def test_hooks_and_call():
    # 0x10000: bl 0x10100 ; addi r3,r3,1 ; blr       0x10100: hooked (HLE returns 41)
    m, c = mk([0x48000101 - 0, 0x38630001, 0x4E800020] + [0] * 61 + [0x7FE00008])   # 0x10100 = trap if executed
    # fix the bl: offset 0x100
    m.w32(CODE, 0x48000101)
    calls = []
    def hle(cpu):
        calls.append(cpu.pc)
        cpu.r[3] = 41
    c.hooks[0x10100] = hle
    # need to preserve LR across bl: wrap in a frame
    prog = [0x7C0802A6, 0xF8010010, 0xF821FF91, 0x48000101 - 12, 0x38630001, 0x38210070, 0xE8010010,
            0x7C0803A6, 0x4E800020]
    m.write(0x10200, b"".join(struct.pack(">I", w) for w in prog))
    m.w32(0x1020C, 0x48000000 | ((0x10100 - 0x1020C) & 0x03FFFFFC) | 1)
    assert c.call(0x10200) == 42 and calls == [0x10100]
    # HOOK_JUMP
    def jump(cpu):
        cpu.r[3] = 100
        cpu.pc = 0x10004              # the "addi r3,r3,1 ; blr"
        return HOOK_JUMP
    c.hooks[0x10100] = jump
    m.w32(0x10300, 0x48000000 | ((0x10100 - 0x10300) & 0x03FFFFFC))   # b 0x10100
    assert c.call(0x10300) == 101
    # PASS: range hook lets the real instruction run (li r3,7 ; blr at 0x10400)
    m.write(0x10400, struct.pack(">II", 0x38600007, 0x4E800020))
    del c.hooks[0x10100]
    c.range_hooks.append((0x10400, 0x10408, lambda cpu: PASS))
    assert c.call(0x10400) == 7
    c.range_hooks.clear()
    # nested call from a hook with register preservation
    m.write(0x10500, struct.pack(">II", 0x3860002A, 0x4E800020))       # li r3,42 ; blr
    def nest(cpu):
        v = cpu.call(0x10500)
        cpu.r[3] = v + 1
    c.hooks[0x10600] = nest
    m.w32(0x10700, 0x48000000 | ((0x10600 - 0x10700) & 0x03FFFFFC))
    c.r[30] = 0x1234
    assert c.call(0x10700) == 43 and c.r[30] == 0x1234


def test_syscall_stop_and_steplimit():
    # li r11,141 ; sc ; li r3,5 ; blr
    m, c = mk([0x39600 << 12 | 0, 0x3960008D, 0x44000002, 0x38600005, 0x4E800020])
    seen = []
    def sysc(cpu):
        seen.append(cpu.r[11])
        cpu.r[3] = 0
        cpu.request_stop()
    c.syscall = sysc
    c.lr = MAGIC_RET
    pc = c.run(CODE + 4, MAGIC_RET)
    assert c.stopped and pc == CODE + 12 and seen == [141]
    pc = c.run(pc, MAGIC_RET)
    assert not c.stopped and c.r[3] == 5
    # step limit on an infinite loop
    m.w32(CODE + 0x100, 0x48000000)       # b .
    try:
        c.run(CODE + 0x100, MAGIC_RET, max_steps=1000)
        assert False
    except StepLimit:
        pass
    # undecodable
    m.w32(CODE + 0x200, 0x00000000)
    try:
        c.run(CODE + 0x200, MAGIC_RET)
        assert False
    except CPUError as e:
        assert e.pc == CODE + 0x200


def test_self_modifying_code():
    # li r3,1 ; blr  -> run, patch to li r3,2 through memory, run again
    m, c = mk([0x38600001, 0x4E800020])
    assert c.call(CODE) == 1
    m.w32(CODE, 0x38600002)
    assert c.call(CODE) == 2
    # guest store patches the code: stw r4,0(r5) with r4 = li r3,3
    m.write(CODE + 0x40, struct.pack(">IIII", 0x90850000, 0x4E800020, 0, 0))
    c.r[4], c.r[5] = 0x38600003, CODE
    c.call(CODE + 0x40, preserve=False)
    c.r[4], c.r[5] = 0, 0
    assert c.call(CODE) == 3


def test_tb_and_spr():
    m, c = mk([0x7C6C42E6, 0x7C8902A6, 0x4E800020])     # mftb r3 ; mfctr r4
    c.time_base = lambda: 123456
    c.ctr = 77
    c.lr = MAGIC_RET
    c.run(CODE, MAGIC_RET)
    assert c.r[3] == 123456 and c.r[4] == 77


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for t in tests:
        try:
            t()
            print("PASS", t.__name__)
        except Exception as e:      # noqa: BLE001
            bad += 1
            import traceback
            print("FAIL", t.__name__, repr(e))
            traceback.print_exc()
    print("UNIT OK" if not bad else f"UNIT FAILURES: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
