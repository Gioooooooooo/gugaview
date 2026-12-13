"""HLE for library functions imported by NID. Each handler is f(sess, cpu) and leaves its result in r3."""
import os
import struct

from .nids import nid, name_of
from .printf import GprArgs, VaListArgs, format_guest
from .threads import Yield, ThreadExit

M32 = 0xFFFFFFFF
HANDLERS = {}           # name -> fn
CELL_OK = 0
ENOENT = 0x80010006
EBADF = 0x8001002A


def hle(*names):
    def deco(fn):
        for n in names:
            HANDLERS[n] = fn
        return fn
    return deco


def a(cpu, i):
    return cpu.r[3 + i] & M32


def ret(cpu, v):
    cpu.r[3] = v & 0xFFFFFFFFFFFFFFFF


# ---------------------------------------------------------------- threads / time / process
@hle("sys_ppu_thread_create")
def _thread_create(s, cpu):
    tid_p, opd, arg, prio, stack, flags, name_p = (cpu.r[3 + i] for i in range(7))
    name = s.mem.cstr(name_p & M32) if name_p & M32 else ""
    t = s.create_thread(opd & M32, arg, prio, stack & M32, name)
    if tid_p & M32:
        s.mem.w64(tid_p & M32, t.tid)
    ret(cpu, 0)


@hle("sys_ppu_thread_exit")
def _thread_exit(s, cpu):
    raise ThreadExit(cpu.r[3])


@hle("sys_ppu_thread_get_id")
def _thread_get_id(s, cpu):
    if a(cpu, 0):
        s.mem.w64(a(cpu, 0), s.current_tid())
    ret(cpu, 0)


@hle("sys_ppu_thread_once")
def _thread_once(s, cpu):
    once, opd = a(cpu, 0), a(cpu, 1)
    if s.mem.u32(once) == 0:
        s.mem.w32(once, 1)
        s.call_opd(opd)
    ret(cpu, 0)


@hle("sys_time_get_system_time")
def _systime(s, cpu):
    ret(cpu, s.clock_us)


@hle("sys_process_exit", "sys_game_process_exitspawn", "sys_game_process_exitspawn2")
def _proc_exit(s, cpu):
    s.log_line("menu called process exit (ignored)")
    raise ThreadExit(0)


@hle("sys_get_random_number")
def _rand(s, cpu):
    buf, n = a(cpu, 0), a(cpu, 1)
    s.mem.write(buf, s.rng.randbytes(n))
    ret(cpu, 0)


# ---------------------------------------------------------------- prx
@hle("sys_prx_get_my_module_id")
def _my_id(s, cpu):
    ret(cpu, 0x23000100)


SYSTEM_MODULE_PREFIXES = ("sys_", "cell", "sce", "libsysutil", "libfs", "libio", "libnet")


@hle("sys_prx_get_module_id_by_name")
def _id_by_name(s, cpu):
    """System libraries exist in every game process; other plugins (loaders, other menus) are not loaded."""
    name = s.mem.cstr(a(cpu, 0)) if a(cpu, 0) else ""
    s.log_line(f"sys_prx_get_module_id_by_name({name})")
    ret(cpu, 0x23000200 + (hash(name) & 0xF0) if name.startswith(SYSTEM_MODULE_PREFIXES) else 0x8001112E)


@hle("sys_prx_get_module_info", "sys_prx_stop_module", "sys_prx_unload_module", "sys_prx_load_module",
     "sys_prx_start_module", "sys_prx_register_library")
def _prx_misc(s, cpu):
    s.log_line(f"prx call {s.current_import} (ignored)")
    ret(cpu, 0)


# ---------------------------------------------------------------- sync (single-threaded semantics)
@hle("sys_lwmutex_create", "sys_lwmutex_destroy", "sys_lwmutex_lock", "sys_lwmutex_unlock", "sys_lwmutex_trylock",
     "sys_lwcond_create", "sys_lwcond_destroy", "sys_lwcond_signal", "sys_lwcond_signal_all",
     "sys_spinlock_initialize", "sys_spinlock_lock", "sys_spinlock_unlock", "sys_spinlock_trylock")
def _sync_ok(s, cpu):
    ret(cpu, 0)


