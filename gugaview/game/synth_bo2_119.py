"""Synthetic stand-in EBOOT for Black Ops II TU 1.19 (NPUB31055).

GugaView runs menu code for real but fakes the game: every EBOOT text address that is not an HLE'd engine function,
a profile `native` range, an import stub or a menu patch is an "unknown game call" that returns 0, so a menu only
ever sees four things of the real executable:
  1. a few file-backed words it reads directly (BO2 menus: *(0x1001C) = entry OPD, *(entry OPD + 4) = game TOC);
  2. the import stubs (0x8DAEB4..0x8DF5CC): the pad frame call goes through cellPadGetData's stub and menus detour
     stubs (Kebab/Guga 0x8DDD84, Genisys four more);
  3. the first instructions of every function a menu detours: they are copied into the menu's cave and executed;
  4. the profile's native leaf functions (Dvar_GetString, CL_IsHostMigrating, an empty function, ...).
This module builds an ELF64 that provides exactly that, written from scratch:
  - same LOAD layout/addresses as the real EBOOT (text 0x10000+0xD394B8 RX, data 0xD50000+0x2254DF8 RW), so every
    address a menu hardcodes is mapped and the PRX still loads at 0x03000000;
  - code area (.init/.text/.fini, 0x10200..0x8DAEB4) filled with `ori r2,r2,0` (a no-op that never occurs in the real
    executable), so prologues menus copy into caves are harmless no-ops (session's continuation then returns to LR);
  - 325 import stubs at the real stub addresses, loading the real slot addresses, in self-written instruction order;
    a proc-PRX-param segment with our own library table (public library names + NIDs) so Session resolves every
    slot to its HLE like with the real file;
  - self-written equivalents of the native leaf functions at their addresses;
  - data: only the entry OPD {entry, TOC} at 0xD5DDC8; everything else zero (the session index at 0xD6EF78 is -1 in
    the real file; our getter maps -1 and 0 to the same result, so zero is equivalent).
No code, data blob or string table of the real executable is copied (checked by _claude_work/synth/check_no_copy.py).
Limits: menus that signature-scan game code, read game rodata/OPD tables/initialised data, or call game code the
profile does not emulate get zeros / 0 (same as with the real EBOOT for the last case).
"""
import struct

TEXT_VA, TEXT_MEMSZ = 0x10000, 0xD394B8
CODE_LO, CODE_HI = 0x10200, 0x8DAEB4          # .init + .text + .fini
STUB_LO, STUB_HI = 0x8DAEB4, 0x8DF5CC          # .sceStub.text
DATA_VA, DATA_FILESZ, DATA_MEMSZ = 0xD50000, 0x4B4C4, 0x2254DF8
META_VA = 0x02FC0000                           # our import metadata (past BSS end 0x02FA4DF8, below the PRX 0x03000000)
ENTRY_OPD, ENTRY_CODE, TOC = 0xD5DDC8, 0x10230, 0x00D67E98
TOC_CHAIN = 0x1001C                            # GetGameTOC() = *(*(0x1001C) + 4)
FILLER = 0x60420000                            # ori r2,r2,0

# ------------------------------------------------------------------ a tiny PPC encoder (our own instructions)


def _d(op, rt, ra, imm):
    return (op << 26) | (rt << 21) | (ra << 16) | (imm & 0xFFFF)


