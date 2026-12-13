"""Build a tiny, unencrypted Xbox 360 menu plugin (XEX2 DLL) from hand-assembled PowerPC, for tests.

The plugin does what real menus do, in miniature:
  DllMain       ExCreateThread(MenuThread)
  MenuThread    loop: if XamGetCurrentTitleId() == BO2, PatchInJump(HOOK -> Render) with plain stores; Sleep(500)
  Render        XamInputGetState(0, 0, &st); colour = red if A is held else white;
                VMX128 maths for x (vspltisw128/vcsxwfp128/vmulfp128/vaddfp128/stvx128 -> 156.0);
                R_AddCmdDrawStretchPic(100, 100, 300, 200, 0, 0, 1, 1, colour, 0);
                R_AddCmdDrawText("GugaView 360", 0x7FFFFFFF, 0, x, 140, 1, 1, 0, colour, 0)
"""
import struct

BASE = 0x90020000
HOOK = 0x82400000
DRAWTEXT, DRAWPIC = 0x828B8BA0, 0x828B86C0


def addi(rt, ra, si): return (14 << 26) | (rt << 21) | (ra << 16) | (si & 0xFFFF)
def li(rt, si): return addi(rt, 0, si)
def lis(rt, si): return (15 << 26) | (rt << 21) | (si & 0xFFFF)
def ori(ra, rs, ui): return (24 << 26) | (rs << 21) | (ra << 16) | (ui & 0xFFFF)
def stw(rs, d, ra): return (36 << 26) | (rs << 21) | (ra << 16) | (d & 0xFFFF)
def stwu(rs, d, ra): return (37 << 26) | (rs << 21) | (ra << 16) | (d & 0xFFFF)
def lwz(rt, d, ra): return (32 << 26) | (rt << 21) | (ra << 16) | (d & 0xFFFF)
def lhz(rt, d, ra): return (40 << 26) | (rt << 21) | (ra << 16) | (d & 0xFFFF)
def lfs(ft, d, ra): return (48 << 26) | (ft << 21) | (ra << 16) | (d & 0xFFFF)
def std(rs, d, ra): return (62 << 26) | (rs << 21) | (ra << 16) | (d & 0xFFFC)
def andi_(ra, rs, ui): return (28 << 26) | (rs << 21) | (ra << 16) | (ui & 0xFFFF)
def cmpw(ra, rb): return (31 << 26) | (ra << 16) | (rb << 11)
def mr(ra, rs): return (31 << 26) | (rs << 21) | (ra << 16) | (rs << 11) | (444 << 1)


MFLR12, MTLR12, MTCTR11, BCTRL, BLR = 0x7D8802A6, 0x7D8803A6, 0x7D6903A6, 0x4E800421, 0x4E800020


def vx128_ldst(key, vd, ra, rb):
    return (4 << 26) | ((vd & 31) << 21) | (ra << 16) | (rb << 11) | (key << 4) | ((vd >> 5) << 2) | 3


def vx128_5(sel, vd, va, vb):
    return ((5 << 26) | ((vd & 31) << 21) | ((va & 31) << 16) | ((vb & 31) << 11) | (((va >> 6) & 1) << 10)
            | (sel << 6) | (((va >> 5) & 1) << 5) | (1 << 4) | ((vd >> 5) << 2) | (vb >> 5))


def vx128_6a(key, vd, vb, uimm):
    return (6 << 26) | ((vd & 31) << 21) | (uimm << 16) | ((vb & 31) << 11) | (key << 4) | ((vd >> 5) << 2) | (vb >> 5)


class Asm:
    def __init__(self, base):
        self.base, self.words, self.labels, self.fix = base, [], {}, []

    @property
    def pc(self):
        return self.base + 4 * len(self.words)

    def label(self, n):
        self.labels[n] = self.pc

    def __call__(self, *ws):
        self.words.extend(ws)

    def b(self, target, link=False, cond=None):
        self.fix.append((len(self.words), target, link, cond))
        self.words.append(0)

    def load32(self, r, v):
        self(lis(r, v >> 16), ori(r, r, v & 0xFFFF))

    def resolve(self, extra):
        lab = dict(self.labels)
        lab.update(extra)
        for i, tgt, link, cond in self.fix:
            pc = self.base + 4 * i
            rel = lab[tgt] - pc
            if cond is None:
                self.words[i] = (18 << 26) | (rel & 0x03FFFFFC) | (1 if link else 0)
            else:
                bo, bi = cond
                self.words[i] = (16 << 26) | (bo << 21) | (bi << 16) | (rel & 0xFFFC)
        return b"".join(struct.pack(">I", w) for w in self.words)