@hle("sys_lwcond_wait")
def _lwcond_wait(s, cpu):
    raise Yield(wake_us=s.clock_us + 1000, result=0)


# ---------------------------------------------------------------- memory
@hle("_sys_malloc")
def _malloc(s, cpu):
    ret(cpu, s.heap.alloc(a(cpu, 0)))


@hle("_sys_memalign")
def _memalign(s, cpu):
    ret(cpu, s.heap.alloc(a(cpu, 1), max(16, a(cpu, 0))))


@hle("_sys_free")
def _free(s, cpu):
    s.heap.free(a(cpu, 0))
    ret(cpu, 0)


@hle("_sys_heap_create_heap")
def _heap_create(s, cpu):
    ret(cpu, 1)


@hle("_sys_heap_malloc")
def _heap_malloc(s, cpu):
    ret(cpu, s.heap.alloc(a(cpu, 1)))


@hle("_sys_heap_memalign")
def _heap_memalign(s, cpu):
    ret(cpu, s.heap.alloc(a(cpu, 2), max(16, a(cpu, 1))))


@hle("_sys_heap_free")
def _heap_free(s, cpu):
    s.heap.free(a(cpu, 1))
    ret(cpu, 0)


@hle("_sys_memset")
def _memset(s, cpu):
    d, v, n = a(cpu, 0), a(cpu, 1) & 0xFF, a(cpu, 2)
    if n:
        s.mem.write(d, bytes([v]) * n)
    ret(cpu, d)


@hle("_sys_memcpy", "_sys_memmove")
def _memcpy(s, cpu):
    d, src, n = a(cpu, 0), a(cpu, 1), a(cpu, 2)
    if n:
        s.mem.write(d, s.mem.read(src, n))
    ret(cpu, d)


@hle("_sys_memcmp")
def _memcmp(s, cpu):
    x, y = s.mem.read(a(cpu, 0), a(cpu, 2)), s.mem.read(a(cpu, 1), a(cpu, 2))
    ret(cpu, 0 if x == y else (-1 if x < y else 1))


@hle("_sys_memchr")
def _memchr(s, cpu):
    p, c, n = a(cpu, 0), a(cpu, 1) & 0xFF, a(cpu, 2)
    i = s.mem.read(p, n).find(bytes([c]))
    ret(cpu, 0 if i < 0 else p + i)


@hle("_sys_strlen")
def _strlen(s, cpu):
    ret(cpu, len(s.mem.cstr(a(cpu, 0), 0x100000)))


def _cmp(x, y):
    return 0 if x == y else (-1 if x < y else 1)


@hle("_sys_strcmp")
def _strcmp(s, cpu):
    ret(cpu, _cmp(s.mem.cstr(a(cpu, 0)).encode("latin1"), s.mem.cstr(a(cpu, 1)).encode("latin1")))


@hle("_sys_strncmp")
def _strncmp(s, cpu):
    n = a(cpu, 2)
    ret(cpu, _cmp(s.mem.cstr(a(cpu, 0), n).encode("latin1")[:n], s.mem.cstr(a(cpu, 1), n).encode("latin1")[:n]))


@hle("_sys_strcpy")
def _strcpy(s, cpu):
    d = a(cpu, 0)
    s.mem.write(d, s.mem.cstr(a(cpu, 1)).encode("latin1") + b"\0")
    ret(cpu, d)


@hle("_sys_strncpy")
def _strncpy(s, cpu):
    d, n = a(cpu, 0), a(cpu, 2)
    src = s.mem.cstr(a(cpu, 1), n).encode("latin1")[:n]
    s.mem.write(d, src + b"\0" * (n - len(src)))
    ret(cpu, d)


@hle("_sys_strcat")
def _strcat(s, cpu):
    d = a(cpu, 0)
    cur = s.mem.cstr(d).encode("latin1")
    s.mem.write(d + len(cur), s.mem.cstr(a(cpu, 1)).encode("latin1") + b"\0")
    ret(cpu, d)


