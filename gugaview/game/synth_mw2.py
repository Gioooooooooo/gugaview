"""Synthetic stand-in for MW2 1.14 MP default_mp.elf (NPUB30585), so menus run without the visitor's game file.

Contains NO bytes of the real executable. It reproduces only the *shape* the menus and GugaView rely on:
  - the same segment layout (text 0x10000-0x6EA960, data/BSS 0x6F0000-0x2496938), so hard-coded addresses map
  - e_entry (0x6FA960) at VA 0x10018 and the entry OPD's TOC (0x724C38): menus find the TOC through them
  - import stubs at the game's stub addresses (own instruction order) + our own import table (public library
    names and NIDs), so a menu that hooks an import stub (cellPadGetData) still reaches the HLE import
  - hand-written PPC for the ScrPlace block (0xDB918-0xDBA00) the profile runs natively
  - for known hook targets: a self-encoded prologue with the same stack-frame semantics (frame size, saved
    registers and their slots, mflr) -- menus copy/execute the first instructions of a function they detour and
    GugaView undoes that frame when the detour returns into the game
  - all other text: alternating no-ops (copied detour windows of any other function stay harmless)
Data/BSS is zero apart from the entry OPD and our import table. Game functions are HLE'd by the profile or are
"unknown game calls" returning 0, exactly as with the real file (GugaView never runs real game code except the
ScrPlace block and the import stubs, which are written here).
The facts in the tables at the end (addresses, sizes, NIDs, frame layouts) came from analysis of the real image
(_claude_work/synth/mw2/gen_tables.py); the instruction words are encoded here.
"""
import struct

TOC = 0x724C38
ENTRY_OPD = 0x6FA960
ENTRY_CODE = 0x10230
TEXT_VA, TEXT_MEMSZ, TEXT_FLAGS = 0x10000, 0x6DA960, 0x400005
DATA_VA, DATA_MEMSZ, DATA_FLAGS = 0x6F0000, 0x1DA6938, 0x600006
PROC_PARAM_VA = 0x6EA900                      # PT 0x60000001 (sys_process_param), 0x20 bytes
PRX_PARAM_VA = 0x6EA920                       # PT 0x60000002 (sys_process_prx_param), 0x40 bytes
TLS_VA, TLS_FILESZ, TLS_MEMSZ = 0x731B7C, 4, 0x178
SCRPLACE_BASE = 0xA16870
FILL_NOPS = True                              # text background: no-ops instead of zeros (see build())

_cache = {}


# ---------------------------------------------------------------- tiny PPC encoder (own encodings)
def _d(op, rt, ra, imm):
    return (op << 26) | ((rt & 31) << 21) | ((ra & 31) << 16) | (imm & 0xFFFF)


def lis(rt, v): return _d(15, rt, 0, v)
def li(rt, v): return _d(14, rt, 0, v)
def addi(rt, ra, v): return _d(14, rt, ra, v)
def oris(ra, rs, v): return _d(25, rs, ra, v)
def lwz(rt, d, ra): return _d(32, rt, ra, d)
def stw(rs, d, ra): return _d(36, rs, ra, d)
def std(rs, d, ra): return _d(62, rs, ra, d & 0xFFFC)
def stdu(rs, d, ra): return _d(62, rs, ra, d & 0xFFFC) | 1
def stfd(fs, d, ra): return _d(54, fs, ra, d)
def mulli(rt, ra, v): return _d(7, rt, ra, v)
def xori(ra, rs, v): return _d(26, rs, ra, v)
def cmpwi(cr, ra, v): return (11 << 26) | (cr << 23) | ((ra & 31) << 16) | (v & 0xFFFF)
def add(rt, ra, rb): return (31 << 26) | (rt << 21) | (ra << 16) | (rb << 11) | (266 << 1)
def cntlzw(ra, rs): return (31 << 26) | (rs << 21) | (ra << 16) | (26 << 1)
def srwi(ra, rs, n): return (21 << 26) | (rs << 21) | (ra << 16) | (((32 - n) & 31) << 11) | (n << 6) | (31 << 1)
def beq(cr, rel): return (16 << 26) | (12 << 21) | ((4 * cr + 2) << 16) | (rel & 0xFFFC)
def mtctr(rs): return (31 << 26) | (rs << 21) | (0x120 << 11) | (467 << 1)


