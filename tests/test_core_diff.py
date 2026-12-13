"""Differential test: random register states x random instruction encodings, our CPU vs the user's reference
interpreter src/tools/ppcsim.py. Every case the reference supports must give identical results (GPRs, FPRs,
CR fields 0-7 LT/GT/EQ, LR, CTR, next pc, memory).

Known, intentional differences (documented, compared narrowly):
- rlwinm/rlwimi/rlwnm with a wrapping mask: we produce the architected high word, ppcsim clears it -> low 32 bits.
- mulhw/divw/divwu: high word is undefined on hardware -> low 32 bits.
- fmadd family: we use a fused multiply-add (one rounding), ppcsim rounds twice -> allow 1 ulp.
- division by -0.0: IEEE sign here, ppcsim ignores the sign of zero.
- bc with BO=20: capstone calls it bdnz and ppcsim decrements CTR; architecturally it is 'branch always'.
- fctiwz/fctidz of NaN: hardware gives 0x80000000..., ppcsim 0 -> NaN inputs excluded for those.
usage: python tests/test_core_diff.py [cases]
"""
import math
import os
import random
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "src", "tools"))
from ppcsim import Sim  # noqa: E402

from gugaview.core.cpu import CPU, CPUError  # noqa: E402
from gugaview.core.memory import Memory  # noqa: E402

M64 = (1 << 64) - 1
M32 = 0xFFFFFFFF
MEM = 0x20000
CODE = 0x1000
DATA = 0x8000


def enc_d(op, d, a, imm):
    return (op << 26) | (d << 21) | (a << 16) | (imm & 0xFFFF)


def enc_x(op, d, a, b, xo, rc=0):
    return (op << 26) | (d << 21) | (a << 16) | (b << 11) | (xo << 1) | rc


def enc_xo(d, a, b, xo, rc=0):
    return (31 << 26) | (d << 21) | (a << 16) | (b << 11) | (xo << 1) | rc


def enc_m(op, s, a, sh, mb, me, rc=0):
    return (op << 26) | (s << 21) | (a << 16) | (sh << 11) | (mb << 6) | (me << 1) | rc


def enc_md(s, a, sh, mb, xo, rc=0):
    mbf = ((mb & 31) << 1) | (mb >> 5)
    return (30 << 26) | (s << 21) | (a << 16) | ((sh & 31) << 11) | (mbf << 5) | (xo << 2) | ((sh >> 5) << 1) | rc


def enc_a(op, d, a, b, c, xo, rc=0):
    return (op << 26) | (d << 21) | (a << 16) | (b << 11) | (c << 6) | (xo << 1) | rc


R = random.Random(1234)


def rreg():
    return R.randrange(3, 31)