def li(rt, v): return _d(14, rt, 0, v)
def lis(rt, v): return _d(15, rt, 0, v)
def addi(rt, ra, v): return _d(14, rt, ra, v)
def oris(ra, rs, v): return _d(25, rs, ra, v)
def lwz(rt, d, ra): return _d(32, rt, ra, d)
def lbz(rt, d, ra): return _d(34, rt, ra, d)
def ld(rt, d, ra): return _d(58, rt, ra, d & 0xFFFC)
def std(rs, d, ra): return _d(62, rs, ra, d & 0xFFFC)
def stdu(rs, d, ra): return _d(62, rs, ra, (d & 0xFFFC) | 1)
def cmpwi(ra, v): return _d(11, 0, ra, v)
def andi_(ra, rs, v): return _d(28, rs, ra, v)
def mfspr(rt, spr): return (31 << 26) | (rt << 21) | (((spr & 31) << 5 | spr >> 5) << 11) | (339 << 1)
def mtspr(spr, rs): return (31 << 26) | (rs << 21) | (((spr & 31) << 5 | spr >> 5) << 11) | (467 << 1)
def lwzx(rt, ra, rb): return (31 << 26) | (rt << 21) | (ra << 16) | (rb << 11) | (23 << 1)
def extsw(ra, rs): return (31 << 26) | (rs << 21) | (ra << 16) | (986 << 1)
def slwi(ra, rs, n): return (21 << 26) | (rs << 21) | (ra << 16) | (n << 11) | ((31 - n) << 1)
def bc(bo, bi, rel): return (16 << 26) | (bo << 21) | (bi << 16) | (rel & 0xFFFC)
def b(rel, lk=0): return (18 << 26) | (rel & 0x03FFFFFC) | lk
def bclr(bo, bi, lk=0): return (19 << 26) | (bo << 21) | (bi << 16) | (16 << 1) | lk
def bcctr(bo, bi, lk=0): return (19 << 26) | (bo << 21) | (bi << 16) | (528 << 1) | lk


MFLR0, MTLR0, MTCTR0 = mfspr(0, 8), mtspr(8, 0), mtspr(9, 0)
BLR = bclr(20, 0)
BLR_ALT = bclr(20, 1)          # "branch always" ignores BI: same as blr, different bytes
BEQ, BNE, BGE, BDNZ = (12, 2), (4, 2), (4, 0), (16, 0)


def _asm(base, prog):
    """prog: list of words or ('bc', (bo, bi), label) / ('bl', addr) / ('label', name). Returns bytes."""
    labels, pc = {}, base
    for it in prog:
        if isinstance(it, tuple) and it[0] == "label":
            labels[it[1]] = pc
        else:
            pc += 4
    out, pc = [], base
    for it in prog:
        if isinstance(it, tuple):
            if it[0] == "label":
                continue
            if it[0] == "bc":
                out.append(bc(*it[1], labels[it[2]] - pc))
            elif it[0] == "bl":
                out.append(b(it[1] - pc, 1))
            else:
                raise ValueError(it)
        else:
            out.append(it)
        pc += 4
    return struct.pack(">%dI" % len(out), *out)


def _stub(slot):
    """Import stub: same contract as the SDK's (save TOC/LR, call the OPD in `slot`), our own instruction order.
    The first three words keep the li/oris/lwz form Session uses to find the stub range."""
    hi = ((slot + 0x8000) >> 16) & 0xFFFF
    lo = (slot - (hi << 16)) & 0xFFFF
    return struct.pack(">14I", li(12, 0), oris(12, 12, hi), lwz(12, lo, 12), MFLR0, std(2, 0x28, 1), std(0, 0x20, 1),
                       lwz(0, 0, 12), MTCTR0, lwz(2, 4, 12), bcctr(20, 0, 1), ld(0, 0x20, 1), ld(2, 0x28, 1), MTLR0,
                       BLR_ALT)


