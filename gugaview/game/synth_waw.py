"""Synthetic stand-in for the WaW (T4, PS3 MP, HEN EBOOT) executable.

GugaView never runs real WaW game code: every EBOOT text address is either an HLE'd engine function, a byte
range a menu patched, an import stub, or an "unknown game call" that returns 0. What a menu really takes from the
EBOOT is
  * the address-space layout (hardcoded hook / engine / global addresses must be mapped, text must be text),
  * a handful of pointer words in .data that the menus dereference,
  * the import stubs (a menu may call or detour a game import stub, e.g. cellPadGetData's),
  * (in the session) the original words at detour sites, used to unwind detour continuations.
Measured with _claude_work/synth/waw/trace_eboot.py (every executed load traced) and static_scan.py over
ParadiseWAW HEN and CFW 1.3, pre-game and in-match: the only file-backed EBOOT bytes the menus read are the
four .data pointers below. So this image has:
  * the same PT_LOAD layout as the decrypted HEN EBOOT (text 0x10000..0x84D4C8 RX, data 0x850000.., BSS to
    0x35CB3B8),
  * text filled with one self-chosen no-op word (ori r2,r2,0). Nothing executes it in place (hooks intercept
    EBOOT text), but a menu that copies a function's first instructions into a trampoline and runs them gets
    harmless no-ops instead of illegal zero words, and the session's continuation analysis (which reads the
    image) sees the same no-ops, so the stack stays balanced,
  * .data containing only these pointers (addresses, reconstructed by analysis, no game data copied):
        0x871564 -> 0xA95CD8   address of the cg pointer (aimbot view origin: **(0x871564) + 0x58)
        0x8715B0 -> 0xAA99E0   in-match test: **(0x8715B0) > 0x10000
        0x873D24 -> 0xAE96E0   in-match test: *(*(0x873D24) + 0xF) == 1
        0x876D78 -> 0x11B7E80  slot holding a dvar_t* (prx+0x58f0: **(0x876D78) > 0x10000 -> set its value)
    every pointee lies in BSS (zero), exactly as in the real image before the game runs.
  * 214 import stubs at the game's stub addresses (0x648894..0x64A354), self-written in their own instruction
    order (same contract: save TOC, load the OPD from the import slot, call it), and our own libstub table
    (public library names + public NIDs + slot addresses, in the game's library order) in a small read-only
    segment at 0x35D0000 (past BSS, below the PRX load address 0x3600000) referenced by a proc PRX param.
    The session resolves every slot to its HLE import like with the real file, so a menu that calls or hooks a
    game import stub reaches the same HLE, and HLE trampolines are allocated in the same order as with the
    real EBOOT (menus' resolved import descriptors then hold the same values).
  * no code, strings or tables from the game (check: _claude_work/synth/check_no_copy.py).
"""
import struct

TEXT_VA, TEXT_SIZE, TEXT_FLAGS = 0x10000, 0x83D4C8, 0x400005      # R+X (+ Sony's 0x400000 attribute bit)
DATA_VA, DATA_MEMSZ, DATA_FLAGS = 0x850000, 0x2D7B3B8, 0x600006    # R+W, BSS ends at 0x35CB3B8
META_VA = 0x035D0000                 # our import metadata (past BSS end, below the PRX at 0x3600000)
FILLER = 0x60420000                  # ori r2,r2,0 : a no-op
DATA_POINTERS = {
    0x871564: 0x00A95CD8,
    0x8715B0: 0x00AA99E0,
    0x873D24: 0x00AE96E0,
    0x876D78: 0x011B7E80,
}

_cache = {}


def _d(op, rt, ra, imm):
    return (op << 26) | ((rt & 31) << 21) | ((ra & 31) << 16) | (imm & 0xFFFF)