MFLR_R0 = 0x7C0802A6
BLR = 0x4E800020
BCCTR_ALWAYS = 0x4E9F0420        # bcctr 20,31: branch always (BI ignored when BO=20)
NOP = 0x60000000
NOP2 = 0x7C000378                # mr r0,r0


def _prologue_word(t):
    k = t[0]
    if k == "stdu":
        return stdu(1, -t[1], 1)
    if k == "stwu":
        return _d(37, 1, 1, -t[1])
    if k == "mflr":
        return MFLR_R0
    if k == "std":
        return std(t[1], t[2], 1)
    if k == "stfd":
        return stfd(t[1], t[2], 1)
    if k == "nop2":
        return NOP2
    return NOP


class _Image:
    def __init__(self, va, size):
        self.va, self.buf = va, bytearray(size)

    def put32(self, va, *words):
        for i, w in enumerate(words):
            struct.pack_into(">I", self.buf, va - self.va + 4 * i, w & 0xFFFFFFFF)

    def put(self, va, data):
        o = va - self.va
        self.buf[o:o + len(data)] = data


def _scrplace(t):
    """Own code for the ScrPlace block (base 0xA16870: +8 mode, +0xC 0x6C-byte views, +0x1BC/+0x228/+0x294)."""
    hi, lo = SCRPLACE_BASE >> 16, SCRPLACE_BASE & 0xFFFF
    t.put32(0xDB918, lis(9, hi), li(0, 3), stw(0, lo + 8, 9), BLR)                   # mode = 3
    t.put32(0xDB928, mulli(3, 3, 0x6C), lis(9, hi), addi(9, 9, lo + 0xC), add(3, 3, 9), BLR, NOP)  # view(lc)
    t.put32(0xDB940, lis(3, hi), addi(3, 3, lo + 0x1BC), BLR, NOP)                   # full placement
    t.put32(0xDB950, lis(3, hi), addi(3, 3, lo + 0x228), BLR, NOP)                   # alt full placement
    t.put32(0xDB960, lis(9, hi), lwz(0, lo + 8, 9), xori(0, 0, 1), cntlzw(3, 0), srwi(3, 3, 5), BLR,
            NOP, NOP, NOP, NOP)                                                       # mode == 1
    t.put32(0xDB988, lis(9, hi), lwz(0, lo + 8, 9), cntlzw(3, 0), srwi(3, 3, 5), BLR,
            NOP, NOP, NOP, NOP, NOP)                                                  # mode == 0
    code = [lis(9, hi), addi(9, 9, lo), lwz(0, 8, 9), mulli(3, 3, 0x6C),              # placement for mode
            cmpwi(7, 0, 1), None, cmpwi(7, 0, 2), None,
            addi(3, 9, 0x1BC), BLR,
            add(3, 3, 9), addi(3, 3, 0xC), BLR,                                       # L1 (index 10)
            add(3, 3, 9), addi(3, 3, 0x294), BLR]                                     # L2 (index 13)
    code[5] = beq(7, (10 - 5) * 4)
    code[7] = beq(7, (13 - 7) * 4)
    code += [NOP] * ((0xDBA00 - 0xDB9B0) // 4 - len(code))
    t.put32(0xDB9B0, *code)


def _imports(t, d):
    """Import stubs (own order; first three words keep the shape GugaView detects) + our own libstub table."""
    for stub, slot in IMPORT_STUBS:
        hi = (slot + 0x8000) >> 16
        lo = slot - (hi << 16)
        t.put32(stub, li(12, 0), oris(12, 12, hi), lwz(12, lo, 12),
                lwz(0, 0, 12), std(2, 0x28, 1), mtctr(0), lwz(2, 4, 12), BCCTR_ALWAYS)
    ents = TABLE_AREA
    nid_p = ents + 0x2C * len(IMPORT_LIBS) + 0x40
    names = []
    for name, slots, nids in IMPORT_LIBS:
        names.append(name)
    name_p = nid_p + 4 * sum(len(n) for _l, _s, n in IMPORT_LIBS) + 0x40
    a = ents
    for name, slots, nids in IMPORT_LIBS:
        e = bytearray(0x2C)
        e[0] = 0x2C
        struct.pack_into(">HHH", e, 4, 0x0009, len(nids), 0)
        struct.pack_into(">III", e, 0x10, name_p, nid_p, slots)
        d.put(a, bytes(e))
        d.put(nid_p, b"".join(struct.pack(">I", n) for n in nids))
        d.put(name_p, name.encode() + b"\0")
        a += 0x2C
        nid_p += 4 * len(nids)
        name_p += (len(name) + 4) & ~3
    t.put32(PRX_PARAM_VA, 0x40, 0x1B434CEC, 4, 0, 0, 0, ents, a)
    t.put(PRX_PARAM_VA - 4, b"SYNT")              # (inside the unused sys_process_param) marks this image


def build(cfg=None):
    """-> bytes of the synthetic ELF64 (cached per process)."""
    if "elf" in _cache:
        return _cache["elf"]
    text_filesz = PRX_PARAM_VA + 0x40 - TEXT_VA
    data_end = max(ENTRY_OPD + 8, TABLE_AREA + 0x1000)
    data_filesz = (data_end - DATA_VA + 0xFFF) & ~0xFFF
    t = _Image(TEXT_VA, text_filesz)
    d = _Image(DATA_VA, data_filesz)
    if FILL_NOPS:
        # Background of harmless no-ops (alternating encodings): a menu that copies the first instructions of ANY
        # game function into its detour trampoline then executes no-ops, which is what GugaView's return-from-
        # detour logic expects for a function with no frame (the real copy would push a frame it then pops).
        t.buf[:] = struct.pack(">II", NOP, NOP2) * (text_filesz // 8)

    t.put(TEXT_VA, bytes(0x40))
    t.put(TEXT_VA + 0x18, struct.pack(">Q", ENTRY_OPD))          # where menus read e_entry from
    d.put(ENTRY_OPD, struct.pack(">II", ENTRY_CODE, TOC))         # entry OPD -> TOC
    t.put32(ENTRY_CODE, li(3, 0), BLR)
    for fn, seq in sorted(PROLOGUES.items()):
        t.put32(fn, *[_prologue_word(x) for x in seq])
    _scrplace(t)
    _imports(t, d)

    # ---- ELF64 (big endian, PPC64); program headers mirror the real layout
    phdrs = []
    text_off = 0x1000
    data_off = (text_off + text_filesz + 0xFFFF) & ~0xFFFF
    phdrs.append((1, TEXT_FLAGS, text_off, TEXT_VA, text_filesz, TEXT_MEMSZ, 0x10000))
    phdrs.append((1, DATA_FLAGS, data_off, DATA_VA, data_filesz, DATA_MEMSZ, 0x10000))
    phdrs.append((7, 4, data_off + TLS_VA - DATA_VA, TLS_VA, TLS_FILESZ, TLS_MEMSZ, 4))
    phdrs.append((0x60000001, 0, text_off + PROC_PARAM_VA - TEXT_VA, PROC_PARAM_VA, 0x20, 0x20, 4))
    phdrs.append((0x60000002, 0, text_off + PRX_PARAM_VA - TEXT_VA, PRX_PARAM_VA, 0x40, 0x40, 4))
    ident = b"\x7fELF" + bytes([2, 2, 1, 0x66]) + bytes(7) + b"S"      # last pad byte marks "synthetic"
    eh = ident + struct.pack(">HHIQQQIHHHHHH", 2, 0x15, 1, ENTRY_OPD, 0x40, 0, 0, 0x40, 0x38, len(phdrs), 0x40, 0, 0)
    ph = b"".join(struct.pack(">IIQQQQQQ", ty, fl, off, va, va, fs, ms, al) for ty, fl, off, va, fs, ms, al in phdrs)
    out = bytearray(data_off + data_filesz)
    out[:len(eh)] = eh
    out[0x40:0x40 + len(ph)] = ph
    out[text_off:text_off + text_filesz] = t.buf
    out[data_off:data_off + data_filesz] = d.buf
    _cache["elf"] = bytes(out)
    return _cache["elf"]


# ---------------------------------------------------------------- tables (facts from analysis; see docstring)
# generated by _claude_work/synth/mw2/gen_tables.py from analysis of the real image (facts only)
IMPORT_LIBS = [  # (public library name, slot table address, public function NIDs in slot order)
    ('sceNp', 0x6fa800, (0x01fbbc9b, 0x0968aa36, 0x168a3117, 0x27c69eba, 0x4026eac5, 0x45f8f3aa, 0x4885aa18, 0x52a6b523, 0x58fa4fcd, 0x5e849303, 0x64a704cc, 0x6ee62ed2, 0x7e2fef28, 0x9458f464, 0xa7bff757, 0xacb9ee8e, 0xad218faf, 0xbd28fdbf, 0xd208f91d, 0xe035f7d6, 0xe6c8f3f9, 0xe7dcd3b4, 0xeb7a3d84, 0xf0a9182b, 0xf9732ac8, 0xfe37a7f4,)),
    ('sys_net', 0x6fa900, (0x139a9e9b, 0x1f953b9f, 0x6005cde1, 0x6db6e8cd, 0x71f4c717, 0x858a930b, 0x88f03575, 0x8ccf05ed, 0x9647570b, 0x9c056962, 0xb0a59804, 0xdabbc2c0, 0xfdb8f926, 0x28e208bb, 0x3f09e20a, 0x64f66d35, 0xc94f6939, 0xdc751b40, 0xfba04f37,)),
    ('cellNetCtl', 0x6fa6f0, (0x04459230, 0x0f1f13d3, 0x1e585b5d, 0xbd5a59fc,)),
    ('sys_io', 0x6fa8ec, (0x1cf98800, 0x578e3c98, 0x8b72cda1, 0xa703a51d, 0xf65544ee,)),
    ('cellGcmSys', 0x6fa65c, (0x055bd74d, 0x0a862772, 0x15bae46b, 0x21397818, 0x21ac3697, 0x3a33c1fd, 0x4ae8d215, 0x63387071, 0x63441cb4, 0x72a577ce, 0xa53d12ae, 0xa547adde, 0xa6b180ac, 0xb2e761d4, 0xd0b1d189, 0xd34a420d, 0xd8f88e1a, 0xe315a0b2, 0xf80196c1,)),
    ('cellResc', 0x6fa700, (0x01220224, 0x0d3c22ce, 0x10db5b1a, 0x22ae06d8, 0x23134710, 0x25c107e6, 0x516ee89e, 0x5a338cdb, 0x6cd0f95f, 0x8107277c, 0xd1ca0503, 0xe0cef79e,)),
    ('cellSysutil', 0x6fa7a0, (0x0bae8772, 0x189a74da, 0x1dfbfdd6, 0x2aae9ef5, 0x3d1e1931, 0x40e895d3, 0x7603d3db, 0x7fcfc915, 0x887572d5, 0x8b7ed64b, 0x9d98afa0, 0xa322db75, 0xb53c54fa, 0xb6d84526, 0xc9645c41, 0xed5d96af, 0xedadd797, 0xf0ec3ccc, 0xfbd5c856, 0x4692ab35, 0x7663e368, 0xc01b4e7c, 0xe5e2b09d, 0xf4e3caa0,)),
    ('sys_fs', 0x6fa8b8, (0x2cb51f0d, 0x3f61245c, 0x4d5ff8e2, 0x5c74903d, 0x718bf5f8, 0x7de6dced, 0xa397d042, 0xba901fe6, 0xc1c507e7, 0xdb869f20, 0xecdcf2ab, 0xef3efa34, 0xff42dcc3,)),
    ('cellSysmodule', 0x6fa794, (0x112a5ee9, 0x32267a31, 0x63ff6ff9,)),
    ('cellMic', 0x6fa6c4, (0x05709bbf, 0x65336418, 0x6bc46aab, 0x7903400e, 0x8325e02d, 0x8d229f8e, 0xb30780eb, 0xc414faa5, 0xc6328caa, 0xdd724314, 0xfcfaf246,)),
    ('cellAudio', 0x6fa620, (0x0b168f92, 0x377e0cd9, 0x4129fe2d, 0x56dfe179, 0x5b1e2c73, 0x74a66af0, 0x89be28f2, 0xcd7bc431, 0xff3626fd,)),
    ('cellSpurs', 0x6fa730, (0x011ee38b, 0x16394a4e, 0x1656d49f, 0x1d46fedf, 0x22aab31d, 0x373523d4, 0x52cc6c82, 0x5ef96465, 0x652b70e2, 0x73e06f91, 0x87630976, 0x8a85674d, 0x95180230, 0x9f72add3, 0xa789e631, 0xa839a4d9, 0xaa6269a8, 0xb8474eff, 0xbeb600ac, 0xc10931cb, 0xf5507729, 0x4e66d483, 0xb9bc6207, 0xe0a6dbe4,)),
    ('cellSync', 0x6fa790, (0xd59aa307,)),
    ('cellHttp', 0x6fa6a8, (0x052a80d9, 0x250c386c, 0x464ff889, 0x4e4ee53a, 0x61c90691, 0xa755b005, 0xd276ff1f,)),
    ('cellGame', 0x6fa644, (0x3a5d726a, 0x70acec67, 0xb0a1f8c6, 0xb7a45caf, 0xce4374f6, 0xf52639ea,)),
    ('sysPrxForUser', 0x6fa868, (0x1573dc3f, 0x1bc200f4, 0x24a1ea07, 0x2c847572, 0x2f85c0ef, 0x350d454e, 0x409ad939, 0x42b23552, 0x4643ba6e, 0x67f9fedb, 0x744680a2, 0x8461e528, 0x96328741, 0xa2c7ba64, 0xaff080a4, 0xb257540b, 0xc3476d0c, 0xdc578057, 0xe0da8efd, 0xe6f2c1e7,)),
]
IMPORT_STUBS = (  # stub address, slot address
    (0x50f224, 0x6fa800), (0x50f244, 0x6fa804), (0x50f264, 0x6fa808), (0x50f284, 0x6fa80c),
    (0x50f2a4, 0x6fa810), (0x50f2c4, 0x6fa814), (0x50f2e4, 0x6fa818), (0x50f304, 0x6fa81c),
    (0x50f324, 0x6fa820), (0x50f344, 0x6fa824), (0x50f364, 0x6fa828), (0x50f384, 0x6fa82c),
    (0x50f3a4, 0x6fa830), (0x50f3c4, 0x6fa834), (0x50f3e4, 0x6fa838), (0x50f404, 0x6fa83c),
    (0x50f424, 0x6fa840), (0x50f444, 0x6fa844), (0x50f464, 0x6fa848), (0x50f484, 0x6fa84c),
    (0x50f4a4, 0x6fa850), (0x50f4c4, 0x6fa854), (0x50f4e4, 0x6fa858), (0x50f504, 0x6fa85c),
    (0x50f524, 0x6fa860), (0x50f544, 0x6fa864), (0x50f564, 0x6fa900), (0x50f584, 0x6fa904),
    (0x50f5a4, 0x6fa908), (0x50f5c4, 0x6fa90c), (0x50f5e4, 0x6fa910), (0x50f604, 0x6fa914),
    (0x50f624, 0x6fa918), (0x50f644, 0x6fa91c), (0x50f664, 0x6fa920), (0x50f684, 0x6fa924),
    (0x50f6a4, 0x6fa928), (0x50f6c4, 0x6fa92c), (0x50f6e4, 0x6fa930), (0x50f704, 0x6fa6f0),
    (0x50f724, 0x6fa6f4), (0x50f744, 0x6fa6f8), (0x50f764, 0x6fa6fc), (0x50f784, 0x6fa8ec),
    (0x50f7a4, 0x6fa8f0), (0x50f7c4, 0x6fa8f4), (0x50f7e4, 0x6fa8f8), (0x50f804, 0x6fa8fc),
    (0x50f824, 0x6fa65c), (0x50f844, 0x6fa660), (0x50f864, 0x6fa664), (0x50f884, 0x6fa668),
    (0x50f8a4, 0x6fa66c), (0x50f8c4, 0x6fa670), (0x50f8e4, 0x6fa674), (0x50f904, 0x6fa678),
    (0x50f924, 0x6fa67c), (0x50f944, 0x6fa680), (0x50f964, 0x6fa684), (0x50f984, 0x6fa688),
    (0x50f9a4, 0x6fa68c), (0x50f9c4, 0x6fa690), (0x50f9e4, 0x6fa694), (0x50fa04, 0x6fa698),
    (0x50fa24, 0x6fa69c), (0x50fa44, 0x6fa6a0), (0x50fa64, 0x6fa6a4), (0x50fa84, 0x6fa700),
    (0x50faa4, 0x6fa704), (0x50fac4, 0x6fa708), (0x50fae4, 0x6fa70c), (0x50fb04, 0x6fa710),
    (0x50fb24, 0x6fa714), (0x50fb44, 0x6fa718), (0x50fb64, 0x6fa71c), (0x50fb84, 0x6fa720),
    (0x50fba4, 0x6fa724), (0x50fbc4, 0x6fa728), (0x50fbe4, 0x6fa72c), (0x50fc04, 0x6fa7a0),
    (0x50fc24, 0x6fa7a4), (0x50fc44, 0x6fa7a8), (0x50fc64, 0x6fa7ac), (0x50fc84, 0x6fa7b0),
    (0x50fca4, 0x6fa7b4), (0x50fcc4, 0x6fa7b8), (0x50fce4, 0x6fa7bc), (0x50fd04, 0x6fa7c0),
    (0x50fd24, 0x6fa7c4), (0x50fd44, 0x6fa7c8), (0x50fd64, 0x6fa7cc), (0x50fd84, 0x6fa7d0),
    (0x50fda4, 0x6fa7d4), (0x50fdc4, 0x6fa7d8), (0x50fde4, 0x6fa7dc), (0x50fe04, 0x6fa7e0),
    (0x50fe24, 0x6fa7e4), (0x50fe44, 0x6fa7e8), (0x50fe64, 0x6fa8b8), (0x50fe84, 0x6fa8bc),
    (0x50fea4, 0x6fa8c0), (0x50fec4, 0x6fa8c4), (0x50fee4, 0x6fa8c8), (0x50ff04, 0x6fa8cc),
    (0x50ff24, 0x6fa8d0), (0x50ff44, 0x6fa8d4), (0x50ff64, 0x6fa8d8), (0x50ff84, 0x6fa8dc),
    (0x50ffa4, 0x6fa8e0), (0x50ffc4, 0x6fa8e4), (0x50ffe4, 0x6fa8e8), (0x510004, 0x6fa794),
    (0x510024, 0x6fa798), (0x510044, 0x6fa79c), (0x510064, 0x6fa6c4), (0x510084, 0x6fa6c8),
    (0x5100a4, 0x6fa6cc), (0x5100c4, 0x6fa6d0), (0x5100e4, 0x6fa6d4), (0x510104, 0x6fa6d8),
    (0x510124, 0x6fa6dc), (0x510144, 0x6fa6e0), (0x510164, 0x6fa6e4), (0x510184, 0x6fa6e8),
    (0x5101a4, 0x6fa6ec), (0x5101c4, 0x6fa620), (0x5101e4, 0x6fa624), (0x510204, 0x6fa628),
    (0x510224, 0x6fa62c), (0x510244, 0x6fa630), (0x510264, 0x6fa634), (0x510284, 0x6fa638),
    (0x5102a4, 0x6fa63c), (0x5102c4, 0x6fa640), (0x5102e4, 0x6fa730), (0x510304, 0x6fa734),
    (0x510324, 0x6fa738), (0x510344, 0x6fa73c), (0x510364, 0x6fa740), (0x510384, 0x6fa744),
    (0x5103a4, 0x6fa748), (0x5103c4, 0x6fa74c), (0x5103e4, 0x6fa750), (0x510404, 0x6fa754),
    (0x510424, 0x6fa758), (0x510444, 0x6fa75c), (0x510464, 0x6fa760), (0x510484, 0x6fa764),
    (0x5104a4, 0x6fa768), (0x5104c4, 0x6fa76c), (0x5104e4, 0x6fa770), (0x510504, 0x6fa774),
    (0x510524, 0x6fa778), (0x510544, 0x6fa77c), (0x510564, 0x6fa780), (0x510584, 0x6fa790),
    (0x5105a4, 0x6fa6a8), (0x5105c4, 0x6fa6ac), (0x5105e4, 0x6fa6b0), (0x510604, 0x6fa6b4),
    (0x510624, 0x6fa6b8), (0x510644, 0x6fa6bc), (0x510664, 0x6fa6c0), (0x510684, 0x6fa644),
    (0x5106a4, 0x6fa648), (0x5106c4, 0x6fa64c), (0x5106e4, 0x6fa650), (0x510704, 0x6fa654),
    (0x510724, 0x6fa658), (0x510744, 0x6fa934), (0x510764, 0x6fa938), (0x510784, 0x6fa93c),
    (0x5107a4, 0x6fa940), (0x5107c4, 0x6fa944), (0x5107e4, 0x6fa948), (0x510804, 0x6fa7ec),
    (0x510824, 0x6fa7f0), (0x510844, 0x6fa7f4), (0x510864, 0x6fa7f8), (0x510884, 0x6fa7fc),
    (0x5108a4, 0x6fa784), (0x5108c4, 0x6fa788), (0x5108e4, 0x6fa78c), (0x510904, 0x6fa868),
    (0x510924, 0x6fa86c), (0x510944, 0x6fa870), (0x510964, 0x6fa874), (0x510984, 0x6fa878),
    (0x5109a4, 0x6fa87c), (0x5109c4, 0x6fa880), (0x5109e4, 0x6fa884), (0x510a04, 0x6fa888),
    (0x510a24, 0x6fa88c), (0x510a44, 0x6fa890), (0x510a64, 0x6fa894), (0x510a84, 0x6fa898),
    (0x510aa4, 0x6fa89c), (0x510ac4, 0x6fa8a0), (0x510ae4, 0x6fa8a4), (0x510b04, 0x6fa8a8),
    (0x510b24, 0x6fa8ac), (0x510b44, 0x6fa8b0), (0x510b64, 0x6fa8b4),
)
TABLE_AREA = 0x7ab600   # zero in the real image: holds our own libstub table
PROLOGUES = {  # hook target -> per-word prologue semantics (frame, saves); encoded by synth_mw2
    0x4c2a0: (('nop',), ('stdu', 352), ('std', 31, 288), ('std', 27, 256), ('nop',), ('std', 25, 240), ('std', 28, 264), ('std', 26, 248)),
    0x51128: (('stdu', 288), ('std', 20, 192), ('mflr',), ('std', 21, 200), ('std', 22, 208), ('std', 30, 272), ('std', 25, 232), ('std', 31, 280)),
    0x6bf08: (('stdu', 896), ('std', 31, 832), ('mflr',), ('nop',), ('stfd', 25, 840), ('std', 20, 744), ('std', 30, 824), ('std', 26, 792)),
    0x6ce98: (('stdu', 288), ('std', 20, 176), ('mflr',), ('std', 22, 192), ('std', 23, 200), ('std', 26, 224), ('std', 24, 208), ('stfd', 30, 272)),
    0x6d688: (('nop',), ('nop',), ('stdu', 192), ('mflr',), ('nop',), ('std', 23, 120), ('std', 25, 136), ('std', 24, 128)),
    0x97d60: (('stdu', 192), ('stfd', 28, 160), ('mflr',), ('nop',), ('stfd', 29, 168), ('nop',), ('stfd', 30, 176), ('nop',)),
    0xa1a88: (('nop',), ('nop',), ('nop',), ('nop',), ('stdu', 4384), ('nop',), ('std', 23, 4312), ('std', 22, 4304)),
    0xa3bb0: (('stdu', 464), ('std', 30, 376), ('mflr',), ('std', 25, 336), ('nop',), ('std', 26, 344), ('stfd', 23, 392), ('nop',)),
    0xae678: (('stdu', 4768), ('std', 28, 4736), ('mflr',), ('nop',), ('std', 27, 4728), ('std', 30, 4752), ('std', 21, 4680), ('std', 31, 4760)),
    0x17b830: (('stdu', 2256), ('nop',), ('mflr',), ('nop',), ('std', 0, 2272), ('nop',), ('std', 28, 2224), ('nop',)),
    0x23e58: (('stdu', 192), ('std', 22, 112), ('mflr',), ('std', 23, 120), ('std', 24, 128), ('std', 26, 144), ('std', 25, 136), ('std', 27, 152)),
    0x32898: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x328b0: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('mflr',), ('stdu', 112)),
    0x89278: (('stdu', 192), ('nop',), ('mflr',), ('std', 0, 208), ('nop',), ('std', 24, 128), ('nop',), ('std', 25, 136)),
    0x92a00: (('stdu', 304), ('std', 21, 216), ('mflr',), ('std', 0, 320), ('nop',), ('std', 22, 224), ('nop',), ('nop',)),
    0x1c0d10: (('nop',), ('mflr',), ('nop',), ('stdu', 464), ('std', 0, 480), ('stfd', 29, 440), ('stfd', 28, 432), ('stfd', 30, 448)),
    0x49794: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x9ff90: (('nop',), ('stdu', 176), ('mflr',), ('std', 24, 112), ('std', 25, 120), ('std', 27, 136), ('std', 26, 128), ('std', 28, 144)),
    0xb5554: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0xa8510: (('stdu', 112), ('nop',), ('mflr',), ('std', 0, 128), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x4fe80: (('stdu', 240), ('nop',), ('mflr',), ('nop',), ('stfd', 28, 208), ('nop',), ('stfd', 27, 200), ('nop',)),
    0x2762c8: (('nop',), ('nop',), ('nop',), ('stdu', 16576), ('std', 22, 16496), ('nop',), ('std', 27, 16536), ('nop',)),
    0x2f3fb8: (('stdu', 128), ('std', 31, 120), ('mflr',), ('nop',), ('std', 0, 144), ('nop',), ('nop',), ('nop',)),
    0x1d9ec0: (('stdu', 128), ('std', 31, 120), ('mflr',), ('nop',), ('std', 30, 112), ('nop',), ('nop',), ('std', 0, 144)),
    0x21a0a0: (('nop',), ('mflr',), ('nop',), ('nop',), ('stdu', 112), ('std', 0, 128), ('nop',), ('nop',)),
    0x2013a8: (('stdu', 160), ('std', 27, 120), ('mflr',), ('std', 28, 128), ('std', 29, 136), ('nop',), ('std', 0, 176), ('nop',)),
    0x27e0d0: (('stdu', 160), ('std', 29, 136), ('mflr',), ('nop',), ('std', 0, 176), ('nop',), ('nop',), ('std', 7, 240)),
    0xac408: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0xb6cd0: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x2e3d00: (('stdu', 112), ('nop',), ('mflr',), ('std', 0, 128), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x36ab58: (('stdu', 144), ('nop',), ('mflr',), ('std', 0, 160), ('nop',), ('std', 9, 112), ('nop',), ('nop',)),
    0x36bb98: (('stdu', 208), ('std', 29, 120), ('mflr',), ('nop',), ('stfd', 24, 144), ('nop',), ('nop',), ('stfd', 25, 152)),
    0x361bb8: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x354980: (('nop',), ('stdu', 160), ('mflr',), ('std', 26, 112), ('std', 31, 152), ('std', 28, 128), ('std', 27, 120), ('std', 29, 136)),
    0x4c6cc8: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x45b118: (('stdu', 160), ('nop',), ('mflr',), ('nop',), ('std', 29, 136), ('std', 0, 176), ('nop',), ('nop',)),
    0x4c7228: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x3547c0: (('stdu', 128), ('nop',), ('mflr',), ('nop',), ('nop',), ('std', 0, 144), ('nop',), ('nop',)),
    0x4c7168: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x4c7248: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x37fb48: (('nop',), ('stdu', 160), ('mflr',), ('std', 30, 128), ('std', 31, 136), ('nop',), ('stfd', 30, 144), ('stfd', 31, 152)),
    0x4c6d28: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x4c6d48: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0xdba00: (('stdu', 160), ('stfd', 29, 136), ('mflr',), ('nop',), ('nop',), ('stfd', 30, 144), ('nop',), ('nop',)),
    0xb565c: (('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',), ('nop',)),
    0x4c73b8: (('std', 2, 40), ('nop',), ('nop',), ('nop',), ('std', 2, 40), ('nop',), ('nop',), ('nop',)),
    0x4aee00: (('stdu', 128), ('nop',), ('mflr',), ('std', 0, 144), ('nop',), ('std', 6, 200), ('nop',), ('nop',)),
}