def _natives():
    """Self-written equivalents of the profile's native leaf functions (addresses from the BO2 profile)."""
    return {
        0x2F4B8: _asm(0x2F4B8, [li(3, 0), BLR]),                     # returns 0
        0xA4CF0: _asm(0xA4CF0, [BLR, BLR]),                          # empty engine function
        0x317188: _asm(0x317188, [                                   # session index: s32 at 0xD6EF78, -1 -> 0
            lis(11, 0xD7), lwz(3, -0x1088, 11), extsw(3, 3), cmpwi(3, -1), bclr(*BNE), li(3, 0), BLR]),
        0x3514F8: _asm(0x3514F8, [                                   # CL_IsHostMigrating: byte flag in BSS
            lis(11, 0x1C0), addi(11, 11, -0x5460), lbz(3, 0x2FC, 11), BLR]),
        0x3DAE50: _asm(0x3DAE50, [                                   # Dvar_GetString(dvar_t *)
            cmpwi(3, 0), ("bc", BEQ, "empty"),
            lwz(4, 0x10, 3), cmpwi(4, 7), ("bc", BNE, "plain"),      # type 7 = enum: domain strings[current]
            lwz(5, 0x48, 3), cmpwi(5, 0), ("bc", BEQ, "empty"),
            lwz(4, 0x18, 3), lwz(5, 0x4C, 3), slwi(4, 4, 2), lwzx(3, 5, 4), BLR,
            ("label", "plain"), lwz(3, 0x18, 3), BLR,
            ("label", "empty"), lis(3, 0x94), addi(3, 3, 0x72B0), BLR]),    # "" (zero rodata)
        0x6C2488: _asm(0x6C2488, [                                   # 1 when no local client is connected/active
            MFLR0, std(0, 0x10, 1), stdu(1, -0x70, 1),
            ("bl", 0x317188), ("bl", 0x2F4B8), cmpwi(3, 0), li(3, 1), ("bc", BNE, "done"),
            lis(9, 0xF1), addi(9, 9, -0x784), li(10, 4), mtspr(9, 10),     # 4 clients, stride 0x458: flags +0, state +8
            ("label", "loop"), lwz(11, 0, 9), andi_(11, 11, 1), ("bc", BEQ, "next"),
            lwz(11, 8, 9), cmpwi(11, 4), li(3, 0), ("bc", BGE, "done"),
            ("label", "next"), addi(9, 9, 0x458), ("bc", BDNZ, "loop"), li(3, 1),
            ("label", "done"), addi(1, 1, 0x70), ld(0, 0x10, 1), MTLR0, BLR]),
    }


