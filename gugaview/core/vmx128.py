"""Xbox 360 (Xenon) additions to the PPC interpreter.

install(cpu) turns a CPU built for the Cell into a Xenon one:
  * 128 vector registers and the VMX128 encodings (primary opcodes 4, 5, 6), decoded the way Xenia's
    ppc-table-gen tables decode them (BSD, see hle/x360/LICENSE-xenia.txt)
  * dcbz zeroes a 32-byte line, dcbz128 (dcbz with RT=1) a 128-byte line
  * mfmsr / mtmsr / mtmsrd (XDK code toggles EE around short critical sections)
The Cell core itself (cpu.py) is unchanged; PS3 sessions never call install().
"""
from __future__ import annotations

import math
import struct

from .cpu import CPUError, M32, fdiv, fma, _F32, _to_int_sat

_V4f = struct.Struct(">4f")
_V4I = struct.Struct(">4I")
_V8H = struct.Struct(">8H")
INF = float("inf")
NAN = float("nan")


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


def _half_to_float(h):
    return struct.unpack(">e", struct.pack(">H", h & 0xFFFF))[0]


def _float_to_half(x):
    try:
        return struct.unpack(">H", struct.pack(">e", x))[0]
    except (OverflowError, struct.error):
        return 0x7C00 if x > 0 else 0xFC00


def _fields(w):
    vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
    va = ((w >> 16) & 31) | (((w >> 5) & 1) << 5) | (((w >> 10) & 1) << 6)
    vb = ((w >> 11) & 31) | ((w & 3) << 5)
    return vd, va, vb