def _stub(slot):
    """Import stub, own instruction order: li/oris/lwz r12 (the shape Session uses to find stubs), then load the
    OPD's code word, save the TOC, mtctr, load the callee TOC, branch always via CTR (BO=20, BI=31)."""
    hi = ((slot + 0x8000) >> 16) & 0xFFFF
    lo = (slot - (hi << 16)) & 0xFFFF
    return struct.pack(">8I", _d(14, 12, 0, 0), _d(25, 12, 12, hi), _d(32, 12, 12, lo),
                       _d(32, 0, 12, 0),                          # lwz r0,0(r12)
                       _d(62, 2, 1, 0x28),                        # std r2,0x28(r1)
                       (31 << 26) | (0 << 21) | (0x120 << 11) | (467 << 1),   # mtctr r0
                       _d(32, 2, 12, 4),                          # lwz r2,4(r12)
                       0x4E9F0420)                                # bcctr 20,31


def _import_meta(base):
    """Our libstub table (0x2C-byte entries: size, version, attributes, nfunc, name, NIDs, slots), names, NIDs,
    and the 0x28-byte proc PRX param pointing at it."""
    n = len(IMPORT_LIBS)
    lib_area = base + 0x40
    names_area = lib_area + 0x2C * n
    names, name_off = bytearray(), {}
    for lib, _v, _slot, _e in IMPORT_LIBS:
        name_off[lib] = len(names)
        names += lib.encode() + b"\0"
    nid_area = (names_area + len(names) + 15) & ~15
    nids, ents = bytearray(), []
    for lib, (v1, v2), slot, e in IMPORT_LIBS:
        ents.append(struct.pack(">BBHHHHH4xIII16x", 0x2C, 0, v1, v2, len(e), 0, 0,
                                names_area + name_off[lib], nid_area + len(nids), slot))
        for nid, _stub_va in e:
            nids += struct.pack(">I", nid)
    tab = b"".join(ents)
    blob = bytearray(nid_area - base + len(nids))
    blob[0x40:0x40 + len(tab)] = tab
    blob[names_area - base:names_area - base + len(names)] = names
    blob[nid_area - base:] = nids
    param = struct.pack(">10I", 0x28, 0x1B434CEC, 2, 0x00420001, lib_area, lib_area, lib_area, lib_area + len(tab),
                        0, 0)
    blob[0:0x28] = param
    return bytes(blob), param