def gen():
    """Return (word, tag) for a random instruction the reference interpreter supports."""
    k = R.randrange(40)
    d, a, b = rreg(), rreg(), rreg()
    imm = R.randrange(-0x8000, 0x8000)
    if k == 0:
        return enc_d(14, d, R.choice([0, a]), imm), "addi"
    if k == 1:
        return enc_d(15, d, R.choice([0, a]), imm), "addis"
    if k == 2:
        return enc_d(R.choice([24, 25]), d, a, imm & 0xFFFF), "ori"
    if k == 3:
        return enc_d(28, d, a, imm & 0xFFFF), "andi."
    if k == 4:
        return enc_d(7, d, a, imm), "mulli"
    if k == 5:
        return enc_d(8, d, a, imm), "subfic"
    if k == 6:
        crf = R.randrange(8)
        L = R.randrange(2)
        return enc_d(11, (crf << 2) | L, a, imm), "cmpi"
    if k == 7:
        crf = R.randrange(8)
        L = R.randrange(2)
        return enc_d(10, (crf << 2) | L, a, imm & 0xFFFF), "cmpli"
    if k == 8:
        crf, L = R.randrange(8), R.randrange(2)
        return enc_x(31, (crf << 2) | L, a, b, R.choice([0, 32])), "cmp"
    if k == 9:
        xo = R.choice([266, 40, 235, 233, 491, 489, 459, 457, 104, 75])
        return enc_xo(d, a, b, xo), {266: "add", 40: "subf", 235: "mullw", 233: "mulld", 491: "divw", 489: "divd",
                                     459: "divwu", 457: "divdu", 104: "neg", 75: "mulhw"}[xo]
    if k == 10:
        xo = R.choice([444, 28, 316, 124, 60])
        return enc_x(31, d, a, b, xo, R.randrange(2) if xo in (444, 28) else 0), "logic"
    if k == 11:
        return enc_x(31, d, a, R.randrange(32), 824), "srawi"
    if k == 12:
        return enc_x(31, d, a, 0, R.choice([986, 922, 954, 26])), "ext"
    if k == 13:
        return enc_m(21, d, a, R.randrange(32), R.randrange(32), R.randrange(32)), "rlwinm"
    if k == 14:
        return enc_m(20, d, a, R.randrange(32), R.randrange(32), R.randrange(32)), "rlwimi"
    if k == 15:
        return enc_md(d, a, R.randrange(64), R.randrange(64), R.randrange(2)), "rldic"
    if k in (16, 17, 18):
        xo = R.choice([21, 20, 25, 18])
        return enc_a(59, d, a, b if xo != 25 else 0, a if xo == 25 else 0, xo), "fs"
    if k == 19:
        xo = R.choice([21, 20, 25, 18])
        return enc_a(63, d, a, b if xo != 25 else 0, b if xo == 25 else 0, xo), "fd"
    if k == 20:
        return enc_a(R.choice([59, 63]), d, a, b, rreg(), R.choice([29, 28, 30, 31])), "fma"
    if k == 21:
        xo = R.choice([72, 40, 264, 12])
        return enc_x(63, d, 0, b, xo), "fun"
    if k == 22:
        return enc_a(63, d, a, b, rreg(), 23), "fsel"
    if k == 23:
        return enc_x(63, d, 0, b, R.choice([15, 815, 846])), "fcvt"
    if k == 24:
        return enc_x(63, R.randrange(8) << 2, a, b, 0), "fcmpu"
    if k == 25:
        return enc_a(R.choice([59, 63]), d, 0, b, 0, 22), "fsqrt"
    # memory: base registers r3..r6 point at DATA
    base = R.randrange(3, 7)
    off = R.randrange(0, 0x100) * 4
    if k in (26, 27, 28):
        op = R.choice([32, 34, 40, 42, 36, 38, 44, 48, 50, 52, 54])
        t = d if d not in (3, 4, 5, 6) else 10
        return enc_d(op, t, base, off), f"mem{op}"
    if k == 29:
        t = d if d not in (3, 4, 5, 6) else 10
        return enc_d(58, t, base, off | R.choice([0, 2])), "ld/lwa"
    if k == 30:
        return enc_d(62, d, base, off), "std"
    if k == 31:
        return enc_d(R.choice([37, 62]), d, base, -16 if R.random() < .5 else 16) | 0, "stwu"
    if k == 32:
        t = d if d not in (3, 4, 5, 6) else 10
        xo = R.choice([23, 87, 151, 215, 21, 149, 279])
        return enc_x(31, t, base, R.randrange(7, 9), xo), "memx"
    if k == 33:     # conditional branch
        bo = R.choice([12, 4, 16, 18])      # BO=20 skipped: capstone mislabels it 'bdnz' (ppcsim follows)
        bi = R.randrange(32)
        bd = R.randrange(-64, 64) * 4
        return (16 << 26) | (bo << 21) | (bi << 16) | (bd & 0xFFFC) | R.randrange(2), "bc"
    if k == 34:
        li = R.randrange(-256, 256) * 4
        return (18 << 26) | (li & 0x03FFFFFC) | R.randrange(2), "b"
    if k == 35:
        bo = R.choice([20, 12, 4])
        return enc_x(19, bo, R.randrange(32), 0, R.choice([16, 528]), R.randrange(2)), "blr/bctr"
    if k == 36:
        return enc_x(19, R.randrange(32), R.randrange(32), R.randrange(32), R.choice([449, 193, 257, 33, 289, 129, 417])), "crop"
    if k == 37:
        return enc_x(31, d, 0, 0, 339) | ((8 & 31) << 16) | ((8 >> 5) << 11), "mflr"
    if k == 38:
        spr = R.choice([8, 9])
        return enc_x(31, d, 0, 0, 467) | ((spr & 31) << 16), "mtspr"
    return enc_x(31, d, a, b, R.choice([24, 536, 27, 539])), "shift"


FPVALS = [0.0, -0.0, 1.0, -1.0, 0.5, 2.0, 3.25, -7.75, 1e10, -1e10, 1e-10, 123456.789, 3.4e38, -3.4e38,
          1e300, 0.1, 255.0, 65536.0, 2147483647.0, -2147483648.0, 4294967296.0, 1e-40, 1e19, -1e19]


def rstate():
    r = [R.choice([0, 1, M64, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0x8000000000000000, R.getrandbits(64),
                   R.getrandbits(32), R.randrange(0, 64), (-R.randrange(1, 1000)) & M64]) for _ in range(32)]
    for i in (3, 4, 5, 6):
        r[i] = DATA + 0x400 + R.randrange(0, 0x40) * 16
    r[7], r[8] = R.randrange(0, 0x100) * 4, R.randrange(0, 0x100) * 8
    f = [R.choice(FPVALS) * R.choice([1, 1, -1]) for _ in range(32)]
    cr = R.getrandbits(32)
    lr = CODE + R.randrange(0, 0x400) * 4
    ctr = R.choice([0, 1, 2, R.randrange(0, 0x400) * 4 + CODE, R.getrandbits(32)])
    data = bytes(R.getrandbits(8) for _ in range(0x1000))
    return r, f, cr, lr, ctr, data


