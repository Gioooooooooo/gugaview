"""Minimal streaming 7z extractor (LZMA / LZMA2 / BCJ / Copy coders) using only Python's lzma module.

usage: python un7z.py ARCHIVE.7z OUT_DIR [--list]
Big single-file archives (game ISOs) are decompressed in chunks straight to disk.
"""
import lzma
import os
import struct
import sys
import time

SIG = b"7z\xbc\xaf\x27\x1c"


class R:
    def __init__(self, b, i=0):
        self.b, self.i = b, i

    def byte(self):
        v = self.b[self.i]
        self.i += 1
        return v

    def num(self):
        first = self.byte()
        mask, value = 0x80, 0
        for n in range(8):
            if not first & mask:
                return value | ((first & (mask - 1)) << (8 * n))
            value |= self.byte() << (8 * n)
            mask >>= 1
        return value

    def u32(self):
        v = struct.unpack_from("<I", self.b, self.i)[0]
        self.i += 4
        return v

    def take(self, n):
        v = self.b[self.i:self.i + n]
        self.i += n
        return v

    def bits(self, n):
        out, mask, cur = [], 0, 0
        for _ in range(n):
            if mask == 0:
                cur, mask = self.byte(), 0x80
            out.append(bool(cur & mask))
            mask >>= 1
        return out


def digests(r, n):
    defined = [True] * n if r.byte() else r.bits(n)
    return [r.u32() if d else None for d in defined]


def folder(r):
    coders, tin, tout = [], 0, 0
    for _ in range(r.num()):
        flags = r.byte()
        mid = r.take(flags & 0x0F)
        nin, nout = (r.num(), r.num()) if flags & 0x10 else (1, 1)
        props = r.take(r.num()) if flags & 0x20 else b""
        coders.append({"id": mid.hex(), "props": props, "in": nin, "out": nout})
        tin, tout = tin + nin, tout + nout
    binds = [(r.num(), r.num()) for _ in range(tout - 1)]
    npacked = tin - len(binds)
    packed = [r.num() for _ in range(npacked)] if npacked > 1 else [0]
    return {"coders": coders, "binds": binds, "packed": packed, "tout": tout}


def streams_info(r):
    si = {"pack_pos": 0, "pack_sizes": [], "folders": [], "unpack_sizes": [], "sub_counts": None, "sub_sizes": None}
    while True:
        t = r.byte()
        if t == 0x00:
            return si
        if t == 0x06:
            si["pack_pos"] = r.num()
            n = r.num()
            while True:
                k = r.byte()
                if k == 0x00:
                    break
                if k == 0x09:
                    si["pack_sizes"] = [r.num() for _ in range(n)]
                elif k == 0x0A:
                    digests(r, n)
        elif t == 0x07:
            assert r.byte() == 0x0B
            nf = r.num()
            assert r.byte() == 0, "external folders not supported"
            si["folders"] = [folder(r) for _ in range(nf)]
            assert r.byte() == 0x0C
            for f in si["folders"]:
                f["unpack"] = [r.num() for _ in range(f["tout"])]
            while True:
                k = r.byte()
                if k == 0x00:
                    break
                if k == 0x0A:
                    digests(r, nf)
        elif t == 0x08:
            nf = len(si["folders"])
            counts = [1] * nf
            sizes = None
            while True:
                k = r.byte()
                if k == 0x00:
                    break
                if k == 0x0D:
                    counts = [r.num() for _ in range(nf)]
                elif k == 0x09:
                    sizes = []
                    for f, c in zip(si["folders"], counts):
                        part = [r.num() for _ in range(c - 1)] if c else []
                        total = folder_size(f)
                        sizes.append(part + ([total - sum(part)] if c else []))
                elif k == 0x0A:
                    digests(r, sum(counts))
            si["sub_counts"], si["sub_sizes"] = counts, sizes
        else:
            raise ValueError(f"unexpected streams-info id {t:#x}")


def folder_size(f):
    bound_outs = {o for _i, o in f["binds"]}
    for i in range(f["tout"]):
        if i not in bound_outs:
            return f["unpack"][i]
    return f["unpack"][-1]


