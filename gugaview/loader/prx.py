"""Generic PS3 PRX loader (decrypted ELF type 0xFFA4): segments, relocations, module info, exports, imports."""
import struct
from dataclasses import dataclass, field

from .elf import parse_segments

PT_LOAD = 1
PT_PRX_RELOC = 0x700000A4
ET_PRX = 0xFFA4

NID_MODULE_START = 0xBC9A0086
NID_MODULE_STOP = 0xAB779874
NID_MODULE_INFO = 0xD7F43016

R_NAMES = {1: "ADDR32", 4: "ADDR16_LO", 5: "ADDR16_HI", 6: "ADDR16_HA", 10: "REL24", 11: "REL14",
           38: "ADDR64", 57: "ADDR16_LO_DS"}


@dataclass
class Import:
    library: str
    nid: int
    slot: int            # address of the u32 stub-table slot that receives the target OPD address
    name: str = ""
    resolved: bool = False


@dataclass
class Module:
    path: str
    name: str
    base: int
    size: int
    toc: int
    segments: list = field(default_factory=list)       # (addr, memsz, filesz, executable)
    exports: dict = field(default_factory=dict)         # (library or "", nid) -> address
    imports: list = field(default_factory=list)
    module_start: int = 0      # OPD address (0 if missing)
    module_stop: int = 0
    attributes: int = 0
    version: tuple = (0, 0)
    reloc_counts: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    @property
    def end(self):
        return self.base + self.size

    def contains(self, addr):
        return self.base <= addr < self.end

    def image_addr(self, addr):
        """Runtime address -> PRX image address (base 0), the layout IDA/Ghidra/function lists use."""
        return addr - self.base if self.contains(addr) else None

    @property
    def text_range(self):
        for a, msz, _fsz, ex in self.segments:
            if ex:
                return a, a + msz
        return self.base, self.base


def is_prx(data):
    return data[:4] == b"\x7fELF" and struct.unpack_from(">H", data, 0x10)[0] == ET_PRX


def load_prx(mem, path, data, base, resolve_import):
    """Load a PRX at `base`. resolve_import(library, nid) -> OPD address (or 0) is called for every import."""
    if not is_prx(data):
        raise ValueError("not a decrypted PRX (ELF type 0xFFA4)")
    segs = parse_segments(data)
    loads = [s for s in segs if s[0] == PT_LOAD]
    if not loads:
        raise ValueError("PRX has no LOAD segments")
    top = max(va + msz for _t, _f, _o, va, _p, _fs, msz in loads)
    size = (top + 0xFFFF) & ~0xFFFF
    mem.map(base, size, "prx " + path.replace("\\", "/").split("/")[-1], "rwx")
    seglist = []
    for _t, flags, off, va, _pa, fsz, msz in loads:
        if fsz:
            mem.write(base + va, data[off:off + fsz])
        seglist.append((base + va, msz, fsz, bool(flags & 1)))

    # relocations
    counts = {}
    warnings = []
    for p_type, _f, off, _va, _pa, fsz, _msz in segs:
        if p_type != PT_PRX_RELOC:
            continue
        for i in range(fsz // 24):
            r_off, _unk, iv, ia, typ, ptr = struct.unpack_from(">QHBBIQ", data, off + i * 24)
            loc = base + loads[ia][3] + r_off
            target = (base + loads[iv][3] + ptr) if iv != 0xFF else ptr
            counts[typ] = counts.get(typ, 0) + 1
            if typ == 1:
                mem.w32(loc, target)
            elif typ == 4:
                mem.w16(loc, target & 0xFFFF)
            elif typ == 5:
                mem.w16(loc, (target >> 16) & 0xFFFF)
            elif typ == 6:
                mem.w16(loc, ((target + 0x8000) >> 16) & 0xFFFF)
            elif typ == 10:
                ins = mem.u32(loc)
                mem.w32(loc, (ins & ~0x03FFFFFC) | ((target - loc) & 0x03FFFFFC))
            elif typ == 11:
                ins = mem.u32(loc)
                mem.w32(loc, (ins & ~0xFFFC) | ((target - loc) & 0xFFFC))
            elif typ == 38:
                mem.w64(loc, target)
            elif typ == 57:
                mem.w16(loc, (mem.u16(loc) & 3) | (target & 0xFFFC))
            elif typ == 0:
                pass
            else:
                warnings.append(f"unsupported relocation type {typ} at {loc:#x}")

    # module info: p_paddr of the first LOAD is its file offset
    s0 = loads[0]
    mi = base + s0[4] - s0[2] + s0[3]
    attributes = mem.u16(mi)
    version = (mem.u8(mi + 2), mem.u8(mi + 3))
    name = mem.read(mi + 4, 28).split(b"\0", 1)[0].decode("latin1")
    toc, exp_s, exp_e, imp_s, imp_e = struct.unpack(">5I", mem.read(mi + 32, 20))
    # these fields are relocated in memory already when the PRX carries ADDR32 relocs for them; detect base 0 values
    def fix(a):
        return a + base if a < base else a
    toc, exp_s, exp_e, imp_s, imp_e = (fix(x) for x in (toc, exp_s, exp_e, imp_s, imp_e))
    mod = Module(path, name, base, size, toc, seglist, attributes=attributes, version=version,
                 reloc_counts={R_NAMES.get(k, k): v for k, v in counts.items()}, warnings=warnings)

    a = exp_s
    while a < exp_e:
        sz = mem.u8(a) or 0x1C
        nfunc, nvar = mem.u16(a + 6), mem.u16(a + 8)
        libname_p, nid_t, addr_t = struct.unpack(">III", mem.read(a + 0x10, 12))
        lib = mem.cstr(fix(libname_p)) if libname_p else ""
        for i in range(nfunc + nvar):
            n = mem.u32(fix(nid_t) + 4 * i)
            target = fix(mem.u32(fix(addr_t) + 4 * i))
            mod.exports[(lib, n)] = target
            if not lib:
                if n == NID_MODULE_START:
                    mod.module_start = target
                elif n == NID_MODULE_STOP:
                    mod.module_stop = target
        a += sz

    a = imp_s
    while a < imp_e:
        sz = mem.u8(a) or 0x2C
        nfunc, nvar = mem.u16(a + 6), mem.u16(a + 8)
        libname_p, fnid_t, fstub_t, vnid_t, vstub_t = struct.unpack(">5I", mem.read(a + 0x10, 20))
        lib = mem.cstr(fix(libname_p))
        for i in range(nfunc):
            n = mem.u32(fix(fnid_t) + 4 * i)
            slot = fix(fstub_t) + 4 * i
            imp = Import(lib, n, slot)
            opd = resolve_import(lib, n, imp)
            if opd:
                mem.w32(slot, opd)
                imp.resolved = True
            mod.imports.append(imp)
        for i in range(nvar):
            mod.warnings.append(f"variable import {lib}:{mem.u32(fix(vnid_t) + 4 * i):#010x} not supported")
        a += sz
    return mod
