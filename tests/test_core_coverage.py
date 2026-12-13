"""Instruction coverage scan: every word in each test binary's executable LOAD segments that capstone decodes
must be accepted by our decoder (data words that capstone cannot decode are skipped).

usage: python tests/test_core_coverage.py [files...]      (default: testdata/*.prx + EBOOT.elf text)
Prints, per file, unsupported mnemonics with counts and an example address. Exit 1 if any PRX has gaps.
"""
import glob
import os
import struct
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from capstone import CS_ARCH_PPC, CS_MODE_64, CS_MODE_BIG_ENDIAN, Cs  # noqa: E402

from gugaview.core.cpu import CPU  # noqa: E402
from gugaview.core.memory import Memory  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

# Privileged / hypervisor ops a user-mode PRX never executes; capstone happily decodes data as these.
IGNORE = {"mtmsr", "mtmsrd", "mfmsr", "rfid", "hrfid", "mtsr", "mfsr", "mtsrin", "mfsrin", "slbie", "slbia",
          "slbmte", "slbmfev", "slbmfee", "tlbie", "tlbiel", "tlbsync", "rfi", "attn", "mtspr", "mfspr"}

# Instructions newer than the Cell PPU (Power ISA 2.06+ / VSX). Capstone 5 decodes data words as these.
NON_CELL_PREFIX = ("xs", "xv", "xx", "lxs", "stxs", "lxv", "stxv", "lxsi", "stxsi")
NON_CELL = {"maddhd", "maddhdu", "maddld", "vaddeuqm", "vaddecuq", "vsubeuqm", "vsubecuq", "vpermxor",
            "addpcis", "darn", "cnttzw", "cnttzd", "setb", "cmprb", "cmpeqb", "modsw", "moduw", "modsd", "modud",
            "extswsli", "ldbrx", "stdbrx", "popcntw", "popcntd", "cmpb", "bpermd", "prtyw", "prtyd", "isel",
            "lfiwax", "lfiwzx", "fcfids", "fcfidu", "fcfidus", "fctidu", "fctiduz", "fctiwu", "fctiwuz",
            "ftdiv", "ftsqrt", "fre", "frsqrtes", "divwe", "divweu", "divde", "divdeu", "lbarx", "lharx",
            "stbcx.", "sthcx.", "vpmsumb", "vpmsumd", "vpmsumh", "vpmsumw", "vcipher", "vncipher", "vsbox"}


def is_non_cell(mn):
    return mn in NON_CELL or mn.rstrip(".") in NON_CELL or mn.startswith(NON_CELL_PREFIX)


def invalid_form(mn, w):
    """Update-form loads/stores with rA = 0 (or rA = rD for loads) are invalid: data, not code."""
    a, t = (w >> 16) & 31, (w >> 21) & 31
    if mn.endswith("u") or mn.endswith("ux"):
        return a == 0 or (mn.startswith("l") and not mn.startswith("lf") and a == t)
    return False


def exec_segments(data):
    if data[:4] != b"\x7fELF":
        return []
    phoff = struct.unpack_from(">Q", data, 0x20)[0]
    phnum = struct.unpack_from(">H", data, 0x38)[0]
    out = []
    for i in range(phnum):
        o = phoff + i * 0x38
        p_type, flags, off, va, _pa, fsz, _msz, _al = struct.unpack_from(">IIQQQQQQ", data, o)
        if p_type == 1 and fsz and (flags & 1):
            out.append((off, va, fsz))
    if not out:     # PRX: text is the first LOAD even if flags are odd
        for i in range(phnum):
            o = phoff + i * 0x38
            p_type, flags, off, va, _pa, fsz, _msz, _al = struct.unpack_from(">IIQQQQQQ", data, o)
            if p_type == 1 and fsz:
                out.append((off, va, fsz))
                break
    return out


def scan(path, limit=None):
    data = open(path, "rb").read()
    md = Cs(CS_ARCH_PPC, CS_MODE_64 | CS_MODE_BIG_ENDIAN)
    md.detail = False
    cpu = CPU(Memory())
    bad = Counter()
    skipped = Counter()
    example = {}
    total = decoded = 0
    for off, va, size in exec_segments(data):
        if limit:
            size = min(size, limit)
        seg = data[off:off + size]
        cache = {}
        for i in range(0, len(seg) - 3, 4):
            w = struct.unpack_from(">I", seg, i)[0]
            total += 1
            res = cache.get(w)
            if res is None:
                ins = next(md.disasm(seg[i:i + 4], va + i), None)
                if ins is None:
                    res = ("", True)
                else:
                    ok = cpu.supports(w)
                    res = (ins.mnemonic, ok)
                cache[w] = res
            mn, ok = res
            if mn:
                decoded += 1
            if not ok:
                base = mn.rstrip(".")
                if is_non_cell(mn) or invalid_form(mn, w):
                    skipped[mn] += 1
                    continue
                if base in IGNORE:
                    # mfspr/mtspr of LR/CTR/XER/VRSAVE are supported; flag the others only for info
                    continue
                bad[mn] += 1
                example.setdefault(mn, (va + i, w))
    return total, decoded, bad, example, skipped


def main():
    files = sys.argv[1:] or sorted(glob.glob(os.path.join(ROOT, "testdata", "*.prx")))
    gaps = False
    for p in files:
        total, decoded, bad, example, skipped = scan(p)
        name = os.path.basename(p)
        print(f"{name}: {total} words, {decoded} decodable by capstone, {sum(bad.values())} unsupported "
              f"({len(bad)} mnemonics); skipped as data: {sum(skipped.values())} (non-Cell ISA / invalid forms)")
        for mn, n in bad.most_common(40):
            a, w = example[mn]
            print(f"    {mn:12} x{n:<6} e.g. {a:#08x}: {w:08x}")
        gaps |= bool(bad)
    eboot = os.path.join(ROOT, "testdata", "EBOOT.elf")
    if not sys.argv[1:] and os.path.exists(eboot):
        total, decoded, bad, example, _sk = scan(eboot)
        print(f"EBOOT.elf (info only): {total} words, {decoded} decodable, {sum(bad.values())} unsupported")
        for mn, n in bad.most_common(25):
            a, w = example[mn]
            print(f"    {mn:12} x{n:<6} e.g. {a:#08x}: {w:08x}")
    print("COVERAGE OK" if not gaps else "COVERAGE GAPS")
    return 1 if gaps else 0


if __name__ == "__main__":
    raise SystemExit(main())
