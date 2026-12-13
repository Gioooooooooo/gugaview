# core API notes (additions to DESIGN.md — nothing in the contract was changed)

## CPU (`gugaview.core.cpu`)
- `CPU(mem)`; `r` (unsigned 64-bit ints), `f` (floats), `v` (16-byte bytes), `lr ctr cr pc fpscr vscr vrsave`,
  `so ov ca xer_bc` + `xer` property. **Keep list identity**: assign through `cpu.r = [...]` (copies in) or index;
  predecoded closures hold the lists. `cr_field(n)`, `set_cr_field(n, v)`.
- `hooks` (dict, addr -> fn(cpu)) and `range_hooks` (list of (start, end, fn)): edit in place or assign; both
  invalidate predecoded code automatically. Hook return values:
  - `None` -> continue at LR (function semantics)
  - `HOOK_JUMP` -> continue at `cpu.pc` (set it in the hook)
  - `PASS` -> execute the real instruction at that address instead (e.g. a range hook over EBOOT text can let
    patched/detoured words run as code: `return PASS if addr in patched else None`)
- `syscall(cpu)`: r11 = number, put the result in r3. May return `HOOK_JUMP` after setting `cpu.pc`.
- `request_stop()` (from a hook or syscall): `run()` returns right after it with the resume pc and `cpu.stopped=True`.
  Use this for cooperative thread switches (sleep, yield). Inside `call()` a stop request raises CPUError — run thread
  code with `run()`, not `call()`.
- `run(pc, stop, max_steps=50_000_000, trace=None)`: `trace(pc)` per instruction (slow path, for inspectors).
- `step(pc=None)`: one instruction, returns next pc.
- `call(entry, toc=None, args=(), fargs=(), stack=None, max_steps=..., preserve=True)`: returns r3; f1 in
  `cpu.ret_f1`, r4 in `cpu.last_r4` (when preserve). More than 8 int args go to the parameter save area (r1+0x30+8*i).
  With `preserve=True` every register (incl. LR/PC) is restored afterwards, so hooks may call back into guest code.
  Stack: explicit `stack` top, else nested -> 2 KiB below the current r1, else `cpu.stack_top`, else a 1 MiB region
  "cpu-call-stack" is mapped at 0xD0000000 on first use. Set `cpu.stack_top` to use your own.
- `call_opd(opd_addr, args, fargs, **kw)`: call through a {entry u32, toc u32} descriptor.
- `MAGIC_RET = 0xFFFFFF00` is the return address call() uses (never executed, need not be mapped).
- `time_base`: callable returning the 64-bit time base for mftb / mfspr 268/269 (default steps*4). Install a virtual
  clock: `cpu.time_base = lambda: int(virtual_seconds * CPU.TB_FREQ)`; `CPU.TB_FREQ = 79_800_000`.
- `snapshot()` / `restore(state)`: full register state (threads).
- `invalidate(addr, size)`, `invalidate_all()`; `decode_word(w, pc)` / `supports(w)` for tools.
- Errors: `CPUError(pc, msg)` (undecodable/unsupported/trap/fetch from unmapped), `StepLimit` (subclass of
  CPUError), `MemoryFault` (from memory, `.pc` filled in by run()).
- Semantics notes: EAs truncated to 32 bits; record forms and compares use 64-bit mode rules; rlwinm/rlwnm/rlwimi
  produce the architected 64-bit result (wrap masks copy the rotated word into the high half); divide by zero gives 0;
  stwcx./stdcx. succeed when a reservation exists (single core); dcbz clears 128 bytes; FP rounding mode honoured by
  fctiw/fctid; fma uses math.fma when available.

## Memory (`gugaview.core.memory`)
- Additions: `unmap(addr)`, `is_mapped(addr, size)`, `find_free(size, start, end, align)`, `fill(addr, byte, n)`,
  `wcstr(addr, s)`, `s8`. `code_pages`/`code_write_cb` are wired by the CPU (don't replace them).
- `on_write` is a property backed by a fixed list; assigning copies into it. Callbacks get `(addr, size)` after the write.
- Writes are atomic per call: a write that would touch an unmapped page raises before changing anything.
- Access checks are **page granular (64 KiB)**: map() keeps exact region bounds for `regions()/region_at()`, but
  bytes past a region's end inside the same page are readable/writable. For exact guards use an `on_write`
  callback with `region_at()`.

## Hint for the runtime (detours)
Kebab-style detours copy the first 4 instructions of a game function into a cave and branch back to target+16.
With "anything in EBOOT text returns 0" as a range hook, the copied prologue (stdu r1 / mflr / std r0) runs and then
the stub at target+16 returns with r1 still lowered. A range hook can detect this (pc not a function entry) and unwind
using the back chain (`r1 = mem.u64(r1)`, `lr = mem.u64(r1 + 0x10)` after the unwind) — or HLE the trampoline-return
address explicitly.

## Tests / numbers (tests/test_core_*.py)
- `test_core_coverage.py`: 0 unsupported instructions in Guga_BO2_visual, Genisys, Lunar, TheErsysEnding,
  Nexus_Reflex_BO2 and in EBOOT code below 0x940000 (words capstone decodes as POWER7+/VSX or invalid update forms
  are data and are skipped).
- `test_core_diff.py`: 30k random cases vs src/tools/ppcsim.py, 0 mismatches (known reference bugs documented there).
- `test_core_kebab.py`: the user's emu_integration scenario on both interpreters, 16,782 draw calls identical.
- `test_core_bench.py`: ~3.2 M instr/s steady state on the real Menu_Build loop (~45k instr/frame, ~14 ms/frame).
- `test_core_unit.py`: memory, carries, rotates, VMX, FP corners, hooks/HOOK_JUMP/PASS, nested call, stop, SMC.
