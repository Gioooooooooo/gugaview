"""LZX decompression (the "normal" compression of XEX2 images), after libmspack's lzxd.

Only the algorithm lives here: no keys are involved. Encrypted XEX files still need the user's xextool.
"""
from __future__ import annotations

import struct

NUM_CHARS = 256
NUM_PRIMARY_LENGTHS = 7
NUM_SECONDARY_LENGTHS = 249
MIN_MATCH = 2
FRAME_SIZE = 32768
POSITION_SLOTS = {15: 30, 16: 32, 17: 34, 18: 36, 19: 38, 20: 42, 21: 50}

EXTRA_BITS = []
_j = 0
for _i in range(0, 52, 2):
    EXTRA_BITS += [_j, _j]
    if _i != 0 and _j < 17:
        _j += 1
POSITION_BASE = []
_j = 0
for _i in range(51):
    POSITION_BASE.append(_j)
    _j += 1 << EXTRA_BITS[_i]


class LzxError(Exception):
    pass


class _Bits:
    __slots__ = ("data", "pos", "buf", "left", "n")

    def __init__(self, data):
        self.data, self.pos, self.buf, self.left, self.n = data, 0, 0, 0, len(data)

    def ensure(self, k):
        while self.left < k:
            d, p = self.data, self.pos
            if p + 1 < self.n:
                w = d[p] | (d[p + 1] << 8)
            elif p < self.n:
                w = d[p]
            else:
                w = 0
            self.pos = p + 2
            self.buf = (self.buf << 16) | w
            self.left += 16

    def peek(self, k):
        self.ensure(k)
        return (self.buf >> (self.left - k)) & ((1 << k) - 1)

    def remove(self, k):
        self.left -= k
        self.buf &= (1 << self.left) - 1

    def read(self, k):
        if k == 0:
            return 0
        v = self.peek(k)
        self.remove(k)
        return v

    def align16(self):
        """Drop bits up to the next 16-bit boundary of the input."""
        if self.left & 15:
            self.remove(self.left & 15)

    def reset_to_bytes(self):
        """For uncompressed blocks: discard the bit buffer (as lzxd does); byte reads continue from the input."""
        self.buf, self.left = 0, 0

    def read_bytes(self, k):
        out = self.data[self.pos:self.pos + k]
        self.pos += k
        return out


class _Huff:
    """Canonical Huffman table with a direct 2^maxlen lookup (maxlen <= 16)."""

    def __init__(self, lens):
        maxlen = max(lens) if lens else 0
        self.maxlen = maxlen
        if maxlen == 0:
            self.table = None
            return
        size = 1 << maxlen
        table = [None] * size
        code = 0
        for ln in range(1, maxlen + 1):
            for sym, l_ in enumerate(lens):
                if l_ == ln:
                    span = 1 << (maxlen - ln)
                    start = code << (maxlen - ln)
                    if start + span > size:
                        raise LzxError("over-subscribed Huffman table")
                    entry = (sym, ln)
                    for i in range(start, start + span):
                        table[i] = entry
                    code += 1
            code <<= 1
        self.table = table

    def decode(self, bits):
        if self.table is None:
            raise LzxError("empty Huffman table used")
        e = self.table[bits.peek(self.maxlen)]
        if e is None:
            raise LzxError("bad Huffman code")
        bits.remove(e[1])
        return e[0]


def _read_lengths(bits, lens, first, last):
    pre = _Huff([bits.read(4) for _ in range(20)])
    x = first
    while x < last:
        z = pre.decode(bits)
        if z == 17:
            y = bits.read(4) + 4
            for _ in range(y):
                lens[x] = 0
                x += 1
        elif z == 18:
            y = bits.read(5) + 20
            for _ in range(y):
                lens[x] = 0
                x += 1
        elif z == 19:
            y = bits.read(1) + 4
            z = pre.decode(bits)
            z = lens[x] - z
            if z < 0:
                z += 17
            for _ in range(y):
                lens[x] = z
                x += 1
        else:
            z = lens[x] - z
            if z < 0:
                z += 17
            lens[x] = z
            x += 1


