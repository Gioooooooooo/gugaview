"""lv2 syscalls used by menus: process/thread/time, tty, sys_dbg process memory, Cobra/PS3MAPI syscall 8."""
import struct

from .threads import Yield, ThreadExit

M32 = 0xFFFFFFFF
PS3MAPI = 0x7777
PS3MAPI_GET_PROC_MEM = 0x31
PS3MAPI_SET_PROC_MEM = 0x32
PS3MAPI_GET_CORE_VERSION = 0x11
PS3MAPI_GET_FW_VERSION = 0x14
PID = 0x01000300
ENOSYS = 0x80010003


def handle(s, cpu):
    n = cpu.r[11] & 0xFFFF
    r = cpu.r
    s.syscall_counts[n] = s.syscall_counts.get(n, 0) + 1
    if n == 1:                                     # sys_process_getpid
        r[3] = PID
    elif n == 8:                                   # Cobra / PS3MAPI
        r[3] = _syscall8(s, cpu)
    elif n == 41:                                  # sys_ppu_thread_exit
        raise ThreadExit(r[3])
    elif n == 43:                                  # sys_ppu_thread_yield
        r[3] = 0
        s.maybe_yield(0)
    elif n == 48:                                  # sys_ppu_thread_get_id (ppu_thread_t*)
        s.mem.w64(r[3] & M32, s.current_tid())
        r[3] = 0
    elif n == 141:                                 # sys_timer_usleep(us)
        us = cpu_arg(cpu, 0)
        r[3] = 0
        s.maybe_yield(us)
    elif n == 142:                                 # sys_timer_sleep(s)
        sec = cpu_arg(cpu, 0)
        r[3] = 0
        s.maybe_yield(sec * 1_000_000)
    elif n == 144:                                 # sys_time_get_timezone(timezone*, summertime*)
        s.mem.w32(r[3] & M32, 0)
        s.mem.w32(r[4] & M32, 0)
        r[3] = 0
    elif n == 145:                                 # sys_time_get_current_time(sec*, nsec*)
        us = s.wall_epoch_us + s.clock_us
        s.mem.w64(r[3] & M32, us // 1_000_000)
        s.mem.w64(r[4] & M32, (us % 1_000_000) * 1000)
        r[3] = 0
    elif n == 147:                                 # sys_time_get_timebase_frequency
        r[3] = 79_800_000
    elif n == 383:                                 # sys_game_get_temperature(id, u32* temp)
        s.mem.w32(r[4] & M32, (61 if (r[3] & M32) == 0 else 58) << 24)   # degrees C in the top byte
        r[3] = 0
    elif n == 403:                                 # sys_tty_write(ch, buf, len, *written)
        txt = s.mem.read(r[4] & M32, r[5] & M32).decode("latin1")
        s.tty(txt)
        if r[6] & M32:
            s.mem.w32(r[6] & M32, r[5] & M32)
        r[3] = 0
    elif n == 904:                                 # sys_dbg_read_process_memory(pid, addr, size, buf)
        addr, size, buf = r[4] & M32, r[5] & M32, r[6] & M32
        s.mem.write(buf, s.mem.read(addr, size))
        r[3] = 0
    elif n == 905:                                 # sys_dbg_write_process_memory(pid, addr, size, data)
        addr, size, data = r[4] & M32, r[5] & M32, r[6] & M32
        s.game_write(addr, s.mem.read(data, size), via="syscall 905")
        r[3] = 0
    elif n in (348, 349, 350, 352):               # sys_memory_allocate/free/... (rare in menus)
        if n == 348:
            addr = s.heap.alloc(r[3] & M32, 0x10000)
            s.mem.w32(r[5] & M32, addr)
        r[3] = 0
    else:
        s.warn_once(f"syscall {n} not emulated (returned ENOSYS)")
        r[3] = ENOSYS


def cpu_arg(cpu, i, keep=False):
    return cpu.r[3 + i] & M32


def _syscall8(s, cpu):
    r = cpu.r
    op = r[3] & M32
    if op != PS3MAPI:
        s.warn_once(f"syscall 8 opcode {op:#x} not emulated")
        return 0
    sub = r[4] & M32
    if sub == PS3MAPI_SET_PROC_MEM:                # (pid, addr, buf, size)
        addr, buf, size = r[6] & M32, r[7] & M32, r[8] & M32
        s.game_write(addr, s.mem.read(buf, size), via="ps3mapi")
        return 0
    if sub == PS3MAPI_GET_PROC_MEM:
        addr, buf, size = r[6] & M32, r[7] & M32, r[8] & M32
        s.mem.write(buf, s.mem.read(addr, size))
        return 0
    if sub == PS3MAPI_GET_CORE_VERSION:
        return 0x0123
    if sub == PS3MAPI_GET_FW_VERSION:
        return 0x0491
    s.warn_once(f"PS3MAPI sub-op {sub:#x} not emulated")
    return 0