IMPORTS = (   # (library, first import slot, ((NID, stub code address), ...)): addresses and public NIDs
    ('cellCamera', 0xd508d8, (
        (0x02f5ced0, 0x8daeb4), (0x379c5dd6, 0x8daeec), (0x3845d39b, 0x8daf24), (0x456dc4aa, 0x8daf5c),
        (0x58bc5870, 0x8daf94), (0x5d25f866, 0x8dafcc), (0x7e063bbc, 0x8db004), (0x81f83db9, 0x8db03c),
        (0xbf47c5dd, 0x8db074),
    )),
    ('cellResc', 0xd50a28, (
        (0x25c107e6, 0x8db0ac), (0xd3758645, 0x8db0e4),
    )),
    ('sceNpTrophy', 0xd50c88, (
        (0x1197b52c, 0x8db11c), (0x1c25470d, 0x8db154), (0x370136fe, 0x8db18c), (0x3741ecc7, 0x8db1c4),
        (0x39567781, 0x8db1fc), (0x623cd2dc, 0x8db234), (0x8ceedd21, 0x8db26c), (0xa7fabf4d, 0x8db2a4),
        (0xb3ac3478, 0x8db2dc), (0xe3bf9a28, 0x8db314),
    )),
    ('cellGame', 0xd508fc, (
        (0x3a5d726a, 0x8db34c), (0x42a2e133, 0x8db384), (0x70acec67, 0x8db3bc), (0xb0a1f8c6, 0x8db3f4),
        (0xce4374f6, 0x8db42c), (0xdb9819f3, 0x8db464), (0xf52639ea, 0x8db49c),
    )),
    ('cellHttp', 0xd50984, (
        (0x052a80d9, 0x8db4d4), (0x10d0d7fc, 0x8db50c), (0x1395d8d1, 0x8db544), (0x2033b878, 0x8db57c),
        (0x224e1610, 0x8db5b4), (0x250c386c, 0x8db5ec), (0x32f5cae2, 0x8db624), (0x464ff889, 0x8db65c),
        (0x4e4ee53a, 0x8db694), (0x4f5d8d20, 0x8db6cc), (0x522180bc, 0x8db704), (0x54f2a4de, 0x8db73c),
        (0x61c90691, 0x8db774), (0x71714cdc, 0x8db7ac), (0x9638f766, 0x8db7e4), (0x980855ac, 0x8db81c),
        (0xa755b005, 0x8db854), (0xadc0a4b2, 0x8db88c), (0xaf73a64e, 0x8db8c4), (0xba78e51f, 0x8db8fc),
        (0xd276ff1f, 0x8db934), (0x2a78ff04, 0x8df40c), (0x2d52848b, 0x8df444), (0x4137a1f6, 0x8df47c),
        (0x5d473170, 0x8df4b4), (0x617eec02, 0x8df4ec), (0x8e3f7ee1, 0x8df524), (0xa34c4b6f, 0x8df55c),
    )),
    ('cellHttpUtil', 0xd509f4, (
        (0x32faaf58, 0x8db96c),
    )),
    ('cellVoice', 0xd50b34, (
        (0x0a563878, 0x8db9a4), (0x2a01013e, 0x8db9dc), (0x2de54871, 0x8dba14), (0x35d84910, 0x8dba4c),
        (0x36472c57, 0x8dba84), (0x3dad26e7, 0x8dbabc), (0x9f70c475, 0x8dbaf4), (0xae6a21d5, 0x8dbb2c),
        (0xc7cf1182, 0x8dbb64), (0xd3a84be1, 0x8dbb9c), (0xdd000886, 0x8dbbd4), (0xe0e1ae12, 0x8dbc0c),
    )),
    ('cellRec', 0xd50a14, (
        (0x39651e01, 0x8dbc44), (0x4ac76585, 0x8dbc7c), (0x5b45439d, 0x8dbcb4), (0x964cd1b8, 0x8dbcec),
        (0xdbf22bd1, 0x8dbd24),
    )),
    ('sceNpCommerce2', 0xd50c04, (
        (0x104551a6, 0x8dbd5c), (0x2a910f05, 0x8dbd94), (0x3539d233, 0x8dbdcc), (0x371a2edd, 0x8dbe04),
        (0x410d42be, 0x8dbe3c), (0x4d4a094c, 0x8dbe74), (0x6ca9efd4, 0x8dbeac), (0x6f67ea80, 0x8dbee4),
        (0x7370d8d0, 0x8dbf1c), (0x8f46325b, 0x8dbf54), (0x91f8843d, 0x8dbf8c), (0x972ab46c, 0x8dbfc4),
        (0xa975ebb4, 0x8dbffc), (0xbd49eab2, 0x8dc034), (0xbf5f58ea, 0x8dc06c), (0xca0ea996, 0x8dc0a4),
        (0xcc18cd2c, 0x8dc0dc), (0xd43a130e, 0x8dc114), (0xd8a473a3, 0x8dc14c), (0xd9fdcec2, 0x8dc184),
        (0xda8e322d, 0x8dc1bc), (0xdb19194c, 0x8dc1f4), (0xe51a4944, 0x8dc22c), (0xeef51be0, 0x8dc264),
        (0xef645654, 0x8dc29c), (0xef8eafcd, 0x8dc2d4), (0xf798f5e3, 0x8dc30c),
    )),
    ('cellSsl', 0xd50aac, (
        (0x571afaca, 0x8dc344), (0xfb02c9d2, 0x8dc37c),
    )),
    ('sceNpSns', 0xd50c70, (
        (0x2c0f3548, 0x8dc3b4), (0x3711833f, 0x8dc3ec), (0x6e42c0dd, 0x8dc424), (0x702dc876, 0x8dc45c),
        (0x8fd1d549, 0x8dc494), (0xc05545fd, 0x8dc4cc),
    )),
    ('cellUserInfo', 0xd50b28, (
        (0x2b761140, 0x8dc504), (0x3097cc1c, 0x8dc53c), (0xb3516536, 0x8dc574),
    )),
    ('cellGcmSys', 0xd50918, (
        (0x055bd74d, 0x8dc5ac), (0x06edea9e, 0x8dc5e4), (0x0b4b62d5, 0x8dc61c), (0x15bae46b, 0x8dc654),
        (0x21ac3697, 0x8dc68c), (0x2ad4951b, 0x8dc6c4), (0x3a33c1fd, 0x8dc6fc), (0x4524cccd, 0x8dc734),
        (0x4ae8d215, 0x8dc76c), (0x51c9d62b, 0x8dc7a4), (0x5e2ee0f0, 0x8dc7dc), (0x63441cb4, 0x8dc814),
        (0x72a577ce, 0x8dc84c), (0x8572bce2, 0x8dc884), (0x8cdf8c70, 0x8dc8bc), (0x9ba451e4, 0x8dc8f4),
        (0x9dc04436, 0x8dc92c), (0xa114ec67, 0x8dc964), (0xa53d12ae, 0x8dc99c), (0xa547adde, 0x8dc9d4),
        (0xa6b180ac, 0x8dca0c), (0xa91b0402, 0x8dca44), (0xacee8542, 0x8dca7c), (0xb2e761d4, 0x8dcab4),
        (0xd0b1d189, 0x8dcaec), (0xe315a0b2, 0x8dcb24), (0xf80196c1, 0x8dcb5c),
    )),
    ('cellSysmodule', 0xd50ac0, (
        (0x112a5ee9, 0x8dcb94), (0x32267a31, 0x8dcbcc), (0x5a59e258, 0x8dcc04), (0x63ff6ff9, 0x8dcc3c),
    )),
    ('cellSysutil', 0xd50ad0, (
        (0x0bae8772, 0x8dcc74), (0x189a74da, 0x8dccac), (0x1e7bff94, 0x8dcce4), (0x1e930eef, 0x8dcd1c),
        (0x3d1e1931, 0x8dcd54), (0x40e895d3, 0x8dcd8c), (0x4692ab35, 0x8dcdc4), (0x744c1544, 0x8dcdfc),
        (0x75bbb672, 0x8dce34), (0x7603d3db, 0x8dce6c), (0x7fcfc915, 0x8dcea4), (0x8b7ed64b, 0x8dcedc),
        (0x938013a0, 0x8dcf14), (0x9d98afa0, 0x8dcf4c), (0xa322db75, 0x8dcf84), (0xb53c54fa, 0x8dcfbc),
        (0xb6d84526, 0x8dcff4), (0xed5d96af, 0x8dd02c), (0xedadd797, 0x8dd064), (0xf0ec3ccc, 0x8dd09c),
        (0xfbd5c856, 0x8dd0d4),
    )),
    ('cellNetCtl', 0xd509f8, (
        (0x04459230, 0x8dd10c), (0x0ce13c6b, 0x8dd144), (0x0f1f13d3, 0x8dd17c), (0x105ee2cb, 0x8dd1b4),
        (0x1e585b5d, 0x8dd1ec), (0x3a12865f, 0x8dd224), (0xbd5a59fc, 0x8dd25c),
    )),
    ('sys_net', 0xd50d6c, (
        (0x139a9e9b, 0x8dd294), (0x1f953b9f, 0x8dd2cc), (0x28e208bb, 0x8dd304), (0x3f09e20a, 0x8dd33c),
        (0x6005cde1, 0x8dd374), (0x64f66d35, 0x8dd3ac), (0x6db6e8cd, 0x8dd3e4), (0x71f4c717, 0x8dd41c),
        (0x858a930b, 0x8dd454), (0x88f03575, 0x8dd48c), (0x8ccf05ed, 0x8dd4c4), (0x9647570b, 0x8dd4fc),
        (0x9c056962, 0x8dd534), (0xa50777c6, 0x8dd56c), (0xa9a079e0, 0x8dd5a4), (0xad09481b, 0x8dd5dc),
        (0xb0a59804, 0x8dd614), (0xb68d5625, 0x8dd64c), (0xc94f6939, 0x8dd684), (0xdabbc2c0, 0x8dd6bc),
        (0xdc751b40, 0x8dd6f4), (0xfba04f37, 0x8dd72c), (0xfdb8f926, 0x8dd764), (0x051ee3ee, 0x8df594),
    )),
    ('cellAudio', 0xd508b8, (
        (0x0b168f92, 0x8dd79c), (0x377e0cd9, 0x8dd7d4), (0x4129fe2d, 0x8dd80c), (0x74a66af0, 0x8dd844),
        (0x89be28f2, 0x8dd87c), (0xca5ac370, 0x8dd8b4), (0xcd7bc431, 0x8dd8ec), (0xff3626fd, 0x8dd924),
    )),
    ('sys_fs', 0xd50d08, (
        (0x0d5b4a14, 0x8dd95c), (0x2cb51f0d, 0x8dd994), (0x3f61245c, 0x8dd9cc), (0x4d5ff8e2, 0x8dda04),
        (0x5c74903d, 0x8dda3c), (0x718bf5f8, 0x8dda74), (0x7de6dced, 0x8ddaac), (0x7f4677a8, 0x8ddae4),
        (0x8cb722d5, 0x8ddb1c), (0xa397d042, 0x8ddb54), (0xba901fe6, 0x8ddb8c), (0xecdcf2ab, 0x8ddbc4),
        (0xef3efa34, 0x8ddbfc), (0xff42dcc3, 0x8ddc34),
    )),
    ('sys_io', 0xd50d40, (
        (0x1cf98800, 0x8ddc6c), (0x2f1774d5, 0x8ddca4), (0x433f6ec0, 0x8ddcdc), (0x4ab1fa77, 0x8ddd14),
        (0x578e3c98, 0x8ddd4c), (0x8b72cda1, 0x8ddd84), (0xa5f85e4d, 0x8dddbc), (0xa703a51d, 0x8dddf4),
        (0xdeefdfa7, 0x8dde2c), (0xf65544ee, 0x8dde64), (0xff0a21b7, 0x8dde9c),
    )),
    ('cellSync', 0xd50ab4, (
        (0x167ea63e, 0x8dded4), (0xaa355278, 0x8ddf0c), (0xe1bc7add, 0x8ddf44),
    )),
    ('cellSpurs', 0xd50a30, (
        (0x011ee38b, 0x8ddf7c), (0x16394a4e, 0x8ddfb4), (0x1656d49f, 0x8ddfec), (0x1d46fedf, 0x8de024),
        (0x22aab31d, 0x8de05c), (0x30aa96c4, 0x8de094), (0x32b94add, 0x8de0cc), (0x373523d4, 0x8de104),
        (0x4e66d483, 0x8de13c), (0x57e4dec3, 0x8de174), (0x5ef96465, 0x8de1ac), (0x5fd43fe4, 0x8de1e4),
        (0x652b70e2, 0x8de21c), (0x73e06f91, 0x8de254), (0x87630976, 0x8de28c), (0x8a85674d, 0x8de2c4),
        (0x95180230, 0x8de2fc), (0x98d5b343, 0x8de334), (0x9dcbcb5d, 0x8de36c), (0x9f72add3, 0x8de3a4),
        (0xa789e631, 0x8de3dc), (0xb8474eff, 0x8de414), (0xb9bc6207, 0x8de44c), (0xbeb600ac, 0x8de484),
        (0xc0158d8b, 0x8de4bc), (0xc10931cb, 0x8de4f4), (0xca4c4600, 0x8de52c), (0xd2e23fa9, 0x8de564),
        (0xefeb2679, 0x8de59c), (0xf5507729, 0x8de5d4), (0xf843818d, 0x8de60c),
    )),
    ('sceNp', 0xd50b64, (
        (0x000e53cc, 0x8de644), (0x01fbbc9b, 0x8de67c), (0x0968aa36, 0x8de6b4), (0x166dcc11, 0x8de6ec),
        (0x168fcece, 0x8de724), (0x27c69eba, 0x8de75c), (0x4026eac5, 0x8de794), (0x442381f7, 0x8de7cc),
        (0x58fa4fcd, 0x8de804), (0x5de61626, 0x8de83c), (0x5e849303, 0x8de874), (0x5f2d9257, 0x8de8ac),
        (0x6453b27b, 0x8de8e4), (0x64a704cc, 0x8de91c), (0x6ee62ed2, 0x8de954), (0x73931bd0, 0x8de98c),
        (0x806960ab, 0x8de9c4), (0x8297f1ec, 0x8de9fc), (0x8440537c, 0x8dea34), (0xa1709abd, 0x8dea6c),
        (0xa7bff757, 0x8deaa4), (0xacb9ee8e, 0x8deadc), (0xad218faf, 0x8deb14), (0xafef640d, 0x8deb4c),
        (0xb1e0718b, 0x8deb84), (0xbcdbb2ab, 0x8debbc), (0xbd28fdbf, 0x8debf4), (0xbe07c708, 0x8dec2c),
        (0xce81c7f0, 0x8dec64), (0xceeebc7a, 0x8dec9c), (0xe035f7d6, 0x8decd4), (0xe6c8f3f9, 0x8ded0c),
        (0xe7dcd3b4, 0x8ded44), (0xea2e9ffc, 0x8ded7c), (0xeb7a3d84, 0x8dedb4), (0xec0a1fbf, 0x8dedec),
        (0xecd503de, 0x8dee24), (0xf2b3338a, 0x8dee5c), (0xfb87cf5e, 0x8dee94), (0xfe37a7f4, 0x8deecc),
    )),
    ('cellSysutilAvconfExt', 0xd50b24, (
        (0xc7020f62, 0x8def04),
    )),
    ('sysPrxForUser', 0xd50cb0, (
        (0x1573dc3f, 0x8def3c), (0x1bc200f4, 0x8def74), (0x1c9a942c, 0x8defac), (0x24a1ea07, 0x8defe4),
        (0x2a6d9d51, 0x8df01c), (0x2c847572, 0x8df054), (0x2f85c0ef, 0x8df08c), (0x350d454e, 0x8df0c4),
        (0x42b23552, 0x8df0fc), (0x67f9fedb, 0x8df134), (0x744680a2, 0x8df16c), (0x8461e528, 0x8df1a4),
        (0x84bb6774, 0x8df1dc), (0x96328741, 0x8df214), (0xa2c7ba64, 0x8df24c), (0xaeb78725, 0x8df284),
        (0xaff080a4, 0x8df2bc), (0xc3476d0c, 0x8df2f4), (0xda0eb71a, 0x8df32c), (0xe0998dbf, 0x8df364),
        (0xe6f2c1e7, 0x8df39c), (0xe9a1bd84, 0x8df3d4),
    )),
)


