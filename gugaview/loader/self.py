"""SCE (SELF/SPRX) detection and decryption through the user's own scetool. No keys ship with GugaView."""
import hashlib
import os
import shutil
import subprocess
import tempfile

SCE_MAGIC = b"SCE\0"


class DecryptError(Exception):
    pass


def is_sce(data):
    return data[:4] == SCE_MAGIC


def cache_dir():
    d = os.environ.get("GUGAVIEW_CACHE") or os.path.join(tempfile.gettempdir(), "gugaview_cache")
    os.makedirs(d, exist_ok=True)
    return d


def find_scetool(configured=None):
    """configured path > $GUGAVIEW_SCETOOL > scetool on PATH. On Windows a Linux build may be run through WSL."""
    if configured and configured.startswith("wsl:"):
        configured = configured[4:]
    for cand in (configured, os.environ.get("GUGAVIEW_SCETOOL"), shutil.which("scetool"),
                 shutil.which("scetool.exe")):
        if cand and os.path.exists(cand):
            return cand
    return None


def _wsl_dir(p):
    """C:\\Users\\x\\tool -> /mnt/c/Users/x/tool"""
    p = os.path.abspath(p)
    drive, rest = os.path.splitdrive(p)
    if drive and drive[0].isalpha():
        return f"/mnt/{drive[0].lower()}{rest.replace(os.sep, '/').replace(chr(92), '/')}"
    return p.replace(os.sep, "/")


def _run_scetool(tool, data, wsl_distro=None):
    """Copy the input next to scetool under a temp name (no spaces/quotes reach the shell), decrypt, read back."""
    tool_dir = os.path.dirname(os.path.abspath(tool))
    tag = hashlib.sha1(data).hexdigest()[:12]
    src_name, dst_name = f"gv_in_{tag}.sprx", f"gv_out_{tag}.prx"
    src, dst = os.path.join(tool_dir, src_name), os.path.join(tool_dir, dst_name)
    use_wsl = os.name == "nt" and not tool.lower().endswith(".exe")
    try:
        with open(src, "wb") as f:
            f.write(data)
        if use_wsl:
            distro = wsl_distro or os.environ.get("GUGAVIEW_WSL_DISTRO") or "Arch"
            script = f"cd '{_wsl_dir(tool_dir)}' && ./{os.path.basename(tool)} -d {src_name} {dst_name}"
            cmd = ["wsl", "-d", distro, "--", "sh", "-c", script]
            cwd = None
        else:
            cmd = [os.path.abspath(tool), "-d", src_name, dst_name]
            cwd = tool_dir                      # scetool looks for ./data/keys
        try:
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DecryptError(f"scetool failed to run ({' '.join(cmd[:4])} ...): {e}") from None
        if not os.path.exists(dst) or os.path.getsize(dst) == 0:
            raise DecryptError("scetool could not decrypt the file:\n" + ((p.stdout or "") + (p.stderr or ""))[-800:])
        with open(dst, "rb") as f:
            return f.read()
    finally:
        for x in (src, dst):
            try:
                os.remove(x)
            except OSError:
                pass


def extract_plain_self(data):
    """Fake-signed / debug SELF (key revision 0x8000) whose sections are stored unencrypted: rebuild the ELF
    straight from the SELF container (no keys, no scetool). Returns None for anything else (retail SELFs)."""
    import struct
    import zlib
    try:
        if data[:4] != SCE_MAGIC:
            return None
        key_rev, hdr_type = struct.unpack_from(">HH", data, 8)
        if key_rev != 0x8000 or hdr_type != 1:
            return None
        _t, _app, elf_off, ph_off, _sh, sec_off = struct.unpack_from(">6Q", data, 0x20)
        ehdr = bytearray(data[elf_off:elf_off + 0x40])
        if ehdr[:4] != b"\x7fELF" or ehdr[4] != 2:
            return None
        phoff = struct.unpack_from(">Q", ehdr, 0x20)[0]
        phentsize, phnum = struct.unpack_from(">HH", ehdr, 0x36)
        phdrs = data[ph_off:ph_off + phentsize * phnum]
        segs, end = [], phoff + len(phdrs)
        for i in range(phnum):
            so, ss, comp, _u0, _u1, enc = struct.unpack_from(">QQIIII", data, sec_off + 32 * i)
            p_off, p_filesz = struct.unpack_from(">QQ", phdrs, phentsize * i + 8)[0], \
                struct.unpack_from(">Q", phdrs, phentsize * i + 0x20)[0]
            if enc == 1:                       # 1 = encrypted: needs keys
                return None
            blob = data[so:so + ss]
            if comp == 2:
                blob = zlib.decompress(blob)
            if len(blob) != p_filesz:
                return None
            segs.append((p_off, blob))
            end = max(end, p_off + len(blob))
        struct.pack_into(">Q", ehdr, 0x28, 0)                                                   # e_shoff = 0
        struct.pack_into(">HHH", ehdr, 0x3A, 0, 0, 0)                                           # no sections
        out = bytearray(end)
        out[0:0x40] = ehdr
        out[phoff:phoff + len(phdrs)] = phdrs
        for off, blob in segs:
            out[off:off + len(blob)] = blob
        return bytes(out)
    except (struct.error, zlib.error, IndexError):
        return None


def decrypt(data, scetool=None, name="input.sprx", wsl_distro=None):
    """Return decrypted ELF bytes for SCE data. Results are cached by content hash."""
    h = hashlib.sha1(data).hexdigest()
    cached = os.path.join(cache_dir(), h + ".elf")
    if os.path.exists(cached):
        return open(cached, "rb").read()
    plain = extract_plain_self(data)            # debug / fake-signed SELF: no keys needed
    if plain is not None:
        open(cached, "wb").write(plain)
        return plain
    tool = find_scetool(scetool)
    if not tool:
        raise DecryptError("this file is encrypted (SCE header). Point GugaView at your scetool "
                           "(scetool_path in the config, or GUGAVIEW_SCETOOL) or load the decrypted .prx")
    out = _run_scetool(tool, data, wsl_distro)
    if out[:4] != b"\x7fELF":
        raise DecryptError("scetool output is not an ELF file")
    open(cached, "wb").write(out)
    return out