def decompress(data, out_len, window_size):
    window_bits = window_size.bit_length() - 1
    if window_bits not in POSITION_SLOTS:
        raise LzxError(f"unsupported LZX window size {window_size:#x}")
    num_offsets = POSITION_SLOTS[window_bits] << 3
    main_lens = [0] * (NUM_CHARS + 50 * 8)
    len_lens = [0] * NUM_SECONDARY_LENGTHS
    bits = _Bits(data)
    out = bytearray()
    R0 = R1 = R2 = 1
    block_type = 0
    block_remaining = 0
    block_length = 0
    main = length = aligned = None
    intel_filesize = 0
    header_read = False
    while len(out) < out_len:
        frame_size = min(FRAME_SIZE, out_len - len(out))
        frame_start = len(out)
        if not header_read:
            if bits.read(1):
                intel_filesize = (bits.read(16) << 16) | bits.read(16)
            header_read = True
        todo = frame_size
        while todo > 0:
            if block_remaining == 0:
                if block_type == 3:
                    if block_length & 1:
                        bits.pos += 1
                    bits.buf, bits.left = 0, 0
                block_type = bits.read(3)
                block_remaining = block_length = (bits.read(16) << 8) | bits.read(8)
                if block_type == 2:                       # aligned
                    aligned = _Huff([bits.read(3) for _ in range(8)])
                if block_type in (1, 2):                  # verbatim / aligned
                    _read_lengths(bits, main_lens, 0, 256)
                    _read_lengths(bits, main_lens, 256, NUM_CHARS + num_offsets)
                    main = _Huff(main_lens[:NUM_CHARS + num_offsets])
                    _read_lengths(bits, len_lens, 0, NUM_SECONDARY_LENGTHS)
                    length = _Huff(len_lens) if any(len_lens) else None
                elif block_type == 3:                     # uncompressed
                    if bits.left == 0:
                        bits.ensure(16)
                    bits.reset_to_bytes()
                    r = bits.read_bytes(12)
                    R0, R1, R2 = struct.unpack("<III", r)
                else:
                    raise LzxError(f"bad LZX block type {block_type}")
            this_run = min(block_remaining, todo)
            todo -= this_run
            block_remaining -= this_run
            if block_type == 3:
                out += bits.read_bytes(this_run)
                continue
            while this_run > 0:
                sym = main.decode(bits)
                if sym < NUM_CHARS:
                    out.append(sym)
                    this_run -= 1
                    continue
                sym -= NUM_CHARS
                mlen = sym & NUM_PRIMARY_LENGTHS
                if mlen == NUM_PRIMARY_LENGTHS:
                    if length is None:
                        raise LzxError("length tree used but empty")
                    mlen += length.decode(bits)
                mlen += MIN_MATCH
                slot = sym >> 3
                if slot == 0:
                    off = R0
                elif slot == 1:
                    off = R1
                    R1 = R0
                    R0 = off
                elif slot == 2:
                    off = R2
                    R2 = R0
                    R0 = off
                else:
                    extra = 17 if slot >= 36 else EXTRA_BITS[slot]
                    off = POSITION_BASE[slot] - 2
                    if block_type == 2:
                        if extra > 3:
                            off += bits.read(extra - 3) << 3
                            off += aligned.decode(bits)
                        elif extra == 3:
                            off += aligned.decode(bits)
                        elif extra > 0:
                            off += bits.read(extra)
                        else:
                            off = 1
                    else:
                        off += bits.read(extra)
                    R2, R1, R0 = R1, R0, off
                src = len(out) - off
                if src < 0:
                    raise LzxError("match offset before the start of the output")
                if off >= mlen:
                    out += out[src:src + mlen]
                else:
                    for i in range(mlen):
                        out.append(out[src + i])
                this_run -= mlen
            if this_run < 0:                              # a match ran past the frame/block boundary
                over = -this_run
                if over > block_remaining:
                    raise LzxError("match overran the block")
                block_remaining -= over
                todo -= over
        if bits.left > 0:                                 # re-align the input at every frame end
            bits.ensure(16)
        bits.align16()
        if intel_filesize and frame_start // FRAME_SIZE < 32768:
            _e8(out, frame_start, min(len(out), frame_start + frame_size), intel_filesize)
    return bytes(out[:out_len])


def _e8(out, start, end, filesize):
    i = start
    stop = end - 10
    while i < stop:
        if out[i] == 0xE8:
            cur = i
            absv = struct.unpack_from("<i", out, i + 1)[0]
            if -cur <= absv < filesize:
                rel = absv - cur if absv >= 0 else absv + filesize
                struct.pack_into("<i", out, i + 1, rel)
            i += 5
        else:
            i += 1


def xex_normal_image(data, header_size, ff_off, image_size):
    """Gather the LZX stream out of an (unencrypted) XEX2 'normal' compressed body and decompress it."""
    window_size = struct.unpack_from(">I", data, ff_off + 8)[0]
    block_size = struct.unpack_from(">I", data, ff_off + 12)[0]
    p = header_size
    stream = bytearray()
    while block_size:
        nxt = p + block_size
        next_size = struct.unpack_from(">I", data, p)[0]
        q = p + 24
        while True:
            n = (data[q] << 8) | data[q + 1]
            q += 2
            if not n:
                break
            stream += data[q:q + n]
            q += n
        p = nxt
        block_size = next_size
    return decompress(bytes(stream), image_size, window_size)