def build():
    code = Asm(BASE + 0x1000)
    imports = [("xboxkrnl.exe", 0x0D, "ExCreateThread"), ("xboxkrnl.exe", 0x5A, "KeDelayExecutionThread"),
               ("xam.xex", 0x1CF, "XamGetCurrentTitleId"), ("xam.xex", 0x191, "XamInputGetState")]
    thunk_base = BASE + 0x3000
    thunks = {}
    for i, (_lib, _o, name) in enumerate(imports):
        thunks[name] = thunk_base + 0x20 * i + 4

    def prologue(frame=0x100):
        code(MFLR12, stw(12, -8, 1), stwu(1, -frame, 1))

    def epilogue(frame=0x100):
        code(addi(1, 1, frame), lwz(12, -8, 1), MTLR12, BLR)

    # DllMain(hModule, reason, reserved)
    code.label("DllMain")
    prologue()
    code(addi(3, 1, 0x50), li(4, 0), addi(5, 1, 0x54), li(6, 0))
    code.load32(7, 0)                      # patched below: MenuThread address
    code(li(8, 0), li(9, 0))
    code.b("ExCreateThread", link=True)
    code(li(3, 1))
    epilogue()

    # MenuThread(param)
    code.label("MenuThread")
    prologue()
    code.label("loop")
    code.b("XamGetCurrentTitleId", link=True)
    code.load32(4, 0x415608C3)
    code(cmpw(3, 4))
    code.b("sleep", cond=(4, 2))           # bne
    code(lis(5, HOOK >> 16))
    code.load32(6, 0)                      # patched: 0x3D60_0000 | Render >> 16
    code(stw(6, 0, 5))
    code.load32(6, 0)                      # patched: 0x616B_0000 | Render & 0xFFFF
    code(stw(6, 4, 5))
    code.load32(6, 0x7D6903A6)
    code(stw(6, 8, 5))
    code.load32(6, 0x4E800420)
    code(stw(6, 12, 5))
    code.label("sleep")
    code(lis(6, 0xFFB3), ori(6, 6, 0xB4C0))           # -5,000,000 (500 ms in 100 ns units), sign-extended
    code(std(6, 0x40, 1))
    code(li(3, 1), li(4, 0), addi(5, 1, 0x40))
    code.b("KeDelayExecutionThread", link=True)
    code.b("loop")

    # Render(localClient)
    code.label("Render")
    prologue()
    code(li(3, 0), li(4, 0), addi(5, 1, 0x40))
    code.b("XamInputGetState", link=True)
    code(lhz(6, 0x44, 1), andi_(6, 6, 0x1000))
    code.load32(10, 0)                     # patched: consts
    code(addi(31, 10, 0x20))               # r31 = white
    code.b("noA", cond=(12, 2))            # beq (A not held)
    code(addi(31, 10, 0x30))               # r31 = red
    code.label("noA")
    # VMX128: v70 = splat(12); v71 = float(v70); v72 = v71*v71; v73 = v72+v71; store at r1+0x80
    code(vx128_6a(0b1110111, 70, 0, 12))               # vspltisw128 v70, 12
    code(vx128_6a(0b0101011, 71, 70, 0))               # vcsxwfp128 v71, v70, 0
    code(vx128_5(0b0010, 72, 71, 71))                  # vmulfp128 v72, v71, v71
    code(vx128_5(0b0000, 73, 72, 71))                  # vaddfp128 v73, v72, v71
    code(addi(9, 1, 0x80), li(8, 0))
    code(vx128_ldst(0b0011100, 73, 8, 9))              # stvx128 v73, r0(=0), r9
    # stretch pic
    code(lfs(1, 0x00, 10), lfs(2, 0x00, 10), lfs(3, 0x04, 10), lfs(4, 0x08, 10))
    code(lfs(5, 0x0C, 10), lfs(6, 0x0C, 10), lfs(7, 0x10, 10), lfs(8, 0x10, 10))
    code(stw(31, 0x54, 1), li(9, 0), stw(9, 0x5C, 1))     # slots 8/9 (color, material) on the stack
    code.load32(11, DRAWPIC)
    code(MTCTR11, BCTRL)
    # text
    code.load32(10, 0)                     # patched: consts (r10 is volatile)
    code(addi(3, 10, 0x40), lis(4, 0x7FFF), ori(4, 4, 0xFFFF), li(5, 0))
    code(lfs(1, 0x80, 1), lfs(2, 0x14, 10), lfs(3, 0x10, 10), lfs(4, 0x10, 10), lfs(5, 0x0C, 10))
    code(stw(31, 0x54, 1), li(7, 0), stw(7, 0x5C, 1))     # slots 8/9 (color, style) on the stack
    code.load32(11, DRAWTEXT)
    code(MTCTR11, BCTRL)
    epilogue()

    labels = dict(thunks)
    blob = code.resolve(labels)
    words = list(struct.unpack(">%dI" % (len(blob) // 4), blob))
    lab = code.labels
    consts = BASE + 0x2000

    def patch_load(after_label_word_index_pairs):
        pass

    # patch the placeholder load32s in order of appearance
    targets = [lab["MenuThread"], 0x3D600000 | (lab["Render"] >> 16), 0x616B0000 | (lab["Render"] & 0xFFFF),
               consts, consts]
    k = 0
    i = 0
    while i < len(words) - 1 and k < len(targets):
        w0, w1 = words[i], words[i + 1]
        if (w0 >> 26) == 15 and (w0 & 0xFFFF) == 0 and (w1 >> 26) == 24 and (w1 & 0xFFFF) == 0 \
                and ((w0 >> 21) & 31) in (7, 6, 10) and ((w0 >> 21) & 31) == ((w1 >> 21) & 31):
            words[i] = (w0 & 0xFFFF0000) | (targets[k] >> 16)
            words[i + 1] = (w1 & 0xFFFF0000) | (targets[k] & 0xFFFF)
            k += 1
            i += 2
            continue
        i += 1
    assert k == len(targets), k
    code_bytes = b"".join(struct.pack(">I", w) for w in words)

    image = bytearray(0x4000)
    image[0x1000:0x1000 + len(code_bytes)] = code_bytes
    c = struct.pack(">6f", 100.0, 300.0, 200.0, 0.0, 1.0, 140.0) + bytes(8)
    c += struct.pack(">4f", 1.0, 1.0, 1.0, 1.0) + struct.pack(">4f", 1.0, 0.0, 0.0, 1.0)
    c += b"GugaView 360\0"
    image[0x2000:0x2000 + len(c)] = c
    # import records: var slot then thunk (16 bytes) per import
    libs = ["xboxkrnl.exe", "xam.xex"]
    recs = {lib: [] for lib in libs}
    for i, (lib, o, _n) in enumerate(imports):
        var = thunk_base + 0x20 * i
        th = var + 4
        li_ = libs.index(lib)
        struct.pack_into(">I", image, var - BASE, (0 << 24) | (li_ << 16) | o)
        struct.pack_into(">I", image, th - BASE, (1 << 24) | (li_ << 16) | o)
        recs[lib] += [var, th]
    strtab = b"".join(n.encode() + b"\0" for n in libs)
    strtab += bytes((-len(strtab)) % 4)
    blobs = b""
    for li_, lib in enumerate(libs):
        r = recs[lib]
        blobs += struct.pack(">I", 0x28 + 4 * len(r)) + bytes(20) + struct.pack(">IIIHH", 0, 0x20000000, 0x20000000,
                                                                              li_, len(r))
        blobs += b"".join(struct.pack(">I", x) for x in r)
    imp = struct.pack(">II", len(strtab), len(libs)) + strtab + blobs
    imp = struct.pack(">I", 4 + len(imp)) + imp
    pe_name = b"synth_bo2.dll\0\0\0"
    pe_blob = struct.pack(">I", 4 + len(pe_name)) + pe_name
    ffi = struct.pack(">IHH", 8, 0, 0)
    count = 5
    off = 0x18 + 8 * count
    sec_off = off
    sec = bytearray(0x184)
    struct.pack_into(">I", sec, 0, 0x184)
    struct.pack_into(">I", sec, 4, len(image))
    struct.pack_into(">I", sec, 0x110, BASE)
    off += len(sec)
    entries = [struct.pack(">II", 0x00010100, lab["DllMain"]), struct.pack(">II", 0x00010201, BASE)]
    body = bytes(sec)
    for key, blob in ((0x000003FF, ffi), (0x000103FF, imp), (0x000183FF, pe_blob)):
        entries.append(struct.pack(">II", key, off))
        body += blob
        off += len(blob)
    header_size = (off + 0xFFF) & ~0xFFF
    head = b"XEX2" + struct.pack(">IIIII", 0x8, header_size, 0, sec_off, count) + b"".join(entries) + body
    head += bytes(header_size - len(head))
    return head + bytes(image), lab


if __name__ == "__main__":
    import sys
    data, lab = build()
    open(sys.argv[1] if len(sys.argv) > 1 else "synth_bo2.xex", "wb").write(data)
    print({k: hex(v) for k, v in lab.items()})
