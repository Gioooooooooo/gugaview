"""Xbox 360 XEX2 loader: headers, image extraction, PE sections, import libraries.

GugaView ships no Microsoft keys. Unencrypted files load directly (no, basic or LZX compression - LZX is a plain
compression format, see lzx.py); encrypted files are unpacked first by the user's own xextool (xextool_path in the config or
GUGAVIEW_XEXTOOL), the same way .sprx files go through the user's scetool.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass, field

from .self import cache_dir

XEX2_MAGIC = b"XEX2"

H_RESOURCE_INFO = 0x000002FF
H_FILE_FORMAT_INFO = 0x000003FF
H_BASE_REFERENCE = 0x00000405
H_ORIGINAL_BASE_ADDRESS = 0x00010001
H_ENTRY_POINT = 0x00010100
H_IMAGE_BASE_ADDRESS = 0x00010201
H_IMPORT_LIBRARIES = 0x000103FF
H_ORIGINAL_PE_NAME = 0x000183FF
H_TLS_INFO = 0x00020104
H_DEFAULT_STACK_SIZE = 0x00020200
H_SYSTEM_FLAGS = 0x00030000
H_EXECUTION_INFO = 0x00040006

MODULE_FLAG_TITLE = 0x01
MODULE_FLAG_DLL = 0x08

ENC_NAMES = {0: "none", 1: "normal (AES)"}
CMP_NAMES = {0: "none", 1: "basic", 2: "normal (LZX)", 3: "delta"}


class XexError(Exception):
    pass


@dataclass
class XexImport:
    library: str          # "xboxkrnl.exe", "xam.xex", ...
    ordinal: int
    record: int           # address of the record in the image
    kind: str             # "var" (slot that receives the export address) or "thunk" (16-byte call stub)
    name: str = ""
    resolved: bool = False


@dataclass
class PESection:
    name: str
    va: int
    size: int
    flags: int

    @property
    def executable(self):
        return bool(self.flags & (0x20 | 0x20000000))


@dataclass
class XexImage:
    path: str
    name: str                                  # original PE name ("bo2.exe") or the file name
    module_flags: int
    base: int
    entry: int
    image_size: int
    data: bytes                                # memory image (PE headers at offset 0)
    header: bytes                              # raw XEX header (for RtlImageXexHeaderField / LDR entries)
    headers: dict = field(default_factory=dict)        # key -> (value, offset or None)
    encryption: int = 0
    compression: int = 0
    title_id: int = 0
    media_id: int = 0
    version: int = 0
    stack_size: int = 0
    tls: tuple = (0, 0, 0, 0)                  # slot count, raw data address, data size, raw data size
    libraries: list = field(default_factory=list)      # (name, version, min_version)
    imports: list = field(default_factory=list)
    sections: list = field(default_factory=list)
    export_table: int = 0
    warnings: list = field(default_factory=list)

    @property
    def end(self):
        return self.base + self.image_size

    def contains(self, addr):
        return self.base <= addr < self.end

    def image_addr(self, addr):
        """Runtime address -> image offset (IDA loads XEX images at their base, so this is addr - base)."""
        return addr - self.base if self.contains(addr) else None

    @property
    def is_dll(self):
        return bool(self.module_flags & MODULE_FLAG_DLL)

    @property
    def text_ranges(self):
        out = [(self.base + s.va, self.base + s.va + s.size) for s in self.sections if s.executable and s.size]
        return out or [(self.base, self.end)]

    def header_field(self, key):
        """Like RtlImageXexHeaderField: the inline value for small keys, else the offset into self.header."""
        e = self.headers.get(key)
        return None if e is None else e


def is_xex(data):
    return data[:4] == XEX2_MAGIC


def _u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def _u16(b, o):
    return struct.unpack_from(">H", b, o)[0]


def parse_header(data):
    if not is_xex(data):
        raise XexError("not an XEX2 file")
    module_flags, header_size, _res, sec_off, count = struct.unpack_from(">5I", data, 4)
    headers = {}
    for i in range(count):
        key, val = struct.unpack_from(">II", data, 0x18 + 8 * i)
        headers[key] = val
    return module_flags, header_size, sec_off, headers


def find_xextool(configured=None):
    for cand in (configured, os.environ.get("GUGAVIEW_XEXTOOL"), shutil.which("xextool"),
                 shutil.which("xextool.exe"), shutil.which("XexTool.exe")):
        if cand and os.path.exists(cand):
            return cand
    return None


def unpack_with_xextool(data, tool, name="input.xex"):
    """Run `xextool -e u -c u -o out in` (unencrypted, uncompressed). Cached by content hash."""
    h = hashlib.sha1(data).hexdigest()
    cached = os.path.join(cache_dir(), h + ".xex")
    if os.path.exists(cached):
        return open(cached, "rb").read()
    tool_dir = os.path.dirname(os.path.abspath(tool))
    tag = h[:12]
    src = os.path.join(cache_dir(), f"gv_in_{tag}.xex")
    dst = os.path.join(cache_dir(), f"gv_out_{tag}.xex")
    try:
        with open(src, "wb") as f:
            f.write(data)
        attempts = [[os.path.abspath(tool), "-e", "u", "-c", "u", "-o", dst, src],
                    [os.path.abspath(tool), "-c", "u", "-e", "u", "-o", dst, src]]
        log = ""
        for cmd in attempts:
            try:
                p = subprocess.run(cmd, cwd=tool_dir, capture_output=True, text=True, timeout=90)
                log += (p.stdout or "") + (p.stderr or "")
            except (OSError, subprocess.TimeoutExpired) as e:
                raise XexError(f"xextool failed to run ({tool}): {e}") from None
            if os.path.exists(dst) and os.path.getsize(dst) > 0:
                break
        if not os.path.exists(dst) or os.path.getsize(dst) == 0:
            raise XexError(f"xextool could not unpack {name}:\n" + log[-800:])
        out = open(dst, "rb").read()
    finally:
        for x in (src, dst):
            try:
                os.remove(x)
            except OSError:
                pass
    if not is_xex(out):
        raise XexError("xextool output is not an XEX2 file")
    _f, _hs, _so, hdrs = parse_header(out)
    ff = hdrs.get(H_FILE_FORMAT_INFO)
    if ff is not None:
        enc, cmp_ = struct.unpack_from(">HH", out, ff + 4)
        if enc != 0 or cmp_ not in (0, 1):
            raise XexError(f"xextool output is still packed (encryption {enc}, compression {cmp_})")
    open(cached, "wb").write(out)
    return out


def _extract_image(data, header_size, ff_off, image_size, name):
    if ff_off is None:
        return data[header_size:header_size + image_size], 0, 0
    info_size, enc, cmp_ = struct.unpack_from(">IHH", data, ff_off)
    if enc == 0 and cmp_ == 2:                     # unencrypted LZX: no keys needed
        from .lzx import LzxError, xex_normal_image
        try:
            return xex_normal_image(data, header_size, ff_off, image_size), enc, cmp_
        except (LzxError, IndexError, struct.error) as e:
            raise XexError(f"{name}: LZX decompression failed ({e})") from None
    if enc != 0 or cmp_ not in (0, 1):
        raise XexError(f"{name} is packed (encryption: {ENC_NAMES.get(enc, enc)}, compression: "
                       f"{CMP_NAMES.get(cmp_, cmp_)})")
    if cmp_ == 0:
        img = data[header_size:header_size + image_size]
    else:
        out = bytearray()
        p = header_size
        for i in range((info_size - 8) // 8):
            dsz, zsz = struct.unpack_from(">II", data, ff_off + 8 + 8 * i)
            out += data[p:p + dsz]
            out += bytes(zsz)
            p += dsz
        img = bytes(out)
    if len(img) < image_size:
        img += bytes(image_size - len(img))
    return img[:image_size], enc, cmp_


def _pe_sections(img):
    out = []
    if img[:2] != b"MZ" or len(img) < 0x40:
        return out
    pe = struct.unpack_from("<I", img, 0x3C)[0]
    if img[pe:pe + 4] != b"PE\0\0":
        return out
    nsec = struct.unpack_from("<H", img, pe + 6)[0]
    opt_size = struct.unpack_from("<H", img, pe + 20)[0]
    p = pe + 24 + opt_size
    if nsec > 96 or p + 40 * nsec > len(img):
        return []
    for i in range(nsec):
        raw = img[p:p + 8].rstrip(b"\0")
        vsize, va, rsize, _rptr = struct.unpack_from("<IIII", img, p + 8)
        flags = struct.unpack_from("<I", img, p + 36)[0]
        if not raw or any(c < 0x20 or c > 0x7E for c in raw) or va >= len(img) + 0x10000:
            return []                    # scrubbed / junk section table (some plugins wipe their PE headers)
        size = max(vsize, rsize)
        if va + size > len(img):         # bss tail past the image (titles' .data): clamp to the image
            size = max(0, len(img) - va)
        out.append(PESection(raw.decode("ascii"), va, size, flags))
        p += 40
    return out


def load_xex(path, data=None, xextool=None):
    """Parse an XEX2 file into an XexImage (image bytes ready to copy to `base`)."""
    if data is None:
        data = open(path, "rb").read()
    name = os.path.basename(path)
    module_flags, header_size, sec_off, headers = parse_header(data)
    ff = headers.get(H_FILE_FORMAT_INFO)
    if ff is not None:
        enc, cmp_ = struct.unpack_from(">HH", data, ff + 4)
        if enc != 0 or cmp_ not in (0, 1, 2):
            tool = find_xextool(xextool)
            if not tool:
                raise XexError(f"{name} is encrypted/compressed (encryption: {ENC_NAMES.get(enc, enc)}, compression: "
                               f"{CMP_NAMES.get(cmp_, cmp_)}). Point GugaView at your xextool (xextool_path in "
                               f"gugaview.json or GUGAVIEW_XEXTOOL), or load a file unpacked with "
                               f"'xextool -e u -c u -o out.xex in.xex'")
            data = unpack_with_xextool(data, tool, name)
            module_flags, header_size, sec_off, headers = parse_header(data)
            ff = headers.get(H_FILE_FORMAT_INFO)
    image_size = _u32(data, sec_off + 4)
    load_addr = _u32(data, sec_off + 0x110)
    export_table = _u32(data, sec_off + 0x160)
    base = headers.get(H_IMAGE_BASE_ADDRESS, load_addr) or load_addr
    img, enc, cmp_ = _extract_image(data, header_size, ff, image_size, name)
    x = XexImage(path=os.path.abspath(path), name=name, module_flags=module_flags, base=base,
                 entry=headers.get(H_ENTRY_POINT, 0), image_size=image_size, data=img,
                 header=bytes(data[:header_size]), headers=headers, encryption=enc, compression=cmp_,
                 export_table=export_table)
    if H_ORIGINAL_PE_NAME in headers:
        o = headers[H_ORIGINAL_PE_NAME]
        n = _u32(data, o)
        x.name = data[o + 4:o + n].split(b"\0")[0].decode("latin1", "replace") or name
    if H_EXECUTION_INFO in headers:
        o = headers[H_EXECUTION_INFO]
        x.media_id, x.version = _u32(data, o), _u32(data, o + 4)
        x.title_id = _u32(data, o + 12)
    if H_DEFAULT_STACK_SIZE in headers:
        x.stack_size = headers[H_DEFAULT_STACK_SIZE]
    if H_TLS_INFO in headers:
        o = headers[H_TLS_INFO]
        x.tls = struct.unpack_from(">4I", data, o)
    x.sections = _pe_sections(img)
    if H_IMPORT_LIBRARIES in headers:
        _parse_imports(x, data, headers[H_IMPORT_LIBRARIES])
    return x


def _parse_imports(x, data, off):
    _size, str_size, _count = struct.unpack_from(">III", data, off)
    names = [s.decode("latin1") for s in data[off + 12:off + 12 + str_size].split(b"\0") if s]
    p = off + 12 + str_size
    end = off + _size
    while p + 0x28 <= end:
        lsize = _u32(data, p)
        if lsize == 0:
            break
        version, vmin = _u32(data, p + 0x1C), _u32(data, p + 0x20)
        name_index, count = _u16(data, p + 0x24), _u16(data, p + 0x26)
        lib = names[name_index] if name_index < len(names) else f"lib{name_index}"
        x.libraries.append((lib, version, vmin))
        for i in range(count):
            rec = _u32(data, p + 0x28 + 4 * i)
            off_img = rec - x.base
            if not (0 <= off_img < len(x.data) - 3):
                x.warnings.append(f"import record {rec:#x} outside the image")
                continue
            val = _u32(x.data, off_img)
            kind = "thunk" if (val >> 24) == 1 else "var"
            x.imports.append(XexImport(lib, val & 0xFFFF, rec, kind))
        p += lsize


def describe(x: XexImage):
    lines = [f"{x.name}: XEX2 {'DLL' if x.is_dll else 'title'} module, base {x.base:#x}, entry {x.entry:#x}, "
             f"size {x.image_size:#x}, encryption {ENC_NAMES.get(x.encryption)}, compression {CMP_NAMES.get(x.compression)}"]
    if x.title_id:
        lines.append(f"  title id {x.title_id:08X}, version {x.version:#x}")
    for s in x.sections:
        lines.append(f"  section {s.name:8} {x.base + s.va:#010x} size {s.size:#x} flags {s.flags:#x}")
    for lib, ver, _m in x.libraries:
        n = sum(1 for i in x.imports if i.library == lib)
        lines.append(f"  imports {lib} v{ver:#x}: {n} records")
    return "\n".join(lines)