@hle("_sys_strncat")
def _strncat(s, cpu):
    d, n = a(cpu, 0), a(cpu, 2)
    cur = s.mem.cstr(d).encode("latin1")
    s.mem.write(d + len(cur), s.mem.cstr(a(cpu, 1), n).encode("latin1")[:n] + b"\0")
    ret(cpu, d)


@hle("_sys_strchr", "_sys_strrchr")
def _strchr(s, cpu):
    p, c = a(cpu, 0), a(cpu, 1) & 0xFF
    txt = s.mem.cstr(p).encode("latin1") + b"\0"
    i = txt.rfind(bytes([c])) if s.current_import == "_sys_strrchr" else txt.find(bytes([c]))
    ret(cpu, 0 if i < 0 else p + i)


@hle("_sys_toupper")
def _toupper(s, cpu):
    c = a(cpu, 0) & 0xFF
    ret(cpu, c - 32 if 97 <= c <= 122 else c)


@hle("_sys_tolower")
def _tolower(s, cpu):
    c = a(cpu, 0) & 0xFF
    ret(cpu, c + 32 if 65 <= c <= 90 else c)


# ---------------------------------------------------------------- printf family
def _store(s, buf, data, limit=None):
    if limit is not None:
        if limit == 0:
            return
        data = data[:limit - 1]
    s.mem.write(buf, data + b"\0")


@hle("_sys_sprintf")
def _sprintf(s, cpu):
    out = format_guest(s.mem, a(cpu, 1), GprArgs(cpu, s.mem, 5))
    _store(s, a(cpu, 0), out)
    ret(cpu, len(out))


@hle("_sys_snprintf")
def _snprintf(s, cpu):
    out = format_guest(s.mem, a(cpu, 2), GprArgs(cpu, s.mem, 6))
    _store(s, a(cpu, 0), out, a(cpu, 1))
    ret(cpu, len(out))


@hle("_sys_vsprintf")
def _vsprintf(s, cpu):
    out = format_guest(s.mem, a(cpu, 1), VaListArgs(s.mem, a(cpu, 2)))
    _store(s, a(cpu, 0), out)
    ret(cpu, len(out))


@hle("_sys_vsnprintf")
def _vsnprintf(s, cpu):
    out = format_guest(s.mem, a(cpu, 2), VaListArgs(s.mem, a(cpu, 3)))
    _store(s, a(cpu, 0), out, a(cpu, 1))
    ret(cpu, len(out))


@hle("_sys_printf")
def _printf(s, cpu):
    out = format_guest(s.mem, a(cpu, 0), GprArgs(cpu, s.mem, 4))
    s.tty(out.decode("latin1"))
    ret(cpu, len(out))


@hle("console_write")
def _console_write(s, cpu):
    s.tty(s.mem.read(a(cpu, 0), a(cpu, 1)).decode("latin1"))
    ret(cpu, 0)


@hle("console_putc")
def _console_putc(s, cpu):
    s.tty(chr(a(cpu, 0) & 0xFF))
    ret(cpu, 0)


# ---------------------------------------------------------------- pad
CELL_PAD_LEN_CHANGE_DEFAULT = 8


@hle("cellPadInit")
def _pad_init(s, cpu):
    ret(cpu, 0)


@hle("cellPadEnd", "cellPadClearBuf", "cellPadSetPortSetting", "cellPadSetPressMode", "cellPadSetSensorMode",
     "cellPadSetActDirect", "cellKbInit", "cellKbEnd", "cellMouseInit", "cellMouseEnd")
def _pad_ok(s, cpu):
    ret(cpu, 0)


def write_pad_data(s, ptr, port=0):
    """CellPadData: s32 len; u16 button[64]. Words 2/3 = digital1/digital2, 4-7 = right x/y, left x/y."""
    st = s.pad if port == 0 else None
    words = [0] * 64
    if st is not None:
        words[0] = 0
        words[1] = (7 << 4) | 1         # CELL_PAD_CTRL_* status: connected
        words[2] = st.buttons.digital1
        words[3] = st.buttons.digital2
        words[4], words[5], words[6], words[7] = st.rx, st.ry, st.lx, st.ly
        for i in range(8, 20):
            words[i] = 0                # pressure (not modelled)
    s.mem.write(ptr, struct.pack(">i64H", 24 if st is not None else 0, *words))


