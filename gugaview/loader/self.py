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


def decrypt(data, scetool=None, name="input.sprx", wsl_distro=None):
    """Return decrypted ELF bytes for SCE data. Results are cached by content hash."""
    h = hashlib.sha1(data).hexdigest()
    cached = os.path.join(cache_dir(), h + ".elf")
    if os.path.exists(cached):
        return open(cached, "rb").read()
    tool = find_scetool(scetool)
    if not tool:
        raise DecryptError("this file is encrypted (SCE header). Point GugaView at your scetool "
                           "(scetool_path in the config, or GUGAVIEW_SCETOOL) or load the decrypted .prx")
    out = _run_scetool(tool, data, wsl_distro)
    if out[:4] != b"\x7fELF":
        raise DecryptError("scetool output is not an ELF file")
    open(cached, "wb").write(out)
    return out