def build(cfg=None, pointers=True, imports=True):
    """ELF64 (big-endian, PPC64, ET_EXEC) image that gugaview.loader.elf.load_executable maps."""
    key = (bool(pointers), bool(imports))
    if key in _cache:
        return _cache[key]
    ptrs = DATA_POINTERS if pointers else {}
    data_filesz = ((max(ptrs) + 4 - DATA_VA + 0xFFF) & ~0xFFF) if ptrs else 0
    data = bytearray(data_filesz)
    for a, v in ptrs.items():
        struct.pack_into(">I", data, a - DATA_VA, v)
    text = bytearray(struct.pack(">I", FILLER) * (TEXT_SIZE // 4))
    meta = param = b""
    if imports:
        for _lib, _v, slot, ents in IMPORT_LIBS:
            for i, (_nid, stub_va) in enumerate(ents):
                text[stub_va - TEXT_VA:stub_va - TEXT_VA + 0x20] = _stub(slot + 4 * i)
        meta, param = _import_meta(META_VA)

    segs = [(1, TEXT_FLAGS, TEXT_VA, bytes(text), TEXT_SIZE, 0x10000),
            (1, DATA_FLAGS, DATA_VA, bytes(data), DATA_MEMSZ, 0x10000)]
    if imports:
        segs.append((1, 0x4, META_VA, meta, len(meta), 0x10000))
    phnum, phoff = len(segs) + (1 if imports else 0), 0x40
    off = 0x10000                            # keep file offsets page aligned like a normal PS3 ELF
    ph, body, offs = bytearray(), bytearray(), []
    for p_type, flags, va, blob, memsz, al in segs:
        offs.append(off + len(body))
        ph += struct.pack(">IIQQQQQQ", p_type, flags, off + len(body), va, va, len(blob), memsz, al)
        body += blob
        body += bytes((-len(body)) & 0xFFFF)
    if imports:                              # PT 0x60000002 -> the param at the start of the metadata segment
        ph += struct.pack(">IIQQQQQQ", 0x60000002, 0, offs[2], META_VA, META_VA, len(param), len(param), 4)
    eh = bytearray(0x40)
    eh[0:16] = b"\x7fELF\x02\x02\x01\x66" + bytes(8)          # ELFCLASS64, big-endian, OSABI 0x66 (CellOS LV-2)
    struct.pack_into(">HHIQQQIHHHHHH", eh, 0x10, 2, 0x15, 1, 0, phoff, 0, 0, 0x40, 0x38, phnum, 0x40, 0, 0)
    out = bytearray(eh + ph)
    out += bytes(off - len(out))
    out += body
    img = bytes(out)
    _cache[key] = img
    return img


# ---------------------------------------------------------------- facts (generated by
# _claude_work/synth/limits/gen_waw_imports.py from analysis of the real image: public library names, public
# NIDs, slot and stub addresses -- no code or data bytes)
# prx param @ 0x84d4a0 size 0x84d4a0: magic 0x1b434cec ver 2 libstub 0x674630..0x674948
IMPORT_LIBS = (  # (public library name, attrs/version halfwords, slot table, ((NID, stub address), ...))
    ('cellResc', (0x0001, 0x0009), 0x86c118, ((0x01220224, 0x648894), (0x0d3c22ce, 0x6488b4), (0x10db5b1a, 0x6488d4), (0x22ae06d8, 0x6488f4), (0x23134710, 0x648914), (0x25c107e6, 0x648934), (0x516ee89e, 0x648954), (0x5a338cdb, 0x648974), (0x6cd0f95f, 0x648994), (0x8107277c, 0x6489b4), (0xd1ca0503, 0x6489d4), (0xd3758645, 0x6489f4), (0xe0cef79e, 0x648a14),)),
    ('cellMic', (0x0001, 0x0009), 0x86c0d4, ((0x05709bbf, 0x648a34), (0x323deb41, 0x648a54), (0x65336418, 0x648a74), (0x6bc46aab, 0x648a94), (0x7903400e, 0x648ab4), (0x8325e02d, 0x648ad4), (0x8d229f8e, 0x648af4), (0xb30780eb, 0x648b14), (0xc414faa5, 0x648b34), (0xc6328caa, 0x648b54), (0xdd724314, 0x648b74), (0xfcfaf246, 0x648b94),)),
    ('sceNpTrophy', (0x0001, 0x0009), 0x86c294, ((0x1197b52c, 0x648bb4), (0x1c25470d, 0x648bd4), (0x3741ecc7, 0x648bf4), (0x39567781, 0x648c14), (0x623cd2dc, 0x648c34), (0x8ceedd21, 0x648c54), (0xa7fabf4d, 0x648c74), (0xb3ac3478, 0x648c94), (0xe3bf9a28, 0x648cb4),)),
    ('cellGame', (0x0001, 0x0009), 0x86c060, ((0x3a5d726a, 0x648cd4), (0x70acec67, 0x648cf4), (0xb0a1f8c6, 0x648d14), (0xce4374f6, 0x648d34), (0xdb9819f3, 0x648d54), (0xf52639ea, 0x648d74),)),
    ('cellL10n', (0x0001, 0x0009), 0x86c0c8, ((0x2b84030c, 0x648d94), (0x317ab7c2, 0x648db4), (0x72632e53, 0x648dd4),)),
    ('cellGcmSys', (0x0001, 0x0009), 0x86c078, ((0x055bd74d, 0x648df4), (0x15bae46b, 0x648e14), (0x21397818, 0x648e34), (0x21ac3697, 0x648e54), (0x2a6fba9c, 0x648e74), (0x3a33c1fd, 0x648e94), (0x4ae8d215, 0x648eb4), (0x63441cb4, 0x648ed4), (0x72a577ce, 0x648ef4), (0xa114ec67, 0x648f14), (0xa53d12ae, 0x648f34), (0xa547adde, 0x648f54), (0xa6b180ac, 0x648f74), (0xa91b0402, 0x648f94), (0xb2e761d4, 0x648fb4), (0xd01b570d, 0x648fd4), (0xd0b1d189, 0x648ff4), (0xd34a420d, 0x649014), (0xe315a0b2, 0x649034), (0xf80196c1, 0x649054),)),
    ('cellSysmodule', (0x0001, 0x0009), 0x86c1d8, ((0x112a5ee9, 0x649074), (0x32267a31, 0x649094), (0x5a59e258, 0x6490b4), (0x63ff6ff9, 0x6490d4),)),
    ('cellSysutil', (0x0001, 0x0009), 0x86c1e8, ((0x0bae8772, 0x6490f4), (0x189a74da, 0x649114), (0x3d1e1931, 0x649134), (0x40e895d3, 0x649154), (0x4692ab35, 0x649174), (0x7603d3db, 0x649194), (0x7fcfc915, 0x6491b4), (0x887572d5, 0x6491d4), (0x8b7ed64b, 0x6491f4), (0x9d98afa0, 0x649214), (0xa322db75, 0x649234), (0xb53c54fa, 0x649254), (0xb6d84526, 0x649274), (0xc01b4e7c, 0x649294), (0xedadd797, 0x6492b4), (0xf0ec3ccc, 0x6492d4), (0xf4e3caa0, 0x6492f4), (0xfbd5c856, 0x649314),)),
    ('sysPrxForUser', (0x0001, 0x0009), 0x86c2b8, ((0x1573dc3f, 0x649334), (0x1bc200f4, 0x649354), (0x24a1ea07, 0x649374), (0x2c847572, 0x649394), (0x2f85c0ef, 0x6493b4), (0x350d454e, 0x6493d4), (0x42b23552, 0x6493f4), (0x744680a2, 0x649414), (0x8461e528, 0x649434), (0x96328741, 0x649454), (0xa2c7ba64, 0x649474), (0xaff080a4, 0x649494), (0xc3476d0c, 0x6494b4), (0xe0da8efd, 0x6494d4), (0xe6f2c1e7, 0x6494f4), (0x67f9fedb, 0x64a334),)),
    ('cellNetCtl', (0x0001, 0x0009), 0x86c104, ((0x04459230, 0x649514), (0x0f1f13d3, 0x649534), (0x105ee2cb, 0x649554), (0x1e585b5d, 0x649574), (0xbd5a59fc, 0x649594),)),
    ('sys_net', (0x0001, 0x0009), 0x86c340, ((0x139a9e9b, 0x6495b4), (0x1f953b9f, 0x6495d4), (0x6005cde1, 0x6495f4), (0x6db6e8cd, 0x649614), (0x71f4c717, 0x649634), (0x858a930b, 0x649654), (0x88f03575, 0x649674), (0x8ccf05ed, 0x649694), (0x9647570b, 0x6496b4), (0x9c056962, 0x6496d4), (0xb0a59804, 0x6496f4), (0xb68d5625, 0x649714), (0xdabbc2c0, 0x649734), (0xfdb8f926, 0x649754), (0x28e208bb, 0x64a0b4), (0x3f09e20a, 0x64a0d4), (0x64f66d35, 0x64a0f4), (0xc94f6939, 0x64a114), (0xdc751b40, 0x64a134), (0xfba04f37, 0x64a154),)),
    ('cellAudio', (0x0001, 0x0009), 0x86c038, ((0x0b168f92, 0x649774), (0x377e0cd9, 0x649794), (0x4129fe2d, 0x6497b4), (0x56dfe179, 0x6497d4), (0x5b1e2c73, 0x6497f4), (0x74a66af0, 0x649814), (0x89be28f2, 0x649834), (0xca5ac370, 0x649854), (0xcd7bc431, 0x649874), (0xff3626fd, 0x649894),)),
    ('sys_fs', (0x0001, 0x0009), 0x86c2f8, ((0x2cb51f0d, 0x6498b4), (0x3f61245c, 0x6498d4), (0x4d5ff8e2, 0x6498f4), (0x5c74903d, 0x649914), (0x718bf5f8, 0x649934), (0x7de6dced, 0x649954), (0xa397d042, 0x649974), (0xba901fe6, 0x649994), (0xc1c507e7, 0x6499b4), (0xdb869f20, 0x6499d4), (0xef3efa34, 0x6499f4), (0xff42dcc3, 0x649a14),)),
    ('sys_io', (0x0001, 0x0009), 0x86c328, ((0x0e2dfaad, 0x649a34), (0x1cf98800, 0x649a54), (0x3aaad464, 0x649a74), (0x8b72cda1, 0x649a94), (0xf65544ee, 0x649ab4), (0xf83f8182, 0x649ad4),)),
    ('cellSync', (0x0001, 0x0009), 0x86c1d4, ((0xd59aa307, 0x649af4),)),
    ('cellSpurs', (0x0001, 0x0009), 0x86c158, ((0x011ee38b, 0x649b14), (0x16394a4e, 0x649b34), (0x1656d49f, 0x649b54), (0x22aab31d, 0x649b74), (0x373523d4, 0x649b94), (0x4e66d483, 0x649bb4), (0x52cc6c82, 0x649bd4), (0x5ef96465, 0x649bf4), (0x652b70e2, 0x649c14), (0x73e06f91, 0x649c34), (0x87630976, 0x649c54), (0x8a85674d, 0x649c74), (0x95180230, 0x649c94), (0x9f72add3, 0x649cb4), (0xa789e631, 0x649cd4), (0xaa6269a8, 0x649cf4), (0xb9bc6207, 0x649d14), (0xbeb600ac, 0x649d34), (0xc10931cb, 0x649d54), (0xe0a6dbe4, 0x649d74), (0x182d9890, 0x64a174), (0x32b94add, 0x64a194), (0x57e4dec3, 0x64a1b4), (0x5fd43fe4, 0x64a1d4), (0x69726aa2, 0x64a1f4), (0x75211196, 0x64a214), (0x98d5b343, 0x64a234), (0xacfc8dbc, 0x64a254), (0xca4c4600, 0x64a274), (0xd2e23fa9, 0x64a294), (0xf843818d, 0x64a2b4),)),
    ('sceNp', (0x0001, 0x0009), 0x86c230, ((0x0968aa36, 0x649d94), (0x166dcc11, 0x649db4), (0x168a3117, 0x649dd4), (0x3f0808aa, 0x649df4), (0x58fa4fcd, 0x649e14), (0x5de61626, 0x649e34), (0x5f2d9257, 0x649e54), (0x6ee62ed2, 0x649e74), (0x7e2fef28, 0x649e94), (0x8440537c, 0x649eb4), (0xa7bff757, 0x649ed4), (0xacb9ee8e, 0x649ef4), (0xad218faf, 0x649f14), (0xbcc09fe7, 0x649f34), (0xbd28fdbf, 0x649f54), (0xce81c7f0, 0x649f74), (0xceeebc7a, 0x649f94), (0xd208f91d, 0x649fb4), (0xe035f7d6, 0x649fd4), (0xe6c8f3f9, 0x649ff4), (0xe7dcd3b4, 0x64a014), (0xea2e9ffc, 0x64a034), (0xeb7a3d84, 0x64a054), (0xfb87cf5e, 0x64a074), (0xfe37a7f4, 0x64a094),)),
    ('cellSheap', (0x0001, 0x0009), 0x86c14c, ((0x4b1383fb, 0x64a2d4), (0x5c5994bd, 0x64a2f4), (0xbbb47cd8, 0x64a314),)),
)
