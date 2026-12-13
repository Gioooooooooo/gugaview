"""High-level emulation of the xboxkrnl.exe / xam.xex exports a mod menu plugin uses.

Handlers take (session, cpu): arguments in r3..r10 (f1.. for floats), result in r3. A handler may raise Yield
(threads/sleep) or ThreadExit. Anything not listed returns 0 and is reported once per name.
Argument conventions follow the Xbox 360 ABI (PPC64 style): every argument takes the next 8-byte parameter slot;
integer slots 0..7 are r3..r10, float arguments go to f1..f13 and still use up their slot; slots 8+ live at
r1 + 0x50 + 8*(n - 8) (a 32-bit value in the low word, i.e. at r1 + 0x54 + 8*(n - 8)).
"""
from __future__ import annotations

import hashlib
import struct

from ..printf import format_guest
from ..threads import ThreadExit, Yield

M32 = 0xFFFFFFFF
M64 = 0xFFFFFFFFFFFFFFFF

STATUS_SUCCESS = 0
STATUS_UNSUCCESSFUL = 0xC0000001
STATUS_NOT_IMPLEMENTED = 0xC0000002
STATUS_INVALID_HANDLE = 0xC0000008
STATUS_NO_MEMORY = 0xC0000017
STATUS_OBJECT_NAME_NOT_FOUND = 0xC0000034
STATUS_TIMEOUT = 0x00000102
STATUS_PENDING = 0x00000103
ERROR_SUCCESS = 0
ERROR_DEVICE_NOT_CONNECTED = 0x48F
ERROR_EMPTY = 0x10D2
ERROR_FUNCTION_FAILED = 0x65B
ERROR_ACCESS_DENIED = 5

HANDLERS = {}
VARIABLES = {}


def export(*names):
    def deco(fn):
        for n in names:
            HANDLERS[n] = fn
        return fn
    return deco


def variable(*names):
    def deco(fn):
        for n in names:
            VARIABLES[n] = fn
        return fn
    return deco


class GprArgs360:
    """Varargs on the 360: r[first..10], then 8-byte slots at r1 + 0x54."""

    def __init__(self, cpu, mem, first_reg):
        self.cpu, self.mem, self.k = cpu, mem, first_reg - 3

    def next(self):
        k = self.k
        self.k += 1
        if k < 8:
            return self.cpu.r[3 + k] & M64
        return self.mem.u64((self.cpu.r[1] + 0x50 + 8 * (k - 8)) & M32)     # 8-byte slots from r1 + 0x50

    def next_double(self):
        return struct.unpack(">d", struct.pack(">Q", self.next()))[0]


class VaList360:
    def __init__(self, mem, ptr):
        self.mem, self.p = mem, ptr & M32

    def next(self):
        v = self.mem.u64(self.p)
        self.p += 8
        return v

    def next_double(self):
        return struct.unpack(">d", struct.pack(">Q", self.next()))[0]


def arg32(s, cpu, n):
    """n-th integer argument (0-based) as u32."""
    if n < 8:
        return cpu.r[3 + n] & M32
    return s.mem.u32((cpu.r[1] + 0x54 + 8 * (n - 8)) & M32)          # low word of the slot at r1 + 0x50


def ret(cpu, v):
    cpu.r[3] = v & M64


def _wstr(mem, a, maxlen=512):
    out = []
    for i in range(maxlen):
        c = mem.u16(a + 2 * i)
        if c == 0:
            break
        out.append(chr(c))
    return "".join(out)


def _ansi_string(mem, p):
    """ANSI_STRING {u16 Length, u16 MaximumLength, char* Buffer} -> str."""
    if not p:
        return ""
    n, _mx, buf = struct.unpack(">HHI", mem.read(p, 8))
    return mem.read(buf, n).decode("latin1", "replace") if buf and n else ""


# ====================================================================== debug output
@export("DbgPrint")
def dbg_print(s, cpu):
    out = format_guest(s.mem, cpu.r[3] & M32, GprArgs360(cpu, s.mem, 4))
    s.tty(out.decode("latin1", "replace"))
    ret(cpu, 0)


@export("sprintf", "RtlSprintf")
def k_sprintf(s, cpu):
    out = format_guest(s.mem, cpu.r[4] & M32, GprArgs360(cpu, s.mem, 5))
    s.mem.write(cpu.r[3] & M32, out + b"\0")
    ret(cpu, len(out))


@export("_snprintf", "RtlSnprintf")
def k_snprintf(s, cpu):
    buf, n = cpu.r[3] & M32, cpu.r[4] & M32
    out = format_guest(s.mem, cpu.r[5] & M32, GprArgs360(cpu, s.mem, 6))
    if n:
        s.mem.write(buf, out[:n - 1] + b"\0" if len(out) >= n else out + b"\0")
    ret(cpu, len(out) if len(out) < n else M32)