@hle("cellPadGetData")
def _pad_get_data(s, cpu):
    write_pad_data(s, a(cpu, 1), a(cpu, 0))
    ret(cpu, 0)


@hle("cellPadGetInfo", "cellPadGetInfo2")
def _pad_info(s, cpu):
    p = a(cpu, 0)
    # CellPadInfo2: max_connect, now_connect, system_info, port_status[7], port_setting[7], device_capability[7], device_type[7]
    data = struct.pack(">III", 7, 1, 0) + struct.pack(">7I", 1, 0, 0, 0, 0, 0, 0) + bytes(4 * 21)
    s.mem.write(p, data)
    ret(cpu, 0)


@hle("cellKbRead", "cellMouseGetData", "cellKbGetInfo", "cellMouseGetInfo", "cellPadGetDataExtra",
     "cellPadGetCapabilityInfo", "cellPadGetRawData", "cellPadPeriphGetInfo")
def _pad_none(s, cpu):
    ret(cpu, 0)


# ---------------------------------------------------------------- sysutil
@hle("cellSysutilCheckCallback", "cellSysutilRegisterCallback", "cellSysutilUnregisterCallback",
     "cellScreenShotEnable", "cellScreenShotDisable", "cellVideoOutConfigure")
def _sysutil_ok(s, cpu):
    ret(cpu, 0)


@hle("cellMsgDialogOpen2", "cellMsgDialogOpen")
def _msg_dialog(s, cpu):
    msg = s.mem.cstr(a(cpu, 1)) if a(cpu, 1) else ""
    s.notify("dialog", msg)
    ret(cpu, 0)


@hle("cellMsgDialogClose", "cellMsgDialogAbort", "cellMsgDialogProgressBarInc", "cellMsgDialogProgressBarReset",
     "cellMsgDialogOpenErrorCode")
def _msg_dialog_misc(s, cpu):
    ret(cpu, 0)


@hle("cellMsgDialogProgressBarSetMsg")
def _msg_bar(s, cpu):
    s.notify("dialog", s.mem.cstr(a(cpu, 1)) if a(cpu, 1) else "")
    ret(cpu, 0)


@hle("cellVideoOutGetState")
def _video_state(s, cpu):
    # CellVideoOutState: u8 state, colorSpace, reserved[6]; CellVideoOutDisplayMode: u8 resolutionId(1=1080 2=720), ...
    s.mem.write(a(cpu, 2), bytes([0, 1, 0, 0, 0, 0, 0, 0, 2, 1, 0, 0, 2, 0, 0, 0]))
    ret(cpu, 0)


@hle("cellVideoOutGetResolution")
def _video_res(s, cpu):
    rid = a(cpu, 0) & 0xFF
    w, h = {1: (1920, 1080), 2: (1280, 720), 4: (720, 480), 5: (720, 576)}.get(rid, (1280, 720))
    s.mem.write(a(cpu, 1), struct.pack(">HH", w, h))
    ret(cpu, 0)


@hle("cellSysutilGetSystemParamInt")
def _sysparam_int(s, cpu):
    s.mem.w32(a(cpu, 1), 1)
    ret(cpu, 0)


@hle("cellSysutilGetSystemParamString")
def _sysparam_str(s, cpu):
    s.mem.write(a(cpu, 1), b"GugaView\0")
    ret(cpu, 0)


@hle("cellOskDialogLoadAsync", "cellOskDialogUnloadAsync", "cellOskDialogGetSize", "cellOskDialogSetKeyLayoutOption",
     "cellOskDialogSetLayoutMode", "cellOskDialogAbort", "cellOskDialogGetInputText", "cellOskDialogAddSupportLanguage",
     "cellAudioOutGetState")
def _osk(s, cpu):
    s.log_line(f"{s.current_import} (on-screen keyboard not emulated)")
    ret(cpu, 0)


@hle("cellSysmoduleLoadModule", "cellSysmoduleUnloadModule", "cellSysmoduleInitialize", "cellSysmoduleFinalize")
def _sysmodule(s, cpu):
    ret(cpu, 0)


@hle("cellSysmoduleIsLoaded")
def _sysmodule_loaded(s, cpu):
    ret(cpu, 0)


