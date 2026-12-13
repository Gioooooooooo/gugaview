"""printf-family formatting against guest memory and PPC64 varargs."""
import re
import struct

_SPEC = re.compile(rb"%([-+ #0]*)(\*|\d+)?(?:\.(\*|\d*))?(hh|h|ll|l|L|z|j|t|q)?([diouxXeEfFgGaAcspn%])")


class GprArgs:
    """Varargs read as 64-bit parameter slots: r[first..10] then the caller's parameter save area."""

    def __init__(self, cpu, mem, first_reg):
        self.cpu, self.mem, self.k = cpu, mem, first_reg - 3
        self.fpr = 1

    def next(self):
        k = self.k
        self.k += 1
        if k < 8:
            return self.cpu.r[3 + k] & 0xFFFFFFFFFFFFFFFF
        return self.mem.u64((self.cpu.r[1] + 0x30 + 8 * k) & 0xFFFFFFFF)

    def next_double(self):
        # ELFv1: a variadic double goes in an FPR and in its GPR/save-area slot. Prefer the slot.
        bits = self.next()
        return struct.unpack(">d", struct.pack(">Q", bits))[0]


class VaListArgs:
    """va_list on the PS3 is a pointer into the parameter save area: 8 bytes per argument."""

    def __init__(self, mem, ptr):
        self.mem, self.p = mem, ptr & 0xFFFFFFFF

    def next(self):
        v = self.mem.u64(self.p)
        self.p += 8
        return v

    def next_double(self):
        return struct.unpack(">d", struct.pack(">Q", self.next()))[0]


def _signed(v, bits):
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


def format_guest(mem, fmt_addr, args, maxlen=0x10000):
    fmt = mem.cstr(fmt_addr, maxlen).encode("latin1")
    out = []
    pos = 0
    for m in _SPEC.finditer(fmt):
        out.append(fmt[pos:m.start()])
        pos = m.end()
        flags, width, prec, length, conv = m.groups()
        flags = flags.decode()
        conv = conv.decode()
        if conv == "%":
            out.append(b"%")
            continue
        if width == b"*":
            width = str(_signed(args.next(), 32)).encode()
        if prec == b"*":
            prec = str(_signed(args.next(), 32)).encode()
        w = width.decode() if width else ""
        p = ("." + (prec.decode() or "0")) if prec is not None else ""
        bits = 64 if length in (b"ll", b"l", b"q", b"j", b"z", b"t") else 32
        if length == b"h":
            bits = 16
        elif length == b"hh":
            bits = 8
        try:
            if conv in "di":
                s = ("%" + flags + w + p + "d") % _signed(args.next(), bits)
            elif conv in "ouxX":
                s = ("%" + flags + w + p + conv) % (args.next() & ((1 << bits) - 1))
            elif conv in "eEfFgGaA":
                v = args.next_double()
                c = "f" if conv in "aA" else conv
                s = ("%" + flags + w + p + c) % v
            elif conv == "c":
                s = ("%" + flags + w + "c") % chr(args.next() & 0xFF)
            elif conv == "s":
                a = args.next() & 0xFFFFFFFF
                txt = mem.cstr(a) if a else "(null)"
                s = ("%" + flags + w + p + "s") % txt
            elif conv == "p":
                s = ("%" + flags + w + "s") % ("0x%x" % (args.next() & 0xFFFFFFFF))
            elif conv == "n":
                args.next()
                s = ""
            else:
                s = m.group(0).decode("latin1")
        except Exception:      # noqa: BLE001 - a broken guest format string must not kill the frame
            s = m.group(0).decode("latin1")
        out.append(s.encode("latin1", "replace"))
    out.append(fmt[pos:])
    return b"".join(out)