@export("vsprintf", "RtlVsprintf")
def k_vsprintf(s, cpu):
    out = format_guest(s.mem, cpu.r[4] & M32, VaList360(s.mem, cpu.r[5]))
    s.mem.write(cpu.r[3] & M32, out + b"\0")
    ret(cpu, len(out))


@export("_vsnprintf", "RtlVsnprintf")
def k_vsnprintf(s, cpu):
    buf, n = cpu.r[3] & M32, cpu.r[4] & M32
    out = format_guest(s.mem, cpu.r[5] & M32, VaList360(s.mem, cpu.r[6]))
    if n:
        s.mem.write(buf, out[:n - 1] + b"\0" if len(out) >= n else out + b"\0")
    ret(cpu, len(out) if len(out) < n else M32)


@export("DbgBreakPoint", "DbgBreakPointWithStatus")
def dbg_break(s, cpu):
    s.warn_once("menu hit DbgBreakPoint (ignored)")
    ret(cpu, 0)


@export("KeBugCheck", "KeBugCheckEx")
def bugcheck(s, cpu):
    raise ThreadExit(0xDEAD)


@export("HalReturnToFirmware", "XamLoaderTerminateTitle", "ExTerminateTitleProcess")
def return_to_dash(s, cpu):
    s.notify("system", "menu asked the console to leave the game / reboot (ignored)")
    raise ThreadExit(0)


# ====================================================================== threads and time
@export("ExCreateThread")
def ex_create_thread(s, cpu):
    p_handle, stack_size, p_tid = arg32(s, cpu, 0), arg32(s, cpu, 1), arg32(s, cpu, 2)
    startup, start, param, flags = arg32(s, cpu, 3), arg32(s, cpu, 4), arg32(s, cpu, 5), arg32(s, cpu, 6)
    t = s.create_thread360(start, param, stack_size, startup=startup, suspended=bool(flags & 1))
    if p_handle:
        s.mem.w32(p_handle, t.handle)
    if p_tid:
        s.mem.w32(p_tid, t.tid)
    ret(cpu, STATUS_SUCCESS)


@export("ExTerminateThread")
def ex_terminate_thread(s, cpu):
    raise ThreadExit(cpu.r[3] & M32)


@export("NtResumeThread", "NtAlertResumeThread")
def nt_resume_thread(s, cpu):
    t = s.thread_by_handle(cpu.r[3] & M32)
    prev = 0
    if t is not None:
        prev = 1 if t.state == "suspended" else 0
        s.resume_thread(t)
    if cpu.r[4] & M32:
        s.mem.w32(cpu.r[4] & M32, prev)
    ret(cpu, STATUS_SUCCESS if t else STATUS_INVALID_HANDLE)


@export("KeResumeThread")
def ke_resume_thread(s, cpu):
    t = s.thread_by_kthread(cpu.r[3] & M32)
    if t is not None:
        s.resume_thread(t)
    ret(cpu, 0)


@export("NtSuspendThread", "KeSuspendThread")
def suspend_thread(s, cpu):
    ret(cpu, STATUS_SUCCESS)


@export("KeSetAffinityThread", "KeSetBasePriorityThread", "KeQueryBasePriorityThread", "KeSetPriorityThread",
        "KeSetDisableBoostThread", "KeSetCurrentStackPointers", "NtSetInformationThread", "KeAlertThread")
def thread_setting(s, cpu):
    ret(cpu, 0)


@export("KeDelayExecutionThread")
def ke_delay(s, cpu):
    p = cpu.r[5] & M32
    interval = struct.unpack(">q", s.mem.read(p, 8))[0] if p else 0
    us = (-interval) // 10 if interval < 0 else 1000
    s.maybe_yield(max(us, 50))
    ret(cpu, STATUS_SUCCESS)


@export("NtYieldExecution")
def nt_yield(s, cpu):
    s.maybe_yield(50)
    ret(cpu, STATUS_SUCCESS)


@export("KeQuerySystemTime")
def ke_query_system_time(s, cpu):
    if cpu.r[3] & M32:
        s.mem.w64(cpu.r[3] & M32, s.filetime())
    ret(cpu, 0)


@export("KeQueryPerformanceFrequency")
def ke_qpf(s, cpu):
    ret(cpu, 50_000_000)


@export("KeQueryInterruptTime")
def ke_qit(s, cpu):
    ret(cpu, s.clock_us * 10)


@export("KeGetCurrentProcessType")
def ke_get_process_type(s, cpu):
    ret(cpu, 1)                                     # title process