# ---------------------------------------------------------------- network / NP: offline
@hle("socket")
def _socket(s, cpu):
    ret(cpu, 0xFFFFFFFF)       # -1: no network in the previewer


@hle("connect", "send", "sendto", "recv", "recvfrom", "bind", "listen", "accept", "setsockopt", "getsockopt",
     "shutdown", "socketselect", "socketpoll", "recvmsg", "sendmsg")
def _net_fail(s, cpu):
    ret(cpu, 0xFFFFFFFF)


@hle("socketclose", "sys_net_initialize_network_ex", "sys_net_finalize_network")
def _net_ok(s, cpu):
    ret(cpu, 0)


@hle("gethostbyname", "gethostbyaddr")
def _gethost(s, cpu):
    s.log_line(f"{s.current_import}({s.mem.cstr(a(cpu, 0)) if s.current_import == 'gethostbyname' else ''}) -> offline")
    ret(cpu, 0)


@hle("inet_addr")
def _inet_addr(s, cpu):
    try:
        parts = [int(x) for x in s.mem.cstr(a(cpu, 0)).split(".")]
        ret(cpu, struct.unpack(">I", bytes(parts))[0])
    except Exception:  # noqa: BLE001
        ret(cpu, 0xFFFFFFFF)


@hle("_sys_net_errno_loc")
def _errno_loc(s, cpu):
    ret(cpu, s.errno_addr)


@hle("cellNetCtlGetInfo", "cellNetCtlGetState")
def _netctl(s, cpu):
    ret(cpu, 0x80130106)          # not connected


@hle("sceNpManagerGetStatus")
def _np_status(s, cpu):
    s.mem.w32(a(cpu, 0), 0)       # SCE_NP_MANAGER_STATUS_OFFLINE
    ret(cpu, 0)


@hle("sceNpManagerGetOnlineId", "sceNpManagerGetNpId", "sceNpManagerGetOnlineName")
def _np_id(s, cpu):
    s.mem.write(a(cpu, 0), s.player_name.encode()[:16].ljust(20, b"\0"))
    ret(cpu, 0)


# ---------------------------------------------------------------- file system (virtual /dev_hdd0)
@hle("cellFsOpen")
def _fs_open(s, cpu):
    path, flags, fd_p = s.mem.cstr(a(cpu, 0)), a(cpu, 1), a(cpu, 2)
    fd, err = s.fs.open(path, flags)
    if fd is None:
        ret(cpu, err)
        return
    s.mem.w32(fd_p, fd)
    ret(cpu, 0)


@hle("cellFsClose")
def _fs_close(s, cpu):
    ret(cpu, s.fs.close(a(cpu, 0)))


@hle("cellFsRead")
def _fs_read(s, cpu):
    fd, buf, n, nread_p = a(cpu, 0), a(cpu, 1), a(cpu, 2), a(cpu, 3)
    data = s.fs.read(fd, n)
    if data is None:
        ret(cpu, EBADF)
        return
    if data:
        s.mem.write(buf, data)
    if nread_p:
        s.mem.w64(nread_p, len(data))
    ret(cpu, 0)


@hle("cellFsWrite")
def _fs_write(s, cpu):
    fd, buf, n, nw_p = a(cpu, 0), a(cpu, 1), a(cpu, 2), a(cpu, 3)
    ok = s.fs.write(fd, s.mem.read(buf, n) if n else b"")
    if nw_p:
        s.mem.w64(nw_p, n if ok else 0)
    ret(cpu, 0 if ok else EBADF)


@hle("cellFsLseek")
def _fs_lseek(s, cpu):
    fd, off, whence, pos_p = a(cpu, 0), cpu.r[4], a(cpu, 2), a(cpu, 3)
    off = off - (1 << 64) if off >> 63 else off
    pos = s.fs.seek(fd, off, whence)
    if pos is None:
        ret(cpu, EBADF)
        return
    if pos_p:
        s.mem.w64(pos_p, pos)
    ret(cpu, 0)