def filters_for(f):
    """Coders in a 7z folder are listed output-first; lzma wants input-first (decode) order reversed."""
    out = []
    for c in f["coders"]:
        mid, p = c["id"], c["props"]
        if mid == "030101":                         # LZMA
            d = p[0]
            out.append({"id": lzma.FILTER_LZMA1, "lc": d % 9, "lp": (d // 9) % 5, "pb": d // 45,
                        "dict_size": struct.unpack_from("<I", p, 1)[0]})
        elif mid == "21":                           # LZMA2
            b = p[0]
            out.append({"id": lzma.FILTER_LZMA2, "dict_size": 0xFFFFFFFF if b == 40 else (2 | (b & 1)) << (b // 2 + 11)})
        elif mid == "03030103":                     # BCJ x86
            out.append({"id": lzma.FILTER_X86})
        elif mid == "00":
            continue
        else:
            raise ValueError(f"7z coder {mid} not supported (BCJ2/PPMd/AES archives need 7-Zip)")
    if len(f["coders"]) > 1 and any(c["in"] != 1 or c["out"] != 1 for c in f["coders"]):
        raise ValueError("multi-stream coders (BCJ2) not supported")
    return list(reversed(out)) if len(out) > 1 else out


def decode_stream(fh, offset, packed_size, f, sink, chunk=1 << 22, progress=None):
    filters = filters_for(f)
    total = folder_size(f)
    fh.seek(offset)
    left_in, done = packed_size, 0
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters) if filters else None
    buf = b""
    while done < total:
        if dec is not None and not dec.needs_input:
            data = dec.decompress(b"", chunk)
        else:
            raw = fh.read(min(chunk, left_in)) if left_in else b""
            left_in -= len(raw)
            if dec is None:
                data = raw
            else:
                data = dec.decompress(raw, chunk)
            if not raw and not data:
                raise EOFError("7z stream ended early")
        if data:
            data = data[:total - done]
            sink(data)
            done += len(data)
            if progress:
                progress(done, total)
    return done


def read_header(path):
    fh = open(path, "rb")
    h = fh.read(32)
    if h[:6] != SIG:
        raise ValueError("not a 7z archive")
    nho, nhs, _crc = struct.unpack_from("<QQI", h, 12)
    fh.seek(32 + nho)
    hdr = fh.read(nhs)
    while hdr[0] == 0x17:                           # encoded header: decode it first
        si = streams_info(R(hdr, 1))
        f = si["folders"][0]
        parts = []
        decode_stream(fh, 32 + si["pack_pos"], si["pack_sizes"][0], f, parts.append)
        hdr = b"".join(parts)
    r = R(hdr)
    assert r.byte() == 0x01
    main, names, empty = None, [], []
    while True:
        t = r.byte()
        if t == 0x00:
            break
        if t == 0x02:
            while r.byte() != 0:
                r.take(r.num())
        elif t == 0x03:
            streams_info(r)
        elif t == 0x04:
            main = streams_info(r)
        elif t == 0x05:
            nfiles = r.num()
            empty = [False] * nfiles
            while True:
                pt = r.byte()
                if pt == 0x00:
                    break
                size = r.num()
                body = r.take(size)
                if pt == 0x0E:
                    empty = R(body).bits(nfiles)
                elif pt == 0x11:
                    txt = body[1:].decode("utf-16-le")
                    names = txt.split("\0")[:nfiles]
    return fh, main, names, empty


def extract(path, out_dir, list_only=False):
    fh, si, names, empty = read_header(path)
    files = [(n, e) for n, e in zip(names, empty + [False] * (len(names) - len(empty)))]
    stream_files = [n for n, e in files if not e]
    sizes = []
    for fi, f in enumerate(si["folders"]):
        if si["sub_sizes"]:
            sizes += si["sub_sizes"][fi]
        else:
            sizes.append(folder_size(f))
    for n, s in zip(stream_files, sizes):
        print(f"{s:>14,}  {n}")
    if list_only:
        return
    pos = 32 + si["pack_pos"]
    k = 0
    pk = 0
    t0 = time.time()
    for fi, f in enumerate(si["folders"]):
        counts = si["sub_counts"][fi] if si["sub_counts"] else 1
        mine = list(zip(stream_files[k:k + counts], sizes[k:k + counts]))
        k += counts
        state = {"i": 0, "left": mine[0][1] if mine else 0, "fh": None}

        def open_next():
            while state["i"] < len(mine):
                name, size = mine[state["i"]]
                dst = os.path.join(out_dir, name)
                os.makedirs(os.path.dirname(dst) or out_dir, exist_ok=True)
                state["fh"], state["left"] = open(dst, "wb"), size
                if size:
                    return
                state["fh"].close()
                state["i"] += 1
            state["fh"] = None

        open_next()

        def sink(data):
            while data:
                n = min(len(data), state["left"])
                state["fh"].write(data[:n])
                state["left"] -= n
                data = data[n:]
                if state["left"] == 0:
                    state["fh"].close()
                    state["i"] += 1
                    open_next()

        last = [0]

        def progress(done, total):
            if time.time() - last[0] > 5:
                last[0] = time.time()
                rate = done / max(1e-6, time.time() - t0) / 1e6
                print(f"  {done / 1e9:6.2f} / {total / 1e9:.2f} GB  {rate:.0f} MB/s", flush=True)

        npk = len(f["packed"])
        psize = sum(si["pack_sizes"][pk:pk + npk])
        pk += npk
        decode_stream(fh, pos, psize, f, sink, progress=progress)
        pos += psize
    print(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    a = [x for x in sys.argv[1:] if not x.startswith("--")]
    extract(a[0], a[1] if len(a) > 1 else ".", "--list" in sys.argv)
