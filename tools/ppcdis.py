"""Tiny PowerPC disassembler for quick looks at menu code (common integer/branch/load/store forms only)."""
import struct


def _s16(x):
    return x - 0x10000 if x & 0x8000 else x


def dis(w, pc):
    op = w >> 26
    rt, ra, rb = (w >> 21) & 31, (w >> 16) & 31, (w >> 11) & 31
    imm = w & 0xFFFF
    names = {32: "lwz", 33: "lwzu", 34: "lbz", 35: "lbzu", 36: "stw", 37: "stwu", 38: "stb", 39: "stbu", 40: "lhz",
             42: "lha", 44: "sth", 48: "lfs", 50: "lfd", 52: "stfs", 54: "stfd"}
    if op in names:
        return f"{names[op]} {'f' if op >= 48 else 'r'}{rt}, {_s16(imm)}(r{ra})"
    if op == 58:
        return f"{['ld', 'ldu', 'lwa'][w & 3]} r{rt}, {_s16(imm & ~3)}(r{ra})"
    if op == 62:
        return f"{['std', 'stdu'][w & 1]} r{rt}, {_s16(imm & ~3)}(r{ra})"
    if op == 14:
        return f"li r{rt}, {_s16(imm)}" if ra == 0 else f"addi r{rt}, r{ra}, {_s16(imm)}"
    if op == 15:
        return f"lis r{rt}, {imm:#x}" if ra == 0 else f"addis r{rt}, r{ra}, {imm:#x}"
    if op in (24, 25, 26, 28, 29):
        return f"{ {24: 'ori', 25: 'oris', 26: 'xori', 28: 'andi.', 29: 'andis.'}[op]} r{ra}, r{rt}, {imm:#x}"
    if op == 10:
        return f"cmpl{'d' if w & 0x200000 else 'w'}i cr{rt >> 2}, r{ra}, {imm:#x}"
    if op == 11:
        return f"cmp{'d' if w & 0x200000 else 'w'}i cr{rt >> 2}, r{ra}, {_s16(imm)}"
    if op == 18:
        li = w & 0x03FFFFFC
        if li & 0x02000000:
            li -= 0x04000000
        return f"b{'l' if w & 1 else ''} {(pc + li) & 0xFFFFFFFF:#x}"
    if op == 16:
        bd = w & 0xFFFC
        if bd & 0x8000:
            bd -= 0x10000
        return f"bc{'l' if w & 1 else ''} {rt},{ra}, {(pc + bd) & 0xFFFFFFFF:#x}"
    if op == 19:
        xo = (w >> 1) & 0x3FF
        return {16: "bclr" + (f" {rt},{ra}" if w != 0x4E800020 else ""), 528: "bcctr" + ("l" if w & 1 else "")}.get(
            xo, f"op19 xo={xo}")
    if op == 21:
        sh, mb, me = rb, (w >> 6) & 31, (w >> 1) & 31
        return f"rlwinm r{ra}, r{rt}, {sh}, {mb}, {me}"
    if op == 31:
        xo = (w >> 1) & 0x3FF
        if xo == 0:
            return f"cmp{'d' if w & 0x200000 else 'w'} cr{rt >> 2}, r{ra}, r{rb}"
        if xo == 32:
            return f"cmpl{'d' if w & 0x200000 else 'w'} cr{rt >> 2}, r{ra}, r{rb}"
        if xo == 444:
            return f"or r{ra}, r{rt}, r{rb}" if rt != rb else f"mr r{ra}, r{rt}"
        if xo == 339:
            return f"mfspr r{rt}, {((w >> 16) & 31) | (((w >> 11) & 31) << 5)}"
        if xo == 467:
            return f"mtspr {((w >> 16) & 31) | (((w >> 11) & 31) << 5)}, r{rt}"
        if xo == 23:
            return f"lwzx r{rt}, r{ra}, r{rb}"
        if xo == 266:
            return f"add r{rt}, r{ra}, r{rb}"
        return f"op31 xo={xo} r{rt},r{ra},r{rb}"
    return f".long {w:#010x}"


def dump(mem, start, end):
    out = []
    for a in range(start, end, 4):
        w = mem.u32(a)
        out.append(f"{a:#010x}  {w:08x}  {dis(w, a)}")
    return "\n".join(out)
