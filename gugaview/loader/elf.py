"""Main executable (EBOOT.elf, decrypted) loader."""
import struct
from dataclasses import dataclass, field

PT_LOAD = 1
PF_X = 1


@dataclass
class Segment:
    vaddr: int
    memsz: int
    filesz: int
    offset: int
    flags: int

    @property
    def end(self):
        return self.vaddr + self.memsz

    @property
    def executable(self):
        return bool(self.flags & PF_X)


@dataclass
class Executable:
    path: str
    entry: int
    segments: list = field(default_factory=list)

    @property
    def text_ranges(self):
        return [(s.vaddr, s.end) for s in self.segments if s.executable]

    @property
    def end(self):
        return max(s.end for s in self.segments)

    @property
    def start(self):
        return min(s.vaddr for s in self.segments)


def parse_segments(data):
    if data[:4] != b"\x7fELF":
        raise ValueError("not an ELF file (is it still encrypted?)")
    phoff = struct.unpack_from(">Q", data, 0x20)[0]
    phnum = struct.unpack_from(">H", data, 0x38)[0]
    out = []
    for i in range(phnum):
        o = phoff + i * 0x38
        p_type, flags, off, va, pa, fsz, msz, _al = struct.unpack_from(">IIQQQQQQ", data, o)
        out.append((p_type, flags, off, va, pa, fsz, msz))
    return out


def load_executable(mem, path, data=None):
    """Map every non-empty LOAD segment (BSS zeroed) and the gaps between them, so caves in gaps are writable."""
    data = data if data is not None else open(path, "rb").read()
    entry = struct.unpack_from(">Q", data, 0x18)[0]
    exe = Executable(path, entry)
    for p_type, flags, off, va, pa, fsz, msz in parse_segments(data):
        if p_type != PT_LOAD or msz == 0:
            continue
        exe.segments.append(Segment(va, msz, fsz, off, flags))
    exe.segments.sort(key=lambda s: s.vaddr)
    prev_end = None
    for s in exe.segments:
        if prev_end is not None and s.vaddr > prev_end:
            mem.map(prev_end, s.vaddr - prev_end, "eboot gap", "rw")
        mem.map(s.vaddr, (s.memsz + 0xFFF) & ~0xFFF, "eboot " + ("text" if s.executable else "data"),
                "rx" if s.executable else "rw")
        if s.filesz:
            mem.write(s.vaddr, data[s.offset:s.offset + s.filesz])
        prev_end = s.vaddr + ((s.memsz + 0xFFF) & ~0xFFF)
    return exe