@export("KeRaiseIrqlToDpcLevel", "KfRaiseIrql", "KfLowerIrql", "KeEnterCriticalRegion", "KeLeaveCriticalRegion",
        "KfAcquireSpinLock", "KfReleaseSpinLock", "KeAcquireSpinLockAtRaisedIrql", "KeReleaseSpinLockFromRaisedIrql",
        "RtlInitializeCriticalSection", "RtlInitializeCriticalSectionAndSpinCount", "RtlEnterCriticalSection",
        "RtlLeaveCriticalSection", "RtlDeleteCriticalSection", "KeInitializeSemaphore", "KeInitializeMutant",
        "KeInitializeDpc", "KeInitializeTimerEx", "KeFlushCacheRange", "KeSweepIcacheRange", "KeSweepDcacheRange",
        "ExInitializeReadWriteLock", "ExAcquireReadWriteLockExclusive", "ExAcquireReadWriteLockShared",
        "ExReleaseReadWriteLock", "KeInitializeApc", "KeInsertQueueApc")
def nop0(s, cpu):
    ret(cpu, 0)


@export("RtlTryEnterCriticalSection")
def try_enter(s, cpu):
    ret(cpu, 1)


# ----------------------------------------------------------------- events / waits
@export("KeInitializeEvent")
def ke_init_event(s, cpu):
    ev = cpu.r[3] & M32
    if ev:
        s.mem.w8(ev, cpu.r[4] & 1)                  # type
        s.mem.w32(ev + 4, cpu.r[5] & 1)             # signal state
    ret(cpu, 0)


@export("KeSetEvent", "KePulseEvent")
def ke_set_event(s, cpu):
    ev = cpu.r[3] & M32
    if ev:
        s.mem.w32(ev + 4, 1)
    ret(cpu, 0)


@export("KeResetEvent")
def ke_reset_event(s, cpu):
    ev = cpu.r[3] & M32
    if ev:
        s.mem.w32(ev + 4, 0)
    ret(cpu, 0)


@export("NtCreateEvent")
def nt_create_event(s, cpu):
    h = s.new_handle({"type": "event", "signaled": bool(cpu.r[6] & 1), "manual": (cpu.r[5] & 1) == 0})
    s.mem.w32(cpu.r[3] & M32, h)
    ret(cpu, STATUS_SUCCESS)


@export("NtSetEvent", "NtPulseEvent")
def nt_set_event(s, cpu):
    o = s.handles.get(cpu.r[3] & M32)
    if o is not None:
        o["signaled"] = True
    ret(cpu, STATUS_SUCCESS)


@export("NtClearEvent")
def nt_clear_event(s, cpu):
    o = s.handles.get(cpu.r[3] & M32)
    if o is not None:
        o["signaled"] = False
    ret(cpu, STATUS_SUCCESS)


@export("NtCreateSemaphore", "NtCreateMutant", "NtCreateTimer")
def nt_create_obj(s, cpu):
    h = s.new_handle({"type": "sync", "signaled": True})
    s.mem.w32(cpu.r[3] & M32, h)
    ret(cpu, STATUS_SUCCESS)


@export("NtReleaseSemaphore", "NtReleaseMutant", "NtSetTimerEx", "NtCancelTimer")
def nt_release(s, cpu):
    ret(cpu, STATUS_SUCCESS)


def _wait(s, cpu, handle, timeout_ptr, kernel_obj=False):
    if kernel_obj:
        if handle and s.mem.is_mapped(handle + 4, 4) and s.mem.u32(handle + 4):
            return STATUS_SUCCESS
    else:
        o = s.handles.get(handle)
        if o is None:
            return STATUS_SUCCESS
        if o.get("type") == "thread":
            t = o["thread"]
            if t.state in ("exited", "faulted"):
                return STATUS_SUCCESS
        elif o.get("signaled", True):
            if o.get("type") == "event" and not o.get("manual"):
                o["signaled"] = False
            return STATUS_SUCCESS
    timeout = None
    if timeout_ptr:
        timeout = struct.unpack(">q", s.mem.read(timeout_ptr, 8))[0]
    if timeout == 0:
        return STATUS_TIMEOUT
    wait_us = (-timeout) // 10 if timeout and timeout < 0 else 16_667
    s.maybe_yield(max(50, min(wait_us, 100_000)))
    return STATUS_TIMEOUT if timeout else STATUS_SUCCESS


@export("NtWaitForSingleObjectEx")
def nt_wait(s, cpu):
    ret(cpu, _wait(s, cpu, cpu.r[3] & M32, cpu.r[6] & M32))


@export("KeWaitForSingleObject")
def ke_wait(s, cpu):
    ret(cpu, _wait(s, cpu, cpu.r[3] & M32, cpu.r[7] & M32, kernel_obj=True))


@export("NtWaitForMultipleObjectsEx", "KeWaitForMultipleObjects")
def wait_multi(s, cpu):
    s.maybe_yield(16_667)
    ret(cpu, STATUS_SUCCESS)


