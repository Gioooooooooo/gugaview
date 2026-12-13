# GugaView — design contract

GugaView renders PS3 SPRX mod menus without a PS3. It loads a decrypted PRX (or an SPRX, decrypted through the
user's own scetool), runs its real PPC64 code on a simulated Cell PPU, fakes the game engine at the game boundary,
and records every draw call the menu makes. A window shows the frames live; a CLI and an MCP server give the same
frames to an AI as PNG + JSON.

First game profile: **Black Ops 2 TU 1.19 (NPUB31055)**. Other games are added as profiles (`gugaview/game/*.py`).

Python 3.10+, pure Python core (Unicorn's PPC64 FPU cannot be enabled, so the CPU is our own interpreter).
Runtime deps: Pillow, pygame (GUI only), capstone (inspector disassembly only, optional). Must package with
PyInstaller as a Windows exe. No Sony keys are shipped: `.sprx` input is decrypted by calling an external scetool
the user configures (`GUGAVIEW_SCETOOL`, or `scetool_path` in `gugaview.toml`/json config).

## Package layout and owners

```
gugaview/
  model.py            shared data model (DrawCmd, Frame, PadState, Button)          <- fixed contract, edit with care
  core/memory.py      paged 32-bit big-endian address space                          [core agent]
  core/cpu.py         PPC64/Cell PPU interpreter                                     [core agent]
  loader/elf.py       main executable (EBOOT.elf) loader                             [runtime agent]
  loader/prx.py       PRX loader: segments, relocations, imports/exports, module info [runtime agent]
  loader/self.py      SCE header detection + decrypt through external scetool        [runtime agent]
  hle/nids.py         NID = first 4 bytes of SHA1(name + suffix), name tables         [runtime agent]
  hle/syscalls.py     lv2 syscalls incl. 905 dbg write, syscall 8 PS3MAPI pokes        [runtime agent]
  hle/imports.py      HLE for imported library functions by NID                       [runtime agent]
  hle/threads.py      cooperative PPU threads, virtual clock (sleeps fast-forward)    [runtime agent]
  game/base.py        GameProfile interface                                           [runtime agent]
  game/bo2_119.py     BO2 1.19 engine boundary (draw fns, fonts, materials, frame hooks, pad) [runtime agent]
  session.py          Session: load -> boot -> frame(pad) -> Frame                    [runtime agent]
  render/raster.py    Frame -> PIL image (fonts, materials, button glyphs, alignment)  [frontend agent]
  render/checks.py    lint a Frame/session: off-screen, overlaps, NaN, unhandled calls, guard writes [frontend agent]
  app/cli.py          `gugaview render|inspect|run|check ...`                          [frontend agent]
  app/gui.py          pygame window: live view, pad input, step, inspector, reload     [frontend agent]
  app/mcp_server.py   MCP stdio server exposing load/press/render/draws                [frontend agent]
  app/config.py       config file + env                                               [frontend agent]
tests/                 pytest-style scripts per module
testdata/              EBOOT.elf (decrypted BO2 1.19), Guga/Kebab and other BO2 menu PRX/SPRX
```

## Contracts

### Memory (`core/memory.py`)
`Memory()` — sparse pages (64 KiB), 32-bit addresses (EA is truncated to 32 bits, as on PS3 in 32-bit pointer mode).
- `map(addr, size, name, perm="rwx")`, `regions()` -> list of (start, end, name, perm), `region_at(addr)`.
- `read(addr, n) -> bytes`, `write(addr, data)`, `u8/u16/u32/u64/s16/s32/f32/f64(addr)`, `w8/w16/w32/w64/wf32/wf64(addr, v)`,
  `cstr(addr, maxlen=4096) -> str` (latin-1).
- Reading/writing unmapped memory raises `MemoryFault(addr, write)`.
- `on_write`: optional list of callbacks `(addr, size)` (used for code invalidation and guard checks). Keep the hot path fast:
  only call them when non-empty, and expose a cheap way for the CPU to learn code pages were written.

### CPU (`core/cpu.py`)
`CPU(mem)` with `r[32]` (Python ints, 64-bit, store unsigned or signed consistently), `f[32]` (floats), `v[32]` (16-byte
VMX regs as bytes/ints), `lr, ctr, xer, cr (32-bit int), pc`, `fpscr`.
- `hooks: dict[int, callable(cpu)]` — when `pc` reaches a hooked address the callable runs instead of the code and execution
  continues at `lr` (a hooked address behaves like a function). A hook may set `cpu.pc` itself and return `HOOK_JUMP`
  to continue somewhere else.
- `range_hooks: list[(start, end, callable(cpu))]` — same, for any pc in [start, end) (used for "anything in EBOOT text").
- `syscall: callable(cpu)` — called on `sc`; r11 = number, result in r3.
- `run(pc, stop, max_steps=...) -> pc` runs until pc == stop. Raises `CPUError(pc, msg)` on undecodable or unsupported
  instructions (loudly — never silently skip), `StepLimit` when max_steps is exceeded.
- `call(entry, toc, args=(), fargs=(), stack=..., max_steps=...) -> r3` convenience: sets r2, r3.., f1.., LR = magic return
  address, runs, returns r3. Must preserve the caller convention (r1 stack, 16-byte aligned, back chain).
- `invalidate(addr, size)` drops predecoded instructions (code patched at runtime: detours).
- `steps` counter (instructions executed) for stats.
- Must cover the Cell PPU user-mode integer + FP + branch + CR + load/store (incl. update, indexed, byte-reverse,
  lwarx/stwcx./ldarx/stdcx.), mfcr/mtcrf/mfocrf, mfspr/mtspr (LR, CTR, XER, VRSAVE), mftb, rotates/shifts (32/64),
  multiply/divide incl. high and unsigned, carry (addc/adde/addze/subfe/subfze/addme), cntlzd, popcntb, extsb/h/w,
  FP incl. fres/frsqrte/fsel/fctiw/fctid/fcfid/mffs/mtfsf, and the common VMX ops compilers emit for memset/memcpy/
  vector math (lvx/stvx/lvlx/lvrx/stvlx/stvrx, vxor, vor, vand, vperm, vspltisw/vsplt*, vaddfp, vmaddfp, vsubfp, ...).
  Decode straight from the instruction word (opcode/XO fields), predecode per address into small closures for speed.
- Speed target: ≥ 1.5 M instr/s on CPython 3.11+ for typical menu code.

### Model (`model.py`) — see the file; DrawCmd/Frame/PadState are the only things the frontend consumes.

### Session (`session.py`)
```
s = Session(path, game="bo2_119", config=Config())   # path: .prx/.elf (decrypted) or .sprx (decrypted via scetool)
s.boot(max_virtual_seconds=120) -> BootReport        # runs module_start, threads, sleeps fast-forward, collects hooks/patches
f = s.frame(pad: PadState) -> Frame                  # one game frame: pad poll path + render path, returns draws
s.reload()                                           # re-read the file, boot again, restore pad/menu-open state if possible
s.module, s.hooks (list of installed detours: game addr -> handler addr), s.log, s.unhandled (game calls with no HLE)
s.time_ms (virtual), s.frame_index
s.peek(addr, n)/poke(addr, data) for inspectors and tests
```
Frame timing: 60 fps virtual clock (16.67 ms per frame) unless configured.

### Game profile (`game/base.py`)
A profile maps the game boundary: where the EBOOT is, its TOC, which engine functions are HLE'd (address -> handler),
which game functions get called once per frame (and with what arguments), how pad input reaches the menu, default
screen size (1280x720), fonts (name -> pixel height) and materials. Unknown calls into EBOOT code return 0 and are
recorded in `session.unhandled` with caller address and arguments.

## BO2 1.19 facts (from the user's decompile, `src/game_functions.h`, `src/README.md`)
- Game TOC 0x00D67E98. `GetGameTOC()` in Kebab = `*(*(0x1001C)+4)` — loading the real EBOOT makes this work.
- R_AddCmdDrawText 0x76A910 (text, maxChars, font, x, y, xScale, yScale, rot, color*, style)
- R_AddCmdDrawStretchPic 0x76A3E8 (x, y, w, h, s0, t0, s1, t1, color*, material); ...Rotate 0x76A444; QuadPic 0x76A55C
- CG_DrawRotatedPicPhysical 0x456F8; R_RegisterFont 0x75C104; Font_GetHandle 0x75A2C0; R_TextWidth 0x75A338
  (0, text, max, font); R_TextHeight 0x75A5D0; Material_RegisterHandle 0x763220 (name, 9, 0, 0)
- Sys_Milliseconds 0x465CE0; va 0x3E58B0; Com_sprintf 0x3E4970; Dvar_FindVar 0x3DA628 (name in r3) -> dvar_t*
  (current value at +0x18, type at +0x10: 1 bool, 2 float); Dvar_GetBool 0x3DA948; Cbuf_AddText 0x313C18;
  Key_IsDown 0x1185BC; CG_GameMessage 0x6AD98; SL_GetString 0x48ED68
- Per-frame render function Kebab hooks: 0x76BD90 (hk_76BD90_Render). Pad: 0x8DDD84 (hk_8DDD84_cellPadGetData).
- Kebab writes game memory with syscall 905 (sys_dbg_write_process_memory) or syscall 8 opcode 0x7777/0x32
  (PS3MAPI poke). Its detours copy the first 4 instructions into a cave and branch to the handler OPD.
- In-match flag lives in the PRX (Kebab 0x6A040), not the game. Screen height global at 0x01C1DAB0 (720) and
  width 0x01C1DAAC (1280) in the EBOOT BSS.
- Full menu list of the user's builds in `src/tools/*.py`; the old Kebab-only harness is `src/tools/emu_integration.py`
  + `src/tools/gui_preview.py` (reference for expected output and for regression comparison).

## WaW (T4, PS3 MP) facts (profile `game/waw.py`, EBOOT = HEN EBOOT.BIN decrypted, TOC 0x897620)
- Menus (ParadiseWAW) detour game code with plain stores into EBOOT text (no syscall 905/PS3MAPI). The profile
  watches stores into EBOOT text (`mem.on_write`) and records them as patches, so detours appear as usual.
  Paradise: 0x1D8B88 -> menu tick+draw (per-frame timing routine, called from 0x1D99A8), 0x1A71E0 / 0x1B6198 ->
  aimbot. Frame call: 0x1D8B88 when hooked.
- Pad: s16 XINPUT-layout button word at 0x02918EF2 (gpad state block 0x02918EF0): Up 1, Down 2, Left 4, Right 8,
  Start 0x10, Select 0x20, L3 0x40, R3 0x80, L1 0x100, R1 0x200, Cross 0x1000, Circle 0x2000, Square 0x4000,
  Triangle 0x8000. The profile writes it from PadState at frame start.
- Engine: R_AddCmdDrawText 0x587588, R_AddCmdDrawStretchPic 0x587A18, R_RegisterFont 0x569278,
  Material_RegisterHandle 0x57C840, CG_GameMessage 0x155D78, va 0x3C7CB0, Cbuf_AddText 0x329CC8,
  Cmd_ExecuteSingleCommand 0x32B7F0, SV_GameSendServerCommand 0x361410, SV_GetConfigstring 0x363170,
  Scr_AddString 0x4D5A30, Scr_Notify 0x2F9F10, SV_AddTestClient 0x35FC20, CG_LocationalTrace 0x1A3B38,
  Com_GetClientDObj 0x334A78, CG_DObjGetWorldTagPos 0x142B48. dvar_t current value at +0x10.
- `waw_in_match` (config key) / GUGAVIEW_WAW_IN_MATCH=1 fakes the globals menus use to detect a match
  (0xA95CD8, 0xA95CE0, *(0x873D24)+0xF, **(0x8715B0)).
- Debug/fake-signed SELFs (key revision 0x8000, sections not encrypted) are rebuilt by `loader/self.py`
  without scetool (ParadiseWAW CFW 1.3, the CFW EBOOT.BIN, some BO2 builds).
