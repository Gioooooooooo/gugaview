"""Paged 32-bit big-endian address space for the simulated Cell PPU.

Pages are 64 KiB bytearrays created by map(). Effective addresses are truncated to 32 bits.
Unmapped accesses raise MemoryFault. Writes that land on pages holding predecoded code notify the
CPU (code_write_cb) so it can drop stale instructions; optional on_write callbacks see every write.
"""
from __future__ import annotations

import struct

PAGE_BITS = 16
PAGE_SIZE = 1 << PAGE_BITS
PAGE_MASK = PAGE_SIZE - 1
A32 = 0xFFFFFFFF

_U16 = struct.Struct(">H")
_S16 = struct.Struct(">h")
_U32 = struct.Struct(">I")
_S32 = struct.Struct(">i")
_U64 = struct.Struct(">Q")
_F32 = struct.Struct(">f")
_F64 = struct.Struct(">d")


class MemoryFault(Exception):
    def __init__(self, addr, write=False, size=0):
        self.addr = addr & A32
        self.write = write
        self.size = size
        self.pc = None
        super().__init__(f"{'write' if write else 'read'} of unmapped memory at {self.addr:#010x}"
                         + (f" ({size} bytes)" if size else ""))


class Memory:
    def __init__(self):
        self.pages = {}            # page index -> bytearray(PAGE_SIZE)
        self._regions = []         # (start, end, name, perm), sorted by start
        self.code_pages = set()    # page indices that hold predecoded instructions (set by the CPU)
        self.code_write_cb = None  # callable(addr, size): called for writes to code pages
        self._on_write = []        # callables(addr, size): called for every write (guards, tracing)

    @property
    def on_write(self):
        return self._on_write

    @on_write.setter
    def on_write(self, cbs):
        self._on_write[:] = list(cbs)      # keep the list object: the CPU's store fast path holds it

    # ------------------------------------------------------------------ mapping
    def map(self, addr, size, name="", perm="rwx"):
        """Map [addr, addr+size) (rounded out to pages for storage; the region keeps exact bounds)."""
        addr &= A32
        if size <= 0:
            raise ValueError("map size must be positive")
        end = addr + size
        if end > 1 << 32:
            raise ValueError(f"region {name!r} runs past 4 GiB")
        for p in range(addr >> PAGE_BITS, ((end - 1) >> PAGE_BITS) + 1):
            if p not in self.pages:
                self.pages[p] = bytearray(PAGE_SIZE)
        self._regions.append((addr, end, name, perm))
        self._regions.sort()
        return addr

    def unmap(self, addr, size=None):
        """Remove the region starting at addr; pages no other region uses are freed."""
        addr &= A32
        keep = [r for r in self._regions if r[0] != addr]
        gone = [r for r in self._regions if r[0] == addr]
        self._regions = keep
        for s, e, _n, _p in gone:
            for p in range(s >> PAGE_BITS, ((e - 1) >> PAGE_BITS) + 1):
                ps, pe = p << PAGE_BITS, (p + 1) << PAGE_BITS
                if not any(rs < pe and re_ > ps for rs, re_, _a, _b in keep):
                    self.pages.pop(p, None)
                    self.code_pages.discard(p)

    def regions(self):
        return list(self._regions)

    def region_at(self, addr):
        addr &= A32
        for r in self._regions:
            if r[0] <= addr < r[1]:
                return r
        return None

    def is_mapped(self, addr, size=1):
        addr &= A32
        pages = self.pages
        for p in range(addr >> PAGE_BITS, ((addr + max(size, 1) - 1) >> PAGE_BITS) + 1):
            if p not in pages:
                return False
        return True

    def find_free(self, size, start=0x40000000, end=0xD0000000, align=PAGE_SIZE):
        """Lowest page-aligned free gap of `size` bytes in [start, end)."""
        a = (start + align - 1) & ~(align - 1)
        while a + size <= end:
            clash = None
            for s, e, _n, _p in self._regions:
                if s < a + size and e > a:
                    clash = e
                    break
            if clash is None:
                return a
            a = (clash + align - 1) & ~(align - 1)
        raise MemoryError("no free address range")

    # ------------------------------------------------------------------ raw access
    def read(self, addr, n):
        addr &= A32
        pi, off = addr >> PAGE_BITS, addr & PAGE_MASK
        if off + n <= PAGE_SIZE:
            p = self.pages.get(pi)
            if p is None:
                raise MemoryFault(addr, False, n)
            return bytes(p[off:off + n])
        out = bytearray()
        while n > 0:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is None:
                raise MemoryFault(addr, False, n)
            off = addr & PAGE_MASK
            k = min(n, PAGE_SIZE - off)
            out += p[off:off + k]
            addr = (addr + k) & A32
            n -= k
        return bytes(out)

    def write(self, addr, data):
        addr &= A32
        n = len(data)
        if n == 0:
            return
        start = addr
        pi, off = addr >> PAGE_BITS, addr & PAGE_MASK
        if off + n <= PAGE_SIZE:
            p = self.pages.get(pi)
            if p is None:
                raise MemoryFault(addr, True, n)
            p[off:off + n] = data
        else:
            # check every page first so a faulting write changes nothing
            a, left = addr, n
            while left > 0:
                if (a >> PAGE_BITS) not in self.pages:
                    raise MemoryFault(a, True, n)
                k = min(left, PAGE_SIZE - (a & PAGE_MASK))
                a = (a + k) & A32
                left -= k
            mv = memoryview(bytes(data))
            pos = 0
            while pos < n:
                p = self.pages[addr >> PAGE_BITS]
                off = addr & PAGE_MASK
                k = min(n - pos, PAGE_SIZE - off)
                p[off:off + k] = mv[pos:pos + k]
                addr = (addr + k) & A32
                pos += k
        self._notify(start, n)

    def _notify(self, addr, n):
        cp = self.code_pages
        if cp:
            last = (addr + n - 1) & A32
            if (addr >> PAGE_BITS) in cp or (last >> PAGE_BITS) in cp:
                cb = self.code_write_cb
                if cb is not None:
                    cb(addr, n)
        if self._on_write:
            for cb in list(self._on_write):
                cb(addr, n)

    def fill(self, addr, value, n):
        self.write(addr, bytes([value & 0xFF]) * n)

    # ------------------------------------------------------------------ typed reads
    def _rd(self, st, addr, n):
        addr &= A32
        off = addr & PAGE_MASK
        if off <= PAGE_SIZE - n:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is not None:
                return st.unpack_from(p, off)[0]
            raise MemoryFault(addr, False, n)
        return st.unpack(self.read(addr, n))[0]

    def u8(self, addr):
        addr &= A32
        p = self.pages.get(addr >> PAGE_BITS)
        if p is None:
            raise MemoryFault(addr, False, 1)
        return p[addr & PAGE_MASK]

    def s8(self, addr):
        v = self.u8(addr)
        return v - 0x100 if v & 0x80 else v

    def u16(self, addr):
        return self._rd(_U16, addr, 2)

    def s16(self, addr):
        return self._rd(_S16, addr, 2)

    def u32(self, addr):
        addr &= A32
        off = addr & PAGE_MASK
        if off <= PAGE_SIZE - 4:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is not None:
                return _U32.unpack_from(p, off)[0]
            raise MemoryFault(addr, False, 4)
        return _U32.unpack(self.read(addr, 4))[0]

    def s32(self, addr):
        return self._rd(_S32, addr, 4)

    def u64(self, addr):
        return self._rd(_U64, addr, 8)

    def f32(self, addr):
        return self._rd(_F32, addr, 4)

    def f64(self, addr):
        return self._rd(_F64, addr, 8)

    def cstr(self, addr, maxlen=4096):
        addr &= A32
        out = bytearray()
        while len(out) < maxlen:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is None:
                if out or maxlen == 0:
                    break
                raise MemoryFault(addr, False, 1)
            off = addr & PAGE_MASK
            k = min(PAGE_SIZE - off, maxlen - len(out))
            chunk = p[off:off + k]
            z = chunk.find(0)
            if z >= 0:
                out += chunk[:z]
                break
            out += chunk
            addr = (addr + k) & A32
        return out.decode("latin-1")

    # ------------------------------------------------------------------ typed writes
    def _wr(self, st, addr, n, v):
        addr &= A32
        off = addr & PAGE_MASK
        if off <= PAGE_SIZE - n:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is None:
                raise MemoryFault(addr, True, n)
            st.pack_into(p, off, v)
            if self.code_pages or self._on_write:
                self._notify(addr, n)
        else:
            self.write(addr, st.pack(v))

    def w8(self, addr, v):
        addr &= A32
        p = self.pages.get(addr >> PAGE_BITS)
        if p is None:
            raise MemoryFault(addr, True, 1)
        p[addr & PAGE_MASK] = v & 0xFF
        if self.code_pages or self._on_write:
            self._notify(addr, 1)

    def w16(self, addr, v):
        self._wr(_U16, addr, 2, v & 0xFFFF)

    def w32(self, addr, v):
        addr &= A32
        off = addr & PAGE_MASK
        if off <= PAGE_SIZE - 4:
            p = self.pages.get(addr >> PAGE_BITS)
            if p is None:
                raise MemoryFault(addr, True, 4)
            _U32.pack_into(p, off, v & 0xFFFFFFFF)
            if self.code_pages or self._on_write:
                self._notify(addr, 4)
        else:
            self.write(addr, _U32.pack(v & 0xFFFFFFFF))

    def w64(self, addr, v):
        self._wr(_U64, addr, 8, v & 0xFFFFFFFFFFFFFFFF)

    def wf32(self, addr, v):
        try:
            b = _F32.pack(v)
        except OverflowError:
            b = _F32.pack(float("inf") if v > 0 else float("-inf"))
        self.write(addr, b)

    def wf64(self, addr, v):
        self._wr(_F64, addr, 8, v)

    def wcstr(self, addr, s, encoding="latin-1"):
        b = s.encode(encoding) if isinstance(s, str) else bytes(s)
        self.write(addr, b + b"\0")