def install(cpu):
    """Extend `cpu` for Xbox 360 code. Safe to call once per CPU."""
    if getattr(cpu, "xenon", False):
        return
    cpu.xenon = True
    cpu.msr = 0x8000                       # EE set, user mode
    v = cpu._v
    if len(v) < 128:
        v.extend([bytes(16)] * (128 - len(v)))   # keep list identity: builders hold this list
    B = cpu._builders
    std4 = B[4]
    VX, VC = std4.VX, std4.VC
    mem = cpu.mem
    r = cpu._r
    m_read, m_write = mem.read, mem.write

    def ea(a, b):
        if a == 0:
            return lambda: r[b] & M32
        return lambda: (r[a] + r[b]) & M32

    # ------------------------------------------------------------------ VX128_1 loads / stores (opcode 4)
    def ld_st(w, pc):
        key = (w >> 4) & 0x7F
        vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
        a, b = (w >> 16) & 31, (w >> 11) & 31
        eaf, nxt = ea(a, b), pc + 4
        if key in (0b0001100, 0b0101100):          # lvx128 / lvxl128
            def fn():
                v[vd] = m_read(eaf() & ~15, 16)
                return nxt
        elif key in (0b0011100, 0b0111100):        # stvx128 / stvxl128
            def fn():
                m_write(eaf() & ~15, v[vd])
                return nxt
        elif key in (0b1000000, 0b1100000):        # lvlx128 / lvlxl128
            def fn():
                e = eaf()
                n = 16 - (e & 15)
                v[vd] = m_read(e, n) + bytes(16 - n)
                return nxt
        elif key in (0b1000100, 0b1100100):        # lvrx128 / lvrxl128
            def fn():
                e = eaf()
                n = e & 15
                v[vd] = bytes(16 - n) + (m_read(e & ~15, n) if n else b"")
                return nxt
        elif key in (0b1010000, 0b1110000):        # stvlx128 / stvlxl128
            def fn():
                e = eaf()
                n = 16 - (e & 15)
                m_write(e, v[vd][:n])
                return nxt
        elif key in (0b1010100, 0b1110100):        # stvrx128 / stvrxl128
            def fn():
                e = eaf()
                n = e & 15
                if n:
                    m_write(e & ~15, v[vd][16 - n:])
                return nxt
        elif key in (0b0000000, 0b0000100):        # lvsl128 / lvsr128
            right = key == 0b0000100

            def fn():
                sh = eaf() & 15
                base = 16 - sh if right else sh
                v[vd] = bytes((base + i) & 0xFF for i in range(16))
                return nxt
        elif key == 0b0001000:                     # lvewx128
            def fn():
                e = eaf() & ~3
                o = e & 15
                cur = bytearray(v[vd])
                cur[o:o + 4] = m_read(e, 4)
                v[vd] = bytes(cur)
                return nxt
        elif key == 0b0011000:                     # stvewx128
            def fn():
                e = eaf() & ~3
                o = e & 15
                m_write(e, v[vd][o:o + 4])
                return nxt
        else:
            return None
        return fn

    def op4(w, pc):
        if (w & 3) == 3 and ((w >> 4) & 3) == 0:
            fn = ld_st(w, pc)
            if fn is not None:
                return fn
        fn = std4(w, pc)
        if fn is not None:
            return fn
        if (w >> 4) & 1:                           # vsldoi128
            vd, va, vb = _fields(w)
            sh = (w >> 6) & 15
            nxt = pc + 4

            def fn():
                v[vd] = (v[va] + v[vb])[sh:sh + 16]
                return nxt
            return fn
        return None

    # ------------------------------------------------------------------ opcode 5: VX128 arithmetic
    def binop(func):
        def build(w, pc):
            vd, va, vb = _fields(w)
            nxt = pc + 4

            def fn():
                v[vd] = func(v[va], v[vb], w)
                return nxt
            return fn
        return build

    def fbin(func):
        return binop(lambda a, b, w: _pack4f([func(x, y) for x, y in zip(_vf(a), _vf(b))]))

    def madd_d(kind):
        def build(w, pc):
            vd, va, vb = _fields(w)
            nxt = pc + 4

            def fn():
                fa, fb, fd = _vf(v[va]), _vf(v[vb]), _vf(v[vd])
                if kind == "maddfp":        # d = a*b + d
                    res = [fma(x, y, z) for x, y, z in zip(fa, fb, fd)]
                elif kind == "maddcfp":     # d = a*d + b
                    res = [fma(x, z, y) for x, y, z in zip(fa, fb, fd)]
                else:                       # nmsubfp: d = -(a*b - d)
                    res = [-fma(x, y, -z) for x, y, z in zip(fa, fb, fd)]
                v[vd] = _pack4f(res)
                return nxt
            return fn
        return build

    def dot(n):
        def f(a, b, w):
            fa, fb = _vf(a), _vf(b)
            s = 0.0
            for i in range(n):
                s += fa[i] * fb[i]
            return _pack4f([s] * 4)
        return binop(f)

    def vperm128(w, pc):
        vd, va, vb = _fields(w)
        vc = (w >> 6) & 7
        nxt = pc + 4

        def fn():
            ab = v[va] + v[vb]
            v[vd] = bytes(ab[x & 31] for x in v[vc])
            return nxt
        return fn

    def vsel128(w, pc):
        vd, va, vb = _fields(w)
        nxt = pc + 4

        def fn():
            ia, ib, ic = (int.from_bytes(v[x], "big") for x in (va, vb, vd))
            v[vd] = ((ia & ~ic) | (ib & ic)).to_bytes(16, "big")
            return nxt
        return fn

    OP5 = {
        0b000001: fbin(lambda x, y: x + y),                  # vaddfp128
        0b000101: fbin(lambda x, y: x - y),                  # vsubfp128
        0b001001: fbin(lambda x, y: x * y),                  # vmulfp128
        0b001101: madd_d("maddfp"),                          # vmaddfp128
        0b010001: madd_d("maddcfp"),                         # vmaddcfp128
        0b010101: madd_d("nmsubfp"),                         # vnmsubfp128
        0b011001: dot(3),                                    # vmsum3fp128
        0b011101: dot(4),                                    # vmsum4fp128
        0b100000: binop(VX[398]),                            # vpkshss128
        0b100001: binop(VX[1028]),                           # vand128
        0b100100: binop(VX[270]),                            # vpkshus128
        0b100101: binop(VX[1092]),                           # vandc128
        0b101000: binop(VX[462]),                            # vpkswss128
        0b101001: binop(VX[1284]),                           # vnor128
        0b101100: binop(VX[334]),                            # vpkswus128
        0b101101: binop(VX[1156]),                           # vor128
        0b110000: binop(VX[14]),                             # vpkuhum128
        0b110001: binop(VX[1220]),                           # vxor128
        0b110100: binop(VX[142]),                            # vpkuhus128
        0b110101: vsel128,                                   # vsel128
        0b111000: binop(VX[78]),                             # vpkuwum128
        0b111001: binop(VX[1036]),                           # vslo128
        0b111100: binop(VX[206]),                            # vpkuwus128
        0b111101: binop(VX[1100]),                           # vsro128
    }

    def op5(w, pc):
        if ((w >> 9) & 1) == 0 and ((w >> 4) & 1) == 0:
            return vperm128(w, pc)
        bld = OP5.get((((w >> 6) & 0xF) << 2) | ((w >> 4) & 1))
        return bld(w, pc) if bld else None

    # ------------------------------------------------------------------ opcode 6
    def unop(func):
        """VX128_3 forms: vD = func(vB, w); func reads UIMM from (w >> 16) & 31 like the VX ops do."""
        def build(w, pc):
            vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
            vb = ((w >> 11) & 31) | ((w & 3) << 5)
            nxt = pc + 4

            def fn():
                v[vd] = func(v[vb], v[vb], w)
                return nxt
            return fn
        return build

    def vx_unop(xo):
        f = VX[xo]
        return unop(lambda a, b, w: f(a, b, w))

    def vpermwi128(w, pc):
        vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
        vb = ((w >> 11) & 31) | ((w & 3) << 5)
        perm = ((w >> 16) & 31) | (((w >> 6) & 7) << 5)
        sel = [(perm >> 6) & 3, (perm >> 4) & 3, (perm >> 2) & 3, perm & 3]
        nxt = pc + 4

        def fn():
            src = v[vb]
            v[vd] = b"".join(src[4 * i:4 * i + 4] for i in sel)
            return nxt
        return fn

    def vrlimi128(w, pc):
        vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
        vb = ((w >> 11) & 31) | ((w & 3) << 5)
        imm = (w >> 16) & 31
        rot = (w >> 6) & 3
        nxt = pc + 4

        def fn():
            src = v[vb]
            words = [src[4 * ((i + rot) & 3):4 * ((i + rot) & 3) + 4] for i in range(4)]
            cur = v[vd]
            v[vd] = b"".join(words[i] if (imm >> (3 - i)) & 1 else cur[4 * i:4 * i + 4] for i in range(4))
            return nxt
        return fn

    def vupkd3d128(w, pc):
        vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
        vb = ((w >> 11) & 31) | ((w & 3) << 5)
        typ = ((w >> 16) & 31) >> 2
        nxt = pc + 4
        if typ == 0:                               # D3DCOLOR (ARGB8 in word 3) -> 1.0 + c/2^22 per channel
            def conv(src):
                c = struct.unpack(">I", src[12:16])[0]
                ch = [(c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF, (c >> 24) & 0xFF]   # r g b a
                return _V4I.pack(*[0x3F800000 | x for x in ch])
        elif typ == 3:                             # FLOAT16_2: halves in word 3 -> x, y, 0, 1
            def conv(src):
                h = struct.unpack(">HH", src[12:16])
                return _pack4f([_half_to_float(h[0]), _half_to_float(h[1]), 0.0, 1.0])
        elif typ == 5:                             # FLOAT16_4: halves in words 2-3
            def conv(src):
                h = struct.unpack(">4H", src[8:16])
                return _pack4f([_half_to_float(x) for x in h])
        else:
            return None

        def fn():
            v[vd] = conv(v[vb])
            return nxt
        return fn

    def vpkd3d128(w, pc):
        vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
        vb = ((w >> 11) & 31) | ((w & 3) << 5)
        imm = (w >> 16) & 31
        typ, pack, shift = imm >> 2, imm & 3, (w >> 6) & 3
        nxt = pc + 4
        if typ != 0 or pack != 1:
            return None                            # only D3DCOLOR packed to 32 bits (the common case)

        def fn():
            fx = _vf(v[vb])

            def ch(x):
                if x != x:
                    return 0
                raw = struct.unpack(">I", struct.pack(">f", x))[0]
                if raw >= 0x3F800000 and raw <= 0x3F8000FF:
                    return raw & 0xFF
                return 0xFF if x > 1.0 else 0
            r_, g_, b_, a_ = (ch(x) for x in fx)
            word = (a_ << 24) | (r_ << 16) | (g_ << 8) | b_
            cur = bytearray(v[vd])
            slot = 3 - shift
            cur[4 * slot:4 * slot + 4] = word.to_bytes(4, "big")
            v[vd] = bytes(cur)
            return nxt
        return fn

    def cmp128(xo_std):
        cmp = VC[xo_std]

        def build(w, pc):
            vd, va, vb = _fields(w)
            record = bool((w >> 6) & 1)
            nxt = pc + 4

            def fn():
                res = cmp(v[va], v[vb])
                v[vd] = res
                if record:
                    allt = res == b"\xff" * 16
                    nonet = res == bytes(16)
                    cr6 = (2 if nonet else 0) if xo_std == 966 else ((8 if allt else 0) | (2 if nonet else 0))
                    cpu.cr = (cpu.cr & ~(0xF << 4) & M32) | (cr6 << 4)
                return nxt
            return fn
        return build

    def upk(xo_b, xo_h):
        def build(w, pc):
            _vd, va, _vb = _fields(w)
            return binop(VX[xo_h] if va == 0x60 else VX[xo_b])(w, pc)
        return build

    OP6_A = {                       # key: (w >> 4) & 0x7F (bits 21-27)
        0b0100011: vx_unop(970),    # vcfpsxws128 (vctsxs)
        0b0100111: vx_unop(906),    # vcfpuxws128 (vctuxs)
        0b0101011: vx_unop(842),    # vcsxwfp128 (vcfsx)
        0b0101111: vx_unop(778),    # vcuxwfp128 (vcfux)
        0b0110011: vx_unop(714),    # vrfim128
        0b0110111: vx_unop(522),    # vrfin128
        0b0111011: vx_unop(650),    # vrfip128
        0b0111111: vx_unop(586),    # vrfiz128
        0b1100011: vx_unop(266),    # vrefp128
        0b1100111: vx_unop(330),    # vrsqrtefp128
        0b1101011: vx_unop(394),    # vexptefp128
        0b1101111: vx_unop(458),    # vlogefp128
        0b1110011: vx_unop(652),    # vspltw128
        0b1110111: vx_unop(908),    # vspltisw128
        0b1111111: vupkd3d128,
    }
    OP6_C = {                       # key: ((w >> 7) & 7) << 3 | (w >> 4) & 1
        0b000000: cmp128(198),      # vcmpeqfp128
        0b001000: cmp128(454),      # vcmpgefp128
        0b010000: cmp128(710),      # vcmpgtfp128
        0b011000: cmp128(966),      # vcmpbfp128
        0b100000: cmp128(134),      # vcmpequw128
    }
    OP6_D = {                       # key: ((w >> 6) & 0xF) << 2 | (w >> 4) & 1
        0b000101: binop(VX[132]),   # vrlw128
        0b001101: binop(VX[388]),   # vslw128
        0b010101: binop(VX[900]),   # vsraw128
        0b011101: binop(VX[644]),   # vsrw128
        0b101000: binop(VX[1034]),  # vmaxfp128
        0b101100: binop(VX[1098]),  # vminfp128
        0b110000: binop(VX[140]),   # vmrghw128
        0b110100: binop(VX[396]),   # vmrglw128
        0b111000: upk(526, 590),    # vupkhsb128 (vupkhsh128 when VA == 0x60)
        0b111100: upk(654, 718),    # vupklsb128 (vupklsh128 when VA == 0x60)
    }

    def op6(w, pc):
        if (((w >> 9) & 3) << 5 | ((w >> 4) & 3)) == 0b0100001:
            return vpermwi128(w, pc)
        k = (((w >> 8) & 7) << 4) | ((w >> 4) & 3)
        if k == 0b1100001:
            return vpkd3d128(w, pc)
        if k == 0b1110001:
            return vrlimi128(w, pc)
        bld = OP6_A.get((w >> 4) & 0x7F)
        if bld is not None:
            return bld(w, pc)
        bld = OP6_C.get((((w >> 7) & 7) << 3) | ((w >> 4) & 1))
        if bld is not None:
            return bld(w, pc)
        bld = OP6_D.get((((w >> 6) & 0xF) << 2) | ((w >> 4) & 1))
        if bld is not None:
            return bld(w, pc)
        return None

    # ------------------------------------------------------------------ opcode 31 overrides
    std31 = B[31]

    def op31(w, pc):
        xo = (w >> 1) & 0x3FF
        if xo == 1014:                             # dcbz (32 bytes) / dcbz128 (RT = 1, 128 bytes)
            a, b = (w >> 16) & 31, (w >> 11) & 31
            size = 128 if ((w >> 21) & 31) == 1 else 32
            eaf, nxt, zero = ea(a, b), pc + 4, bytes(size)

            def fn():
                m_write(eaf() & ~(size - 1), zero)
                return nxt
            return fn
        if xo == 83:                               # mfmsr
            d, nxt = (w >> 21) & 31, pc + 4

            def fn():
                r[d] = cpu.msr
                return nxt
            return fn
        if xo in (146, 178):                       # mtmsr / mtmsrd (L=1: only EE/RI)
            s, nxt = (w >> 21) & 31, pc + 4
            lbit = (w >> 16) & 1

            def fn():
                if lbit:
                    cpu.msr = (cpu.msr & ~0x8002) | (r[s] & 0x8002)
                else:
                    cpu.msr = r[s] & 0xFFFFFFFFFFFFFFFF
                return nxt
            return fn
        return std31(w, pc)

    B[4], B[5], B[6], B[31] = op4, op5, op6, op31
    cpu.code.clear()


def supported(cpu, w):
    """True if the (installed) CPU decodes word w."""
    try:
        return cpu._builders[w >> 26] is not None and cpu._builders[w >> 26](w, 0x10000) is not None
    except CPUError:
        return False


__all__ = ["install", "supported", "math", "fdiv", "_to_int_sat"]