def fbits(x):
    return struct.unpack(">Q", struct.pack(">d", x))[0]


def ulps(x, y):
    if x == y or (x != x and y != y):
        return 0
    if math.isinf(x) or math.isinf(y) or x != x or y != y:
        return 1 << 60
    return abs(fbits(x) - fbits(y))


def run_case(w, tag, st):
    r, f, cr, lr, ctr, data = st
    # reference
    sim = Sim(MEM)
    sim.wr(CODE, struct.pack(">I", w))
    sim.wr(DATA, data)
    sim.r = [x - (1 << 64) if x >> 63 else x for x in r]
    sim.f = list(f)
    sim.cr = [[bool(cr >> (31 - 4 * i - k) & 1) for k in range(4)] for i in range(8)]
    sim.lr, sim.ctr = lr, ctr
    try:
        word = sim.rd(CODE, 4)
        ins = next(sim.md.disasm(word, CODE), None)
        if ins is None:
            return "skip"
        npc_ref = sim.step(ins, CODE, w)
    except (RuntimeError, KeyError, ValueError, IndexError, struct.error, OverflowError):
        return "skip"
    # ours
    mem = Memory()
    mem.map(0, MEM, "all")
    mem.write(CODE, struct.pack(">I", w))
    mem.write(DATA, data)
    cpu = CPU(mem)
    cpu.r = r
    cpu.f = f
    cpu.cr = cr
    cpu.lr, cpu.ctr = lr, ctr
    try:
        npc = cpu.step(CODE)
    except CPUError as e:
        return f"FAIL {tag} {w:08x}: our CPU raised {e} but reference executed it ({ins.mnemonic} {ins.op_str})"
    # compare
    errs = []
    low32 = tag in ("rlwinm", "rlwimi") or ins.mnemonic in ("mulhw", "divw", "divwu", "slwi", "srwi", "clrlwi",
                                                             "rotlwi", "rotlw", "extlwi", "extrwi", "inslwi",
                                                             "insrwi", "rlwinm", "rlwimi")
    for i in range(32):
        a, b = cpu.r[i] & M64, sim.r[i] & M64
        if low32:
            a, b = a & M32, b & M32
        if a != b:
            errs.append(f"r{i}: ours {a:#x} ref {b:#x}")
    for i in range(32):
        a, b = cpu.f[i], sim.f[i]
        tol = 1 if tag == "fma" else 0
        if tag == "fcvt" and f[(w >> 11) & 31] != f[(w >> 11) & 31]:
            continue
        if tag in ("fs", "fd") and ((w >> 1) & 31) == 18 and f[(w >> 11) & 31] == 0.0 and math.isinf(a) and math.isinf(b):
            continue        # x/(-0): we give the IEEE sign, ppcsim ignores the zero's sign
        if ulps(a, b) > tol and not (a != a and b != b):
            errs.append(f"f{i}: ours {a!r} ref {b!r}")
    for i in range(8):
        ours = (cpu.cr >> (28 - 4 * i)) & 0xE
        ref = (sim.cr[i][0] << 3) | (sim.cr[i][1] << 2) | (sim.cr[i][2] << 1)
        if ours != ref:
            errs.append(f"cr{i}: ours {ours:x} ref {ref:x}")
    if (cpu.lr & M32) != (sim.lr & M32):
        errs.append(f"lr ours {cpu.lr:#x} ref {sim.lr:#x}")
    if (cpu.ctr & M64) != (sim.ctr & M64):
        errs.append(f"ctr ours {cpu.ctr:#x} ref {sim.ctr:#x}")
    if (npc & M32) != (npc_ref & M32):
        errs.append(f"next pc ours {npc:#x} ref {npc_ref:#x}")
    if mem.read(DATA, 0x1000) != bytes(sim.mem[DATA:DATA + 0x1000]):
        errs.append("memory differs")
    if errs:
        return f"FAIL {tag} {w:08x} ({ins.mnemonic} {ins.op_str}): " + "; ".join(errs[:4])
    return "ok"


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20000
    stats = {"ok": 0, "skip": 0}
    fails = []
    for _ in range(n):
        w, tag = gen()
        res = run_case(w, tag, rstate())
        if res.startswith("FAIL"):
            fails.append(res)
        else:
            stats[res] += 1
    for x in fails[:30]:
        print(x)
    print(f"{n} cases: {stats['ok']} identical, {stats['skip']} not supported by the reference, {len(fails)} mismatches")
    print("DIFF OK" if not fails else "DIFF FAILURES")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