def _import_meta(base):
    """Our own library table for the proc PRX param: 0x2C-byte entries (size, version, attrs, nfunc, name, NIDs,
    slots), library names and NID tables. Only the fields Session reads are meaningful."""
    names, nids, ents = bytearray(), bytearray(), []
    n_libs = len(IMPORTS)
    lib_area = base + 0x40
    names_area = lib_area + 0x2C * n_libs
    name_off = {}
    for lib, _slot, _e in IMPORTS:
        name_off[lib] = len(names)
        names += lib.encode() + b"\0"
    nid_area = (names_area + len(names) + 15) & ~15
    for lib, slot, e in IMPORTS:
        ents.append(struct.pack(">BBHHHHH4xIII16x", 0x2C, 0, 0x0101, 0x0001, len(e), 0, 0,
                                names_area + name_off[lib], nid_area + len(nids), slot))
        for nid, _stub in e:
            nids += struct.pack(">I", nid)
    lib_tab = b"".join(ents)
    blob = bytearray(nid_area - base + len(nids))
    blob[0x40:0x40 + len(lib_tab)] = lib_tab
    blob[names_area - base:names_area - base + len(names)] = names
    blob[nid_area - base:] = nids
    param = struct.pack(">8I", 0x20, 0x1B434CEC, 4, 0x00420001, lib_area, lib_area, lib_area, lib_area + len(lib_tab))
    blob[0:0x20] = param
    return bytes(blob), param


