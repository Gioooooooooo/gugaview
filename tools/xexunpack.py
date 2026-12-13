#!/usr/bin/env python3
"""xexunpack - a small pure-Python stand-in for `xextool -e u -c u -o out.xex in.xex`.

Lives OUTSIDE the gugaview package on purpose: gugaview itself ships no keys. Point xextool_path in gugaview.json at
tools\\xexunpack.cmd to use it.

What it does (the same steps Xenia / xextool take):
  * parse the XEX2 header (optional headers, file format info, security info),
  * derive the session key: AES-128-ECB-decrypt the file key in the security info with the retail key, and if the
    result does not decrypt to a sane image, with the devkit (all-zero) key,
  * AES-128-CBC (IV = 0) decrypt the whole image body,
  * decompress: none, basic (data + zero-fill blocks) or normal (LZX, via gugaview.loader.lzx),
  * write an XEX2 with encryption 0 / compression basic (one block = the whole image) and/or the raw PE image.

Usage:
  xexunpack.py -e u -c u -o out.xex in.xex          (xextool-compatible; -e/-c only accept 'u')
  xexunpack.py --raw-image out.bin in.xex           (raw memory image, PE headers at offset 0)
  xexunpack.py --info in.xex                        (print header info only)
  xexunpack.py --selftest                           (FIPS-197 C.1 AES test vector)
"""
from __future__ import annotations

import argparse
import os
import struct
import sys
import time
from array import array

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ----------------------------------------------------------------------------------------------------------------
# AES-128 (table based)
# ----------------------------------------------------------------------------------------------------------------


def _xtime(a):
    a <<= 1
    return (a ^ 0x11B) & 0xFF if a & 0x100 else a


def _gmul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _build_sbox():
    def rotl(b, n):
        return ((b << n) | (b >> (8 - n))) & 0xFF

    sbox = [0] * 256
    for x in range(256):
        inv = 0
        if x:
            inv = 1                  # x^254 = x^-1 in GF(2^8)
            for _ in range(254):
                inv = _gmul(inv, x)
        sbox[x] = inv ^ rotl(inv, 1) ^ rotl(inv, 2) ^ rotl(inv, 3) ^ rotl(inv, 4) ^ 0x63
    inv = [0] * 256
    for i, v in enumerate(sbox):
        inv[v] = i
    return sbox, inv


SBOX, INV_SBOX = _build_sbox()


def _ror8(w):
    return ((w >> 8) | (w << 24)) & 0xFFFFFFFF


TE0 = [(_gmul(s, 2) << 24) | (s << 16) | (s << 8) | _gmul(s, 3) for s in SBOX]
TE1 = [_ror8(w) for w in TE0]
TE2 = [_ror8(w) for w in TE1]
TE3 = [_ror8(w) for w in TE2]
TD0 = [(_gmul(s, 14) << 24) | (_gmul(s, 9) << 16) | (_gmul(s, 13) << 8) | _gmul(s, 11) for s in INV_SBOX]
TD1 = [_ror8(w) for w in TD0]
TD2 = [_ror8(w) for w in TD1]
TD3 = [_ror8(w) for w in TD2]
# last-round byte tables, pre-shifted
SB24 = [s << 24 for s in SBOX]
SB16 = [s << 16 for s in SBOX]
SB8 = [s << 8 for s in SBOX]
IS24 = [s << 24 for s in INV_SBOX]
IS16 = [s << 16 for s in INV_SBOX]
IS8 = [s << 8 for s in INV_SBOX]
RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