@export("NtClose")
def nt_close(s, cpu):
    s.handles.pop(cpu.r[3] & M32, None) if s.handles.get(cpu.r[3] & M32, {}).get("type") != "thread" else None
    ret(cpu, STATUS_SUCCESS)


@export("ObReferenceObjectByHandle")
def ob_ref_by_handle(s, cpu):
    h, out = cpu.r[3] & M32, cpu.r[5] & M32
    o = s.handles.get(h)
    if h == 0xFFFFFFFE and s.cur is not None:      # NtCurrentThread()
        o = {"type": "thread", "thread": s.cur}
    if o is None:
        ret(cpu, STATUS_INVALID_HANDLE)
        return
    obj = o["thread"].kthread if o.get("type") == "thread" else o.setdefault("ptr", s.kalloc(0x40))
    if out:
        s.mem.w32(out, obj)
    ret(cpu, STATUS_SUCCESS)


@export("ObDereferenceObject", "ObReferenceObject")
def ob_deref(s, cpu):
    ret(cpu, 0)


# ----------------------------------------------------------------- TLS
@export("KeTlsAlloc")
def ke_tls_alloc(s, cpu):
    s.tls_next += 1
    ret(cpu, s.tls_next - 1)


@export("KeTlsFree")
def ke_tls_free(s, cpu):
    ret(cpu, 1)


@export("KeTlsGetValue")
def ke_tls_get(s, cpu):
    t = s.cur
    ret(cpu, s.mem.u32(t.tls_dynamic + 4 * (cpu.r[3] & 0x3FF)) if t else 0)


@export("KeTlsSetValue")
def ke_tls_set(s, cpu):
    t = s.cur
    if t:
        s.mem.w32(t.tls_dynamic + 4 * (cpu.r[3] & 0x3FF), cpu.r[4] & M32)
    ret(cpu, 1)


# ====================================================================== memory
@export("MmIsAddressValid")
def mm_is_address_valid(s, cpu):
    ret(cpu, 1 if s.address_valid(cpu.r[3] & M32) else 0)


@export("MmAllocatePhysicalMemoryEx", "MmAllocatePhysicalMemory")
def mm_alloc_phys(s, cpu):
    ret(cpu, s.heap.alloc(max(16, cpu.r[4] & M32), 0x1000))      # (flags, size, protect, ...)


@export("MmFreePhysicalMemory")
def mm_free_phys(s, cpu):
    s.heap.free(cpu.r[4] & M32)                                    # (type, address)
    ret(cpu, 0)


@export("ExFreePool", "XamFree")
def ex_free_pool(s, cpu):
    s.heap.free(cpu.r[3] & M32)
    ret(cpu, 0)


@export("ExAllocatePool")
def ex_alloc_pool(s, cpu):
    ret(cpu, s.heap.alloc(max(16, cpu.r[3] & M32)))


@export("ExAllocatePoolWithTag")
def ex_alloc_pool_tag(s, cpu):
    ret(cpu, s.heap.alloc(max(16, cpu.r[3] & M32)))


@export("ExAllocatePoolTypeWithTag")
def ex_alloc_pool_type(s, cpu):
    ret(cpu, s.heap.alloc(max(16, cpu.r[3] & M32)))


@export("ExQueryPoolBlockSize")
def ex_pool_size(s, cpu):
    ret(cpu, s.heap.sizes.get(cpu.r[3] & M32, 0))


@export("NtAllocateVirtualMemory")
def nt_alloc_vm(s, cpu):
    p_base, p_size = cpu.r[3] & M32, cpu.r[4] & M32
    size = s.mem.u32(p_size) if p_size else 0x10000
    base = s.mem.u32(p_base) if p_base else 0
    if not base or not s.mem.is_mapped(base, size):
        base = s.heap.alloc(max(16, size), 0x1000)
    s.mem.w32(p_base, base)
    s.mem.w32(p_size, (size + 0xFFF) & ~0xFFF)
    ret(cpu, STATUS_SUCCESS)


@export("NtFreeVirtualMemory")
def nt_free_vm(s, cpu):
    p_base = cpu.r[3] & M32
    if p_base:
        s.heap.free(s.mem.u32(p_base))
    ret(cpu, STATUS_SUCCESS)


@export("NtQueryVirtualMemory")
def nt_query_vm(s, cpu):
    ret(cpu, STATUS_UNSUCCESSFUL)


@export("MmQueryAddressProtect")
def mm_query_protect(s, cpu):
    ret(cpu, 0x40 if s.address_valid(cpu.r[3] & M32) else 0)     # PAGE_EXECUTE_READWRITE


@export("MmSetAddressProtect")
def mm_set_protect(s, cpu):
    ret(cpu, 0)