def _text_image():
    end = STUB_HI
    img = bytearray(end - TEXT_VA)
    struct.pack_into(">I", img, TOC_CHAIN - TEXT_VA, ENTRY_OPD)
    img[CODE_LO - TEXT_VA:CODE_HI - TEXT_VA] = struct.pack(">I", FILLER) * ((CODE_HI - CODE_LO) // 4)
    for addr, code in _natives().items():
        img[addr - TEXT_VA:addr - TEXT_VA + len(code)] = code
    for _lib, slot, ents in IMPORTS:
        for i, (_nid, stub) in enumerate(ents):
            img[stub - TEXT_VA:stub - TEXT_VA + 0x38] = _stub(slot + 4 * i)
    return bytes(img)


def _data_image():
    img = bytearray(ENTRY_OPD + 8 - DATA_VA)
    struct.pack_into(">II", img, ENTRY_OPD - DATA_VA, ENTRY_CODE, TOC)     # entry OPD: GetGameTOC() chain
    return bytes(img)


def _elf(segments, entry):
    """segments: (p_type, flags, vaddr, data, memsz). File: ELF header, program headers, page-aligned data."""
    phnum = len(segments)
    off = (0x40 + 0x38 * phnum + 0xFFF) & ~0xFFF
    ph, body = bytearray(), bytearray()
    for p_type, flags, va, data, memsz in segments:
        ph += struct.pack(">IIQQQQQQ", p_type, flags, off + len(body), va, va, len(data), memsz,
                          0x10000 if p_type == 1 else 8)
        body += data
        body += bytes((-len(body)) & 0xFFF)
    ident = b"\x7fELF" + bytes([2, 2, 1, 0x66, 0]) + b"GVSYN\0\0"           # ELF64 BE, CellOS LV-2, tag
    hdr = ident + struct.pack(">HHIQQQIHHHHHH", 2, 0x15, 1, entry, 0x40, 0, 0, 0x40, 0x38, phnum, 0x40, 0, 0)
    out = bytearray(hdr) + ph
    out += bytes(off - len(out))
    return bytes(out + body)


_CACHE = None


def build(cfg=None):
    """Synthetic BO2 1.19 EBOOT image (ELF64 bytes). Built once per process."""
    global _CACHE
    if _CACHE is None:
        meta, param = _import_meta(META_VA)
        _CACHE = _elf([
            (1, 0x5, TEXT_VA, _text_image(), TEXT_MEMSZ),            # RX: code, stubs, (zero) rodata
            (1, 0x6, DATA_VA, _data_image(), DATA_MEMSZ),            # RW: data + BSS
            (1, 0x4, META_VA, meta, len(meta)),                      # R: our import library table
            (0x60000002, 0, META_VA, param, len(param)),             # proc PRX param -> import table
        ], ENTRY_OPD)
    return _CACHE