class AES128:
    def __init__(self, key):
        if len(key) != 16:
            raise ValueError("AES-128 needs a 16-byte key")
        w = list(struct.unpack(">4I", key))
        for i in range(4, 44):
            t = w[i - 1]
            if i % 4 == 0:
                t = ((t << 8) | (t >> 24)) & 0xFFFFFFFF
                t = (SBOX[t >> 24] << 24) | (SBOX[(t >> 16) & 255] << 16) | (SBOX[(t >> 8) & 255] << 8) | SBOX[t & 255]
                t ^= RCON[i // 4 - 1] << 24
            w.append(w[i - 4] ^ t)
        self.ek = w
        # equivalent inverse cipher round keys
        dk = list(w[40:44])
        for r in range(9, 0, -1):
            for j in range(4):
                k = w[4 * r + j]
                dk.append(TD0[SBOX[k >> 24]] ^ TD1[SBOX[(k >> 16) & 255]] ^ TD2[SBOX[(k >> 8) & 255]]
                          ^ TD3[SBOX[k & 255]])
        dk += w[0:4]
        self.dk = dk

    def encrypt_block(self, block):
        rk = self.ek
        s0, s1, s2, s3 = struct.unpack(">4I", block)
        s0 ^= rk[0]; s1 ^= rk[1]; s2 ^= rk[2]; s3 ^= rk[3]
        for r in range(1, 10):
            k = 4 * r
            t0 = TE0[s0 >> 24] ^ TE1[(s1 >> 16) & 255] ^ TE2[(s2 >> 8) & 255] ^ TE3[s3 & 255] ^ rk[k]
            t1 = TE0[s1 >> 24] ^ TE1[(s2 >> 16) & 255] ^ TE2[(s3 >> 8) & 255] ^ TE3[s0 & 255] ^ rk[k + 1]
            t2 = TE0[s2 >> 24] ^ TE1[(s3 >> 16) & 255] ^ TE2[(s0 >> 8) & 255] ^ TE3[s1 & 255] ^ rk[k + 2]
            t3 = TE0[s3 >> 24] ^ TE1[(s0 >> 16) & 255] ^ TE2[(s1 >> 8) & 255] ^ TE3[s2 & 255] ^ rk[k + 3]
            s0, s1, s2, s3 = t0, t1, t2, t3
        o0 = SB24[s0 >> 24] | SB16[(s1 >> 16) & 255] | SB8[(s2 >> 8) & 255] | SBOX[s3 & 255]
        o1 = SB24[s1 >> 24] | SB16[(s2 >> 16) & 255] | SB8[(s3 >> 8) & 255] | SBOX[s0 & 255]
        o2 = SB24[s2 >> 24] | SB16[(s3 >> 16) & 255] | SB8[(s0 >> 8) & 255] | SBOX[s1 & 255]
        o3 = SB24[s3 >> 24] | SB16[(s0 >> 16) & 255] | SB8[(s1 >> 8) & 255] | SBOX[s2 & 255]
        return struct.pack(">4I", o0 ^ rk[40], o1 ^ rk[41], o2 ^ rk[42], o3 ^ rk[43])

    def decrypt_block(self, block):
        return self.cbc_decrypt(block, b"\0" * 16)

    def cbc_decrypt(self, data, iv=b"\0" * 16):
        """AES-128-CBC decrypt; a trailing partial block (if any) is returned unchanged."""
        n = len(data) & ~15
        words = array("I")
        if words.itemsize != 4:
            words = array("L")
        words.frombytes(bytes(data[:n]))
        little = sys.byteorder == "little"
        if little:
            words.byteswap()
        out = array(words.typecode, bytes(len(words) * 4))
        dk = self.dk
        k4, k5, k6, k7 = dk[0], dk[1], dk[2], dk[3]
        f0, f1, f2, f3 = dk[40], dk[41], dk[42], dk[43]
        mid = [tuple(dk[4 * r:4 * r + 4]) for r in range(1, 10)]
        T0, T1, T2, T3 = TD0, TD1, TD2, TD3
        I24, I16, I8, IS = IS24, IS16, IS8, INV_SBOX
        p0, p1, p2, p3 = struct.unpack(">4I", iv)
        for i in range(0, len(words), 4):
            c0, c1, c2, c3 = words[i], words[i + 1], words[i + 2], words[i + 3]
            s0 = c0 ^ k4; s1 = c1 ^ k5; s2 = c2 ^ k6; s3 = c3 ^ k7
            for a, b, c, d in mid:
                t0 = T0[s0 >> 24] ^ T1[(s3 >> 16) & 255] ^ T2[(s2 >> 8) & 255] ^ T3[s1 & 255] ^ a
                t1 = T0[s1 >> 24] ^ T1[(s0 >> 16) & 255] ^ T2[(s3 >> 8) & 255] ^ T3[s2 & 255] ^ b
                t2 = T0[s2 >> 24] ^ T1[(s1 >> 16) & 255] ^ T2[(s0 >> 8) & 255] ^ T3[s3 & 255] ^ c
                t3 = T0[s3 >> 24] ^ T1[(s2 >> 16) & 255] ^ T2[(s1 >> 8) & 255] ^ T3[s0 & 255] ^ d
                s0, s1, s2, s3 = t0, t1, t2, t3
            out[i] = (I24[s0 >> 24] | I16[(s3 >> 16) & 255] | I8[(s2 >> 8) & 255] | IS[s1 & 255]) ^ f0 ^ p0
            out[i + 1] = (I24[s1 >> 24] | I16[(s0 >> 16) & 255] | I8[(s3 >> 8) & 255] | IS[s2 & 255]) ^ f1 ^ p1
            out[i + 2] = (I24[s2 >> 24] | I16[(s1 >> 16) & 255] | I8[(s0 >> 8) & 255] | IS[s3 & 255]) ^ f2 ^ p2
            out[i + 3] = (I24[s3 >> 24] | I16[(s2 >> 16) & 255] | I8[(s1 >> 8) & 255] | IS[s0 & 255]) ^ f3 ^ p3
            p0, p1, p2, p3 = c0, c1, c2, c3
        if little:
            out.byteswap()
        return out.tobytes() + bytes(data[n:])


def aes_selftest():
    """FIPS-197 appendix C.1."""
    key = bytes(range(16))
    pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    ct = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    a = AES128(key)
    e = a.encrypt_block(pt)
    d = a.decrypt_block(ct)
    if e != ct or d != pt:
        raise AssertionError(f"AES self-test failed: enc {e.hex()} dec {d.hex()}")
    # CBC round trip on a few blocks
    iv = bytes(16)
    blocks, prev = [], iv
    msg = bytes(range(64))
    for i in range(0, 64, 16):
        prev = a.encrypt_block(bytes(x ^ y for x, y in zip(msg[i:i + 16], prev)))
        blocks.append(prev)
    if a.cbc_decrypt(b"".join(blocks), iv) != msg:
        raise AssertionError("AES-CBC self-test failed")
    return True


# ----------------------------------------------------------------------------------------------------------------
# XEX2
# ----------------------------------------------------------------------------------------------------------------

# Well-known Xbox 360 XEX2 keys (as in Xenia's xex_module.cc). Used only by this standalone tool.
RETAIL_KEY = bytes.fromhex("20B185A59D28FDC340583FBB0896BF91")
DEVKIT_KEY = bytes(16)

H_FILE_FORMAT_INFO = 0x000003FF
H_ENTRY_POINT = 0x00010100
H_IMAGE_BASE_ADDRESS = 0x00010201
H_IMPORT_LIBRARIES = 0x000103FF
H_ORIGINAL_PE_NAME = 0x000183FF
H_EXECUTION_INFO = 0x00040006
H_BASE_FILE_TIMESTAMP = 0x00018002

ENC = {0: "none", 1: "normal"}
CMP = {0: "none", 1: "basic", 2: "normal (LZX)", 3: "delta"}


class UnpackError(Exception):
    pass


def u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def ver_str(v):
    return f"{v >> 28}.{(v >> 24) & 0xF}.{(v >> 8) & 0xFFFF}.{v & 0xFF}"


class Xex:
    def __init__(self, data):
        if data[:4] != b"XEX2":
            raise UnpackError("not an XEX2 file (magic %r)" % bytes(data[:4]))
        self.data = data
        self.module_flags, self.header_size, _r, self.sec_off, count = struct.unpack_from(">5I", data, 4)
        self.headers = {}
        for i in range(count):
            k, v = struct.unpack_from(">II", data, 0x18 + 8 * i)
            self.headers[k] = v
        s = self.sec_off
        self.image_size = u32(data, s + 4)
        self.image_flags = u32(data, s + 0x10C)
        self.load_address = u32(data, s + 0x110)
        self.file_key = bytes(data[s + 0x150:s + 0x160])
        self.base = self.headers.get(H_IMAGE_BASE_ADDRESS) or self.load_address
        self.entry = self.headers.get(H_ENTRY_POINT, 0)
        self.ff = self.headers.get(H_FILE_FORMAT_INFO)
        if self.ff is None:
            self.ff_size, self.enc, self.cmp = 0, 0, 0
        else:
            self.ff_size, self.enc, self.cmp = struct.unpack_from(">IHH", data, self.ff)

    # ------------------------------------------------------------------ info
    def info(self):
        d = self.data
        out = {"module_flags": self.module_flags, "header_size": self.header_size, "image_size": self.image_size,
               "base": self.base, "load_address": self.load_address, "entry": self.entry,
               "encryption": self.enc, "compression": self.cmp}
        if H_EXECUTION_INFO in self.headers:
            o = self.headers[H_EXECUTION_INFO]
            media, ver, basever, tid = struct.unpack_from(">4I", d, o)
            plat, exetab, disc, discs = struct.unpack_from(">4B", d, o + 16)
            out.update(media_id=media, version=ver, base_version=basever, title_id=tid,
                       disc=disc, disc_count=discs)
        if H_ORIGINAL_PE_NAME in self.headers:
            o = self.headers[H_ORIGINAL_PE_NAME]
            n = u32(d, o)
            out["pe_name"] = bytes(d[o + 4:o + n]).split(b"\0")[0].decode("latin1")
        libs = []
        if H_IMPORT_LIBRARIES in self.headers:
            o = self.headers[H_IMPORT_LIBRARIES]
            size, str_size, _cnt = struct.unpack_from(">III", d, o)
            names = [x.decode("latin1") for x in bytes(d[o + 12:o + 12 + str_size]).split(b"\0") if x]
            p, end = o + 12 + str_size, o + size
            while p + 0x28 <= end:
                lsize = u32(d, p)
                if not lsize:
                    break
                ver, vmin = u32(d, p + 0x1C), u32(d, p + 0x20)
                idx, cnt = struct.unpack_from(">HH", d, p + 0x24)
                libs.append((names[idx] if idx < len(names) else f"lib{idx}", ver, vmin, cnt))
                p += lsize
        out["libraries"] = libs
        return out

    # ------------------------------------------------------------------ unpack
    def _body(self):
        return self.data[self.header_size:]

    def _plausible(self, body, key):
        """Decrypt just the start of the body with `key` and check it looks right."""
        a = AES128(key)
        if self.cmp == 2:
            bsz = u32(self.data, self.ff + 12)
            head = a.cbc_decrypt(body[:min(len(body), 64) & ~15])
            if len(head) < 26:
                return False
            nxt = u32(head, 0)
            chunk = (head[24] << 8) | head[25]
            return nxt < len(body) and 0 < chunk <= 0x8000 and chunk < bsz + 16
        head = a.cbc_decrypt(body[:16])
        return head[:2] == b"MZ"

    def session_key(self):
        body = self._body()
        tried = []
        for name, k in (("retail", RETAIL_KEY), ("devkit", DEVKIT_KEY)):
            sk = AES128(k).decrypt_block(self.file_key)
            if self._plausible(body, sk):
                return name, sk
            tried.append(name)
        raise UnpackError("no key decrypts this XEX to a sane image (tried: %s)" % ", ".join(tried))

    def image(self, log=None):
        if self.cmp == 3:
            raise UnpackError("delta-compressed (patch) XEX files are not supported")
        if self.enc not in (0, 1):
            raise UnpackError(f"unknown encryption type {self.enc}")
        body = self._body()
        self.key_kind = None
        if self.enc == 1:
            self.key_kind, sk = self.session_key()
            t = time.time()
            body = AES128(sk).cbc_decrypt(body)
            if log:
                log(f"  decrypted {len(body):#x} bytes with the {self.key_kind} key in {time.time() - t:.1f}s")
        if self.cmp == 0:
            img = bytes(body[:self.image_size])
        elif self.cmp == 1:
            out = bytearray()
            p = 0
            for i in range((self.ff_size - 8) // 8):
                dsz, zsz = struct.unpack_from(">II", self.data, self.ff + 8 + 8 * i)
                out += body[p:p + dsz]
                out += bytes(zsz)
                p += dsz
            img = bytes(out)
        elif self.cmp == 2:
            from gugaview.loader.lzx import xex_normal_image
            t = time.time()
            whole = bytes(self.data[:self.header_size]) + bytes(body)
            img = xex_normal_image(whole, self.header_size, self.ff, self.image_size)
            if log:
                log(f"  LZX decompressed to {len(img):#x} bytes in {time.time() - t:.1f}s")
        else:
            raise UnpackError(f"unknown compression type {self.cmp}")
        if len(img) < self.image_size:
            img += bytes(self.image_size - len(img))
        return img[:self.image_size]

    def build_plain_xex(self, img):
        """Same header, file format info rewritten to encryption none / compression basic with one block."""
        hdr = bytearray(self.data[:self.header_size])
        if self.ff is not None:
            if self.ff_size >= 0x10:
                struct.pack_into(">IHHII", hdr, self.ff, 0x10, 0, 1, len(img), 0)
            else:
                struct.pack_into(">IHH", hdr, self.ff, self.ff_size, 0, 0)
        return bytes(hdr) + img


def check_pe(img, x):
    """Returns (ok, list of messages)."""
    msgs, ok = [], True
    if img[:2] != b"MZ":
        return False, [f"image does not start with MZ ({img[:4].hex()})"]
    pe = struct.unpack_from("<I", img, 0x3C)[0]
    if pe + 0x78 > len(img) or img[pe:pe + 4] != b"PE\0\0":
        return False, ["no PE signature"]
    machine = struct.unpack_from("<H", img, pe + 4)[0]
    nsec = struct.unpack_from("<H", img, pe + 6)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", img, opt)[0]
    pe_base = struct.unpack_from("<I", img, opt + 28)[0]
    size_img = struct.unpack_from("<I", img, opt + 56)[0]
    msgs.append(f"MZ ok, PE machine {machine:#x}{' (PowerPC BE)' if machine == 0x1F2 else ' (UNEXPECTED)'}, "
                f"opt magic {magic:#x}, {nsec} sections, PE ImageBase {pe_base:#x}, SizeOfImage {size_img:#x}")
    if machine != 0x1F2:
        ok = False
    if size_img != x.image_size:
        msgs.append(f"note: PE SizeOfImage {size_img:#x} != XEX image size {x.image_size:#x}")
    if len(img) != x.image_size:
        ok = False
        msgs.append(f"image length {len(img):#x} != XEX image size {x.image_size:#x}")
    return ok, msgs


def describe(x, inf):
    lines = []
    if "title_id" in inf:
        lines.append(f"  title id {inf['title_id']:08X}  version {ver_str(inf['version'])} ({inf['version']:#010x})"
                     f"  base version {ver_str(inf['base_version'])} ({inf['base_version']:#010x})"
                     f"  media id {inf['media_id']:08X}  disc {inf['disc']}/{inf['disc_count']}")
    lines.append(f"  pe name {inf.get('pe_name', '?')}  module flags {inf['module_flags']:#x}  base {inf['base']:#010x}"
                 f"  entry {inf['entry']:#010x}  image size {inf['image_size']:#x}")
    lines.append(f"  file format: encryption {ENC.get(inf['encryption'], inf['encryption'])}, compression "
                 f"{CMP.get(inf['compression'], inf['compression'])}")
    for lib, v, vmin, cnt in inf["libraries"]:
        lines.append(f"  import {lib:14} v{ver_str(v)} (min {ver_str(vmin)}), {cnt} records")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="pure-Python XEX2 unpacker (xextool -e u -c u compatible)")
    ap.add_argument("-e", dest="enc", help="target encryption: u (unencrypted)")
    ap.add_argument("-c", dest="cmp", help="target compression: u (uncompressed)")
    ap.add_argument("-o", dest="out", help="output XEX")
    ap.add_argument("--raw-image", dest="raw", help="write the raw memory image (PE) here")
    ap.add_argument("--info", action="store_true", help="print header info only")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("input", nargs="?")
    a = ap.parse_args(argv)
    aes_selftest()
    if a.selftest:
        print("AES-128 FIPS-197 C.1 test vector: OK")
        return 0
    if not a.input:
        ap.error("no input file")
    for opt, v in (("-e", a.enc), ("-c", a.cmp)):
        if v is not None and v.lower() != "u":
            ap.error(f"{opt} {v}: only 'u' is supported")
    data = open(a.input, "rb").read()
    try:
        x = Xex(data)
        inf = x.info()
        print(f"{a.input}:")
        print(describe(x, inf))
        if a.info:
            return 0
        if not a.out and not a.raw:
            ap.error("nothing to do (give -o and/or --raw-image)")
        t = time.time()
        img = x.image(log=print)
        ok, msgs = check_pe(img, x)
        for m in msgs:
            print("  " + m)
        if not ok:
            raise UnpackError("unpacked image failed validation")
        if x.key_kind:
            print(f"  session key from the {x.key_kind} key")
        if a.out:
            with open(a.out, "wb") as f:
                f.write(x.build_plain_xex(img))
            print(f"  wrote {a.out}")
        if a.raw:
            with open(a.raw, "wb") as f:
                f.write(img)
            print(f"  wrote raw image {a.raw}")
        print(f"  done in {time.time() - t:.1f}s")
    except (UnpackError, struct.error, IndexError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
