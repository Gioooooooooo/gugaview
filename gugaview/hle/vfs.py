"""Virtual PS3 file system rooted in a host folder (menus read/write configs under /dev_hdd0)."""
import os

ENOENT = 0x80010006
EBADF = 0x8001002A
EEXIST = 0x80010014
O_WRONLY, O_RDWR, O_CREAT, O_EXCL, O_TRUNC, O_APPEND = 1, 2, 0x40, 0x80, 0x200, 0x400


class VFS:
    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "dev_hdd0", "tmp"), exist_ok=True)
        self.fds = {}
        self.next_fd = 3
        self.log = []

    def host(self, path):
        p = path.replace("\\", "/")
        if not p.startswith("/"):
            return None
        parts = [x for x in p.split("/") if x and x not in (".", "..")]
        if not parts:
            return self.root
        return os.path.join(self.root, *parts)

    def _new(self, entry):
        fd = self.next_fd
        self.next_fd += 1
        self.fds[fd] = entry
        return fd

    def open(self, path, flags):
        h = self.host(path)
        self.log.append(f"open {path} flags={flags:#x}")
        if h is None:
            return None, ENOENT
        exists = os.path.isfile(h)
        if not exists and not flags & O_CREAT:
            return None, ENOENT
        if exists and flags & O_EXCL and flags & O_CREAT:
            return None, EEXIST
        os.makedirs(os.path.dirname(h), exist_ok=True)
        mode = "r+b" if exists else "w+b"
        f = open(h, mode)
        if flags & O_TRUNC:
            f.truncate(0)
        if flags & O_APPEND:
            f.seek(0, 2)
        return self._new(("file", f, h, flags)), 0

    def close(self, fd):
        e = self.fds.pop(fd, None)
        if e is None:
            return EBADF
        if e[0] == "file":
            e[1].close()
        return 0

    def read(self, fd, n):
        e = self.fds.get(fd)
        if not e or e[0] != "file":
            return None
        return e[1].read(n)

    def write(self, fd, data):
        e = self.fds.get(fd)
        if not e or e[0] != "file":
            return False
        e[1].write(data)
        e[1].flush()
        return True

    def seek(self, fd, off, whence):
        e = self.fds.get(fd)
        if not e or e[0] != "file":
            return None
        return e[1].seek(off, whence)

    def fd_path(self, fd):
        e = self.fds.get(fd)
        return e[2] if e else None

    def mkdir(self, path):
        h = self.host(path)
        if h is None:
            return ENOENT
        if os.path.exists(h):
            return EEXIST
        os.makedirs(h, exist_ok=True)
        return 0

    def unlink(self, path):
        h = self.host(path)
        try:
            if os.path.isdir(h):
                os.rmdir(h)
            else:
                os.remove(h)
            return 0
        except OSError:
            return ENOENT

    def rename(self, a, b):
        try:
            os.replace(self.host(a), self.host(b))
            return 0
        except (OSError, TypeError):
            return ENOENT

    def opendir(self, path):
        h = self.host(path)
        if h is None or not os.path.isdir(h):
            return None, ENOENT
        entries = [(".", True), ("..", True)] + [(n, os.path.isdir(os.path.join(h, n))) for n in sorted(os.listdir(h))]
        return self._new(["dir", entries, h, 0]), 0

    def readdir(self, fd):
        e = self.fds.get(fd)
        if not e or e[0] != "dir":
            return False
        if e[3] >= len(e[1]):
            return None
        e[3] += 1
        return e[1][e[3] - 1]