def _write_stat(s, ptr, st):
    # CellFsStat: s32 mode, s32 uid, s32 gid, s64 atime, mtime, ctime, u64 size, u64 blksize
    mode = (0o040777 if os.path.isdir(st) else 0o100666)
    size = 0 if os.path.isdir(st) else os.path.getsize(st)
    s.mem.write(ptr, struct.pack(">iiiqqqQQ", mode, 0, 0, 0, 0, 0, size, 512))


@hle("cellFsStat")
def _fs_stat(s, cpu):
    host = s.fs.host(s.mem.cstr(a(cpu, 0)))
    if host is None or not os.path.exists(host):
        ret(cpu, ENOENT)
        return
    _write_stat(s, a(cpu, 1), host)
    ret(cpu, 0)


@hle("cellFsFstat")
def _fs_fstat(s, cpu):
    host = s.fs.fd_path(a(cpu, 0))
    if host is None:
        ret(cpu, EBADF)
        return
    _write_stat(s, a(cpu, 1), host)
    ret(cpu, 0)


@hle("cellFsMkdir")
def _fs_mkdir(s, cpu):
    ret(cpu, s.fs.mkdir(s.mem.cstr(a(cpu, 0))))


@hle("cellFsUnlink", "cellFsRmdir")
def _fs_unlink(s, cpu):
    ret(cpu, s.fs.unlink(s.mem.cstr(a(cpu, 0))))


@hle("cellFsRename")
def _fs_rename(s, cpu):
    ret(cpu, s.fs.rename(s.mem.cstr(a(cpu, 0)), s.mem.cstr(a(cpu, 1))))


@hle("cellFsChmod", "cellFsFsync", "cellFsUtime", "cellFsTruncate", "cellFsFtruncate")
def _fs_ok(s, cpu):
    ret(cpu, 0)


@hle("cellFsOpendir")
def _fs_opendir(s, cpu):
    fd, err = s.fs.opendir(s.mem.cstr(a(cpu, 0)))
    if fd is None:
        ret(cpu, err)
        return
    s.mem.w32(a(cpu, 1), fd)
    ret(cpu, 0)


@hle("cellFsReaddir")
def _fs_readdir(s, cpu):
    fd, ent, nread_p = a(cpu, 0), a(cpu, 1), a(cpu, 2)
    e = s.fs.readdir(fd)
    if e is False:
        ret(cpu, EBADF)
        return
    if e is None:
        s.mem.w64(nread_p, 0)
    else:
        name, isdir = e
        nb = name.encode("latin1")[:255]
        # CellFsDirent: u8 d_type (1 dir, 2 regular), u8 d_namlen, char d_name[256]
        s.mem.write(ent, bytes([1 if isdir else 2, len(nb)]) + nb + b"\0")
        s.mem.w64(nread_p, 258)
    ret(cpu, 0)


@hle("cellFsClosedir")
def _fs_closedir(s, cpu):
    ret(cpu, s.fs.close(a(cpu, 0)))


@hle("cellFsGetFreeSize")
def _fs_free(s, cpu):
    s.mem.w32(a(cpu, 1), 4096)
    s.mem.w64(a(cpu, 2), 1 << 20)
    ret(cpu, 0)


@hle("cellFsGetDirectoryEntries")
def _fs_get_entries(s, cpu):
    fd, buf, size, n_p = a(cpu, 0), a(cpu, 1), a(cpu, 2), a(cpu, 3)
    # CellFsDirectoryEntry: CellFsStat (0x34 padded to 0x38?) + CellFsDirent. Return one entry at a time.
    e = s.fs.readdir(fd)
    if e is False:
        ret(cpu, EBADF)
        return
    if e is None:
        s.mem.w32(n_p, 0)
        ret(cpu, 0)
        return
    name, isdir = e
    stat = struct.pack(">iiiqqqQQ", 0o040777 if isdir else 0o100666, 0, 0, 0, 0, 0, 0, 512)
    nb = name.encode("latin1")[:255]
    s.mem.write(buf, stat + bytes([1 if isdir else 2, len(nb)]) + nb + b"\0")
    s.mem.w32(n_p, 1)
    ret(cpu, 0)


def resolve_name(library, n):
    return name_of(n, library)


__all__ = ["HANDLERS", "nid", "resolve_name", "write_pad_data"]