@export("MmGetPhysicalAddress")
def mm_get_phys(s, cpu):
    ret(cpu, cpu.r[3] & 0x1FFFFFFF)


@export("MmQueryStatistics")
def mm_stats(s, cpu):
    ret(cpu, STATUS_UNSUCCESSFUL)


@export("XamAlloc")
def xam_alloc(s, cpu):
    a = s.heap.alloc(max(16, cpu.r[4] & M32))
    if cpu.r[5] & M32:
        s.mem.w32(cpu.r[5] & M32, a)
    ret(cpu, 0)


@export("GetProcessHeap")
def get_process_heap(s, cpu):
    """The process heap: plugins that link XAPI's RtlAllocateHeap statically walk it themselves, so it must be a
    real RtlCreateHeap heap. Their CRT start-up creates one (NtAllocateVirtualMemory'd region with the heap
    signature 0xEEFFEEFF at +0x10) before the first malloc: the first such heap is returned."""
    h = getattr(s, "process_heap", 0)
    if not h:
        for a in sorted(s.heap.sizes):
            if a & 0xFFF == 0 and s.heap.sizes[a] >= 0x1000 and s.mem.u32(a + 0x10) == 0xEEFFEEFF:
                h = s.process_heap = a
                break
        else:
            s.warn_once("GetProcessHeap: no RtlCreateHeap heap in the process yet (returned 0)")
    ret(cpu, h)


@export("GetCurrentThreadId")
def get_current_thread_id(s, cpu):
    ret(cpu, s.cur.tid if s.cur is not None else 0x10)


@export("OutputDebugStringA")
def output_debug_string(s, cpu):
    a = cpu.r[3] & M32
    s.tty(s.mem.cstr(a, 1024) if a else "")
    ret(cpu, 0)


@export("RtlCompareMemory")
def rtl_compare_memory(s, cpu):
    a, b, n = cpu.r[3] & M32, cpu.r[4] & M32, cpu.r[5] & M32
    da, db = s.mem.read(a, n), s.mem.read(b, n)
    i = 0
    while i < n and da[i] == db[i]:
        i += 1
    ret(cpu, i)


@export("RtlCompareMemoryUlong")
def rtl_compare_ulong(s, cpu):
    a, n, val = cpu.r[3] & M32, cpu.r[4] & M32, cpu.r[5] & M32
    i = 0
    while i + 4 <= n and s.mem.u32(a + i) == val:
        i += 4
    ret(cpu, i)


@export("RtlFillMemoryUlong")
def rtl_fill_ulong(s, cpu):
    a, n, val = cpu.r[3] & M32, cpu.r[4] & M32, cpu.r[5] & M32
    s.mem.write(a, struct.pack(">I", val) * (n // 4))
    ret(cpu, 0)


# ====================================================================== strings
@export("RtlInitAnsiString")
def rtl_init_ansi(s, cpu):
    dst, src = cpu.r[3] & M32, cpu.r[4] & M32
    n = len(s.mem.cstr(src).encode("latin1")) if src else 0
    s.mem.write(dst, struct.pack(">HHI", n, n + 1 if src else 0, src))
    ret(cpu, 0)


@export("RtlInitUnicodeString")
def rtl_init_unicode(s, cpu):
    dst, src = cpu.r[3] & M32, cpu.r[4] & M32
    n = len(_wstr(s.mem, src)) * 2 if src else 0
    s.mem.write(dst, struct.pack(">HHI", n, n + 2 if src else 0, src))
    ret(cpu, 0)


@export("RtlFreeAnsiString", "RtlFreeUnicodeString")
def rtl_free_string(s, cpu):
    ret(cpu, 0)


@export("RtlUnicodeToMultiByteN")
def rtl_u2mb(s, cpu):
    dst, dmax, p_out, src, slen = (cpu.r[i] & M32 for i in range(3, 8))
    txt = "".join(chr(s.mem.u16(src + 2 * i)) for i in range(slen // 2)).encode("latin1", "replace")[:dmax]
    s.mem.write(dst, txt)
    if p_out:
        s.mem.w32(p_out, len(txt))
    ret(cpu, STATUS_SUCCESS)


@export("RtlMultiByteToUnicodeN")
def rtl_mb2u(s, cpu):
    dst, dmax, p_out, src, slen = (cpu.r[i] & M32 for i in range(3, 8))
    txt = s.mem.read(src, slen)
    out = b"".join(struct.pack(">H", c) for c in txt)[:dmax & ~1]
    s.mem.write(dst, out)
    if p_out:
        s.mem.w32(p_out, len(out))
    ret(cpu, STATUS_SUCCESS)


# ====================================================================== modules
@export("XexGetModuleHandle")
def xex_get_module_handle(s, cpu):
    name = s.mem.cstr(cpu.r[3] & M32, 260) if cpu.r[3] & M32 else None
    h = s.module_handle(name)
    if cpu.r[4] & M32:
        s.mem.w32(cpu.r[4] & M32, h or 0)
    ret(cpu, STATUS_SUCCESS if h else STATUS_OBJECT_NAME_NOT_FOUND)


@export("XexGetProcedureAddress")
def xex_get_proc(s, cpu):
    h, ordinal, out = cpu.r[3] & M32, cpu.r[4] & M32, cpu.r[5] & M32
    a = s.procedure_address(h, ordinal)
    if out:
        s.mem.w32(out, a)
    ret(cpu, STATUS_SUCCESS if a else STATUS_UNSUCCESSFUL)


@export("XexPcToFileHeader")
def xex_pc_to_header(s, cpu):
    pc, out = cpu.r[3] & M32, cpu.r[4] & M32
    ldr = s.ldr_for_address(pc)
    hdr = s.mem.u32(ldr + 0x58) if ldr else 0
    if out:
        s.mem.w32(out, ldr)
    ret(cpu, hdr)


@export("RtlImageXexHeaderField")
def rtl_image_xex_header_field(s, cpu):
    base, key = cpu.r[3] & M32, cpu.r[4] & M32
    ret(cpu, s.xex_header_field(base, key))


@export("XexCheckExecutablePrivilege")
def xex_check_priv(s, cpu):
    ret(cpu, 0)


@export("XexLoadImage", "XexLoadExecutable", "XexLoadImageFromMemory", "XexUnloadImage")
def xex_load_image(s, cpu):
    what = s.mem.cstr(cpu.r[3] & M32, 260) if cpu.r[3] & M32 and s.mem.is_mapped(cpu.r[3] & M32) else "?"
    s.notify("system", f"menu tried to load another module ({what}): not emulated")
    ret(cpu, STATUS_UNSUCCESSFUL)


@export("ObCreateSymbolicLink", "ObDeleteSymbolicLink", "IoDismountVolume", "IoDismountVolumeByName")
def ob_symlink(s, cpu):
    ret(cpu, STATUS_SUCCESS)


# ====================================================================== files (no console storage in the previewer)
@export("NtCreateFile", "NtOpenFile")
def nt_open_file(s, cpu):
    p_handle, attrs = cpu.r[3] & M32, cpu.r[5] & M32
    name = ""
    try:
        name = _ansi_string(s.mem, s.mem.u32(attrs + 4)) if attrs else ""
    except Exception:  # noqa: BLE001
        pass
    s.log_line(f"file open: {name} (no console storage: not found)")
    if p_handle:
        s.mem.w32(p_handle, 0)
    ret(cpu, STATUS_OBJECT_NAME_NOT_FOUND)


@export("NtReadFile", "NtWriteFile", "NtQueryInformationFile", "NtSetInformationFile", "NtQueryFullAttributesFile",
        "NtQueryVolumeInformationFile", "NtQueryDirectoryFile", "NtFlushBuffersFile", "NtDeviceIoControlFile")
def nt_file_op(s, cpu):
    ret(cpu, STATUS_UNSUCCESSFUL)


# ====================================================================== crypto / misc kernel
@export("XeCryptSha")
def xe_crypt_sha(s, cpu):
    h = hashlib.sha1()
    for i in range(3):
        p, n = cpu.r[3 + 2 * i] & M32, cpu.r[4 + 2 * i] & M32
        if p and n:
            h.update(s.mem.read(p, n))
    out, outn = cpu.r[9] & M32, cpu.r[10] & M32
    if out:
        s.mem.write(out, h.digest()[:outn or 20])
    ret(cpu, 0)


@export("XeCryptRandom")
def xe_crypt_random(s, cpu):
    p, n = cpu.r[3] & M32, cpu.r[4] & M32
    s.mem.write(p, bytes(s.rng.randrange(256) for _ in range(n)))
    ret(cpu, 0)


@export("ExGetXConfigSetting")
def ex_get_xconfig(s, cpu):
    out, size, p_size = cpu.r[5] & M32, cpu.r[6] & M32, cpu.r[7] & M32
    if out and size:
        s.mem.write(out, bytes(size))
    if p_size:
        s.mem.w16(p_size, size)
    ret(cpu, STATUS_SUCCESS)


@export("XGetLanguage", "XGetLocale", "XamGetLanguage")
def x_get_language(s, cpu):
    ret(cpu, 1)                                     # English


@export("XGetAVPack", "HalGetCurrentAVPack")
def x_get_av_pack(s, cpu):
    ret(cpu, 6)                                     # HDMI


@export("RtlRaiseException", "RtlUnwind", "RtlUnwind2")
def rtl_raise(s, cpu):
    s.warn_once("menu raised an exception (RtlRaiseException): thread stopped")
    raise ThreadExit(0xE0000000)


@export("HalSendSMCMessage")
def hal_send_smc(s, cpu):
    """SMC request (16 bytes) -> response (16 bytes): answered with zeros (no temperatures, tray state...)."""
    resp = cpu.r[4] & M32
    if resp:
        s.mem.write(resp, bytes(16))
    ret(cpu, 0)


_NT_TO_DOS = {STATUS_SUCCESS: 0, STATUS_UNSUCCESSFUL: 31, STATUS_NOT_IMPLEMENTED: 1, STATUS_INVALID_HANDLE: 6,
              STATUS_NO_MEMORY: 8, STATUS_OBJECT_NAME_NOT_FOUND: 2, STATUS_TIMEOUT: 1460, STATUS_PENDING: 997}


@export("RtlNtStatusToDosError")
def rtl_nt_to_dos(s, cpu):
    st = cpu.r[3] & M32
    ret(cpu, _NT_TO_DOS.get(st, 317 if st & 0xC0000000 else 0))


@export("XNotifyUIGetOptions")
def xnotify_get_options(s, cpu):
    for i in range(4):                               # (pfShow, pdwPos, ...) out pointers
        p = cpu.r[3 + i] & M32
        if p and s.mem.is_mapped(p, 4):
            s.mem.w32(p, 1 if i == 0 else 0)
    ret(cpu, 0)


@export("XNotifyUISetOptions", "XNotifyPositionUI", "XNotifyDelayUI")
def xnotify_set_options(s, cpu):
    ret(cpu, 0)


@export("KeGetCurrentProcessorNumber")
def ke_cpu_number(s, cpu):
    ret(cpu, 0)


# ====================================================================== XAM: titles, users, input, UI
@export("XamGetCurrentTitleId")
def xam_title_id(s, cpu):
    ret(cpu, s.title_id)


@export("XamGetExecutionId")
def xam_execution_id(s, cpu):
    p = cpu.r[3] & M32
    if p:
        s.mem.w32(p, s.execution_id_ptr())
    ret(cpu, STATUS_SUCCESS)


@export("XamGetSystemVersion")
def xam_system_version(s, cpu):
    ret(cpu, (2 << 28) | (0 << 24) | (17559 << 8))


@export("XamUserGetSigninState", "XUserGetSigninState")
def xam_signin_state(s, cpu):
    ret(cpu, 1 if (cpu.r[3] & M32) == 0 else 0)    # user 0 signed in locally


@export("XamUserGetName")
def xam_user_get_name(s, cpu):
    user, buf, n = cpu.r[3] & M32, cpu.r[4] & M32, cpu.r[5] & M32
    if user != 0:
        ret(cpu, ERROR_DEVICE_NOT_CONNECTED)
        return
    name = s.player_name.encode("latin1", "replace")[:max(0, n - 1)]
    s.mem.write(buf, name + b"\0")
    ret(cpu, ERROR_SUCCESS)


@export("XamUserGetXUID")
def xam_user_get_xuid(s, cpu):
    if cpu.r[5] & M32:
        s.mem.w64(cpu.r[5] & M32, 0x0009000000C0FFEE)
    ret(cpu, ERROR_SUCCESS if (cpu.r[3] & M32) == 0 else ERROR_DEVICE_NOT_CONNECTED)


@export("XamUserGetSigninInfo")
def xam_signin_info(s, cpu):
    p = cpu.r[5] & M32
    if p:
        s.mem.write(p, bytes(0x28))
        s.mem.w64(p, 0x0009000000C0FFEE)
        s.mem.w32(p + 0xC, 1)
        name = s.player_name.encode("latin1", "replace")[:15]
        s.mem.write(p + 0x18, name + b"\0")
    ret(cpu, ERROR_SUCCESS)


@export("XamUserCheckPrivilege")
def xam_check_priv(s, cpu):
    if cpu.r[5] & M32:
        s.mem.w32(cpu.r[5] & M32, 1)
    ret(cpu, ERROR_SUCCESS)


@export("XamInputGetCapabilities", "XamInputGetCapabilitiesEx")
def xam_input_caps(s, cpu):
    user = cpu.r[3] & M32
    user = 0 if user == 0xFF else user
    p = cpu.r[5] & M32                                             # (user, flags, caps)
    if user != 0:
        ret(cpu, ERROR_DEVICE_NOT_CONNECTED)
        return
    if p:
        s.mem.write(p, bytes(0x14))
        s.mem.w8(p, 1)                              # XINPUT_DEVTYPE_GAMEPAD
        s.mem.w8(p + 1, 1)                          # XINPUT_DEVSUBTYPE_GAMEPAD
        s.mem.w16(p + 4, 0xF3FF)
    ret(cpu, ERROR_SUCCESS)


@export("XamInputGetState")
def xam_input_get_state(s, cpu):
    user, p = cpu.r[3] & M32, cpu.r[5] & M32
    if user not in (0, 0xFF):
        ret(cpu, ERROR_DEVICE_NOT_CONNECTED)
        return
    if p:
        s.write_xinput_state(p)
    ret(cpu, ERROR_SUCCESS)


@export("XamInputSetState")
def xam_input_set_state(s, cpu):
    ret(cpu, ERROR_SUCCESS if (cpu.r[3] & M32) == 0 else ERROR_DEVICE_NOT_CONNECTED)


@export("XamInputGetKeystroke", "XamInputGetKeystrokeEx", "XamInputGetKeystrokeHud", "XamInputGetKeystrokeHudEx")
def xam_keystroke(s, cpu):
    ret(cpu, ERROR_EMPTY)


@export("XNotifyQueueUI")
def xnotify_queue_ui(s, cpu):
    txt = cpu.r[6] & M32
    msg = _wstr(s.mem, txt) if txt else ""
    s.notify("XNotify", msg)
    ret(cpu, 0)


@export("XNotifyGetNext")
def xnotify_get_next(s, cpu):
    ret(cpu, 0)


@export("XamNotifyCreateListener", "XamNotifyCreateListenerInternal")
def xam_notify_listener(s, cpu):
    ret(cpu, s.new_handle({"type": "listener"}))


@export("XamShowMessageBoxUI", "XamShowMessageBoxUIEx")
def xam_message_box(s, cpu):
    title = _wstr(s.mem, cpu.r[4] & M32) if cpu.r[4] & M32 else ""
    text = _wstr(s.mem, cpu.r[5] & M32) if cpu.r[5] & M32 else ""
    s.notify("message box", f"{title}: {text}".strip(": "))
    ret(cpu, ERROR_ACCESS_DENIED)


@export("XamShowKeyboardUI", "XamShowSigninUI", "XamShowGamerCardUIForXUID", "XamShowMarketplaceUI",
        "XamShowDeviceSelectorUI", "XamShowPlayerReviewUI", "XamShowFriendsUI")
def xam_show_ui(s, cpu):
    s.notify("system UI", f"{s.current_import} (not shown in the previewer)")
    ret(cpu, ERROR_ACCESS_DENIED)


@export("XamLoaderLaunchTitle", "XamLoaderLaunchTitleEx", "XLaunchNewImage")
def xam_launch(s, cpu):
    what = s.mem.cstr(cpu.r[3] & M32, 260) if cpu.r[3] & M32 else ""
    s.notify("system", f"menu tried to launch {what!r} (ignored)")
    ret(cpu, 0)


@export("XamLoaderGetLaunchData", "XamLoaderGetLaunchDataSize")
def xam_launch_data(s, cpu):
    ret(cpu, 0x48F)


@export("XamEnumerate", "XamContentCreate", "XamContentCreateEx", "XamContentClose", "XamContentCreateEnumerator",
        "XamUserReadProfileSettings", "XamUserWriteProfileSettings", "XamSessionCreateHandle",
        "XamSessionRefObjByHandle")
def xam_unavailable(s, cpu):
    ret(cpu, ERROR_FUNCTION_FAILED)


# ====================================================================== kernel variables
@variable("XboxKrnlVersion", "XboxKrnlBaseVersion")
def v_krnl_version(s):
    return s.kdata(struct.pack(">HHHH", 2, 0, 17559, 0))


@variable("XboxHardwareInfo")
def v_hw_info(s):
    return s.kdata(struct.pack(">IB", 0x20000000, 6) + bytes(11))


@variable("XexExecutableModuleHandle")
def v_exe_handle(s):
    return s.kdata(struct.pack(">I", s.module_handle(None) or 0))


@variable("ExLoadedImageName")
def v_image_name(s):
    return s.kdata(s.game_launch_path().encode("latin1") + b"\0" * 64)


@variable("ExLoadedCommandLine")
def v_cmdline(s):
    return s.kdata(b'"' + s.game_launch_path().encode("latin1") + b'"\0' + bytes(64))


@variable("KeTimeStampBundle")
def v_timestamp(s):
    a = s.kdata(bytes(0x18))
    s.timestamp_bundle = a
    return a


@variable("ExConsoleGameRegion")
def v_region(s):
    return s.kdata(struct.pack(">I", 0xFF))


@variable("KeDebugMonitorData", "KeCertMonitorData", "KiBugCheckData", "XboxKrnlVersion4", "VdGlobalDevice",
          "VdGlobalXamDevice", "VdGpuClockInMHz", "VdHSIOCalibrationLock", "ExThreadObjectType", "ExEventObjectType",
          "ExMutantObjectType", "ExSemaphoreObjectType", "ExTimerObjectType")
def v_zero(s):
    return s.kdata(bytes(0x100))
