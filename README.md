# GugaView

**Run console mod menus without the console.** GugaView loads a PlayStation 3 (`.sprx` / `.prx`) or Xbox 360 (`.xex`) Call of Duty mod menu plugin and runs its PowerPC machine code on an interpreter written from scratch. It stands in for the game engine at the point where the menu calls into the game, and records every draw call the menu makes. The result is a live, frame-accurate preview of the menu's layout, colours, animation and navigation, with no hardware, no game install and no console firmware.

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB)
![Targets](https://img.shields.io/badge/targets-PS3%20Cell%20PPU%20%7C%20Xbox%20360%20Xenon-555)
![Core](https://img.shields.io/badge/CPU%20core-pure%20Python-2E7D32)

<p align="center">
  <img src="docs/images/guga-bo2-ps3.png" alt="The Guga Black Ops II menu rendered by GugaView" width="100%">
  <br>
  <sub>The Guga menu for Black Ops II (PS3, TU 1.19). Every element in this frame was drawn by the menu's own PowerPC code running in GugaView's interpreter.</sub>
</p>

GugaView is a reverse-engineering project as much as a tool. Making a menu run meant building a PowerPC CPU, console executable loaders, kernel and system-library emulation, and a model of each game's engine. The engine model is mapped by reading disassembly: calling conventions, function signatures, struct offsets and detour mechanics. This README covers how the tool is used and how each of those pieces was built.

---

## Highlights

- **Custom PPC64 interpreter**: Cell PPU integer, floating-point, branch, condition-register and VMX/AltiVec instructions, plus the Xbox 360 Xenon extensions (VMX128 with 128 vector registers). It runs at about 3.2 million guest instructions per second on CPython.
- **Native loaders** for PS3 PRX/ELF/SELF and Xbox 360 XEX2 images, including a port of the LZX decompressor used by XEX2 "normal" compression.
- **High-level emulation (HLE)** of the PS3 lv2 syscalls and system libraries (resolved by NID), and of more than 200 Xbox 360 `xboxkrnl` / `xam` exports (resolved by ordinal).
- **Engine boundaries recovered from disassembly** for Black Ops II, World at War and Modern Warfare 2 on PS3, and Black Ops II, Call of Duty 4, World at War, Black Ops, Modern Warfare 2 and Ghosts on Xbox 360.
- **Detour tracking**: every patch a menu writes into game code is recorded, and its jump target decoded. The copied function prologue is analysed so trampolines return correctly.
- **Automatic render-hook discovery**: every function a menu detours is probed each frame, and the ones that draw are kept.
- **A stand-in game**: an Xbox 360 stand-in engine and a synthetic PS3 executable written from scratch, so most menus run with no game files at all.
- **Four front ends**: a desktop GUI with a draw-call inspector, a scriptable CLI, an MCP server for AI-assisted menu development, and a browser build that runs the same Python code in WebAssembly through Pyodide.

---

## Architecture

```mermaid
flowchart LR
    A["Menu plugin<br/>.sprx · .prx · .xex"] --> B["Loaders<br/>SELF · PRX · ELF · XEX2 · LZX"]
    B --> C["Guest memory<br/>32-bit, big-endian, 64 KiB pages"]
    C --> D["PowerPC interpreter<br/>Cell PPU + Xenon VMX128"]
    D -- "syscalls / imports" --> E["System HLE<br/>lv2 · PS3 libraries by NID<br/>xboxkrnl · xam by ordinal"]
    D -- "calls into the game" --> F["Game profile<br/>engine HLE at real addresses<br/>stand-in or real executable"]
    F -- "R_AddCmdDrawText<br/>R_AddCmdDrawStretchPic" --> G["Draw list<br/>DrawCmd · Frame"]
    G --> H["Rasterizer + lint"]
    H --> I["GUI · CLI · MCP · Web"]
```

One session runs the following loop:

1. **Load** the plugin, decrypting or decompressing it if needed, and map its segments at the addresses the console would use. Relocations are applied and imports bound to HLE handlers.
2. **Boot** the plugin by running `module_start` (PS3) or `DllMain` (Xbox 360) on a cooperative thread scheduler with a virtual clock. Sleeps fast-forward the clock, so long startup waits cost no real time.
3. **Watch** what the menu does to the game: memory writes into game code become patches, and patches that decode to jumps become detours.
4. **Run frames** at 60 Hz by calling the game's per-frame entry points that the menu hooked, with the virtual controller state written where the menu reads it.
5. **Record** each engine draw call the menu makes as a `DrawCmd`, with position, size, colour, font, material and the menu code address that issued it. Then rasterize the frame and lint it.

---

## Reverse engineering in depth

### 1. A PowerPC interpreter written from scratch

Off-the-shelf emulator cores were not an option: Unicorn's PPC64 target cannot enable the FPU, and mod menus are full of floating-point layout and animation maths. `gugaview/core/cpu.py` is a complete user-mode PPC64 interpreter in pure Python.

- **Decoding from the instruction word.** PowerPC instructions are fixed 32-bit, big-endian words. The primary opcode (`w >> 26`) selects a builder. Extended opcodes are read from the XO field (`(w >> 1) & 0x3FF` for X-form, 9 bits for XO-form arithmetic with the OE bit, 5 bits for A-form floating point). VMX instructions decode from the 11-bit VX field.
- **Threaded code.** Each address is decoded once into a small Python closure that executes one instruction and returns the next PC, then cached per address. The run loop does only `pc = code[pc]()`. This predecoding is what makes a Python core fast enough: about **3.2 M instructions/s** on the real BO2 menu build loop, roughly 45k instructions or 14 ms per frame.
- **Self-modifying code.** Menus patch code at runtime. Memory tracks which 64 KiB pages hold decoded instructions, and any write to such a page invalidates the stale closures.
- **Hooks as first-class functions.** Any address, or address range, can be bound to a Python handler. When the PC reaches it the handler runs instead of guest code and execution continues at the link register, the same way a `bl` call returns. Handlers can return `HOOK_JUMP` to redirect execution, or `PASS` to execute the real instruction underneath. Engine functions, kernel imports and "unknown game call" catch-alls are all built from this one mechanism.
- **Architectural accuracy where menus notice it:**
  - full 64-bit results for `rlwinm` / `rlwimi` / `rlwnm` with wrapping masks
  - a true fused multiply-add for the `fmadd` family
  - FPSCR rounding modes for `fctiw` / `fctid`
  - `lwarx` / `stwcx.` reservations
  - a 79.8 MHz time base for `mftb`, driven by the virtual clock
- **Re-entrancy.** `cpu.call()` saves and restores the full register state, so an HLE handler can call back into guest code (a menu callback, for example) and return cleanly.

### 2. Xbox 360 Xenon extensions

`gugaview/core/vmx128.py` turns a Cell CPU into a Xenon one without touching the Cell core. Xenon extends VMX to 128 vector registers, so the register numbers no longer fit the standard 5-bit fields. VMX128 instructions (primary opcodes 4, 5 and 6) spread each register index across several bit groups of the word:

```python
vd = ((w >> 21) & 31) | (((w >> 2) & 3) << 5)
va = ((w >> 16) & 31) | (((w >> 5) & 1) << 5) | (((w >> 10) & 1) << 6)
vb = ((w >> 11) & 31) | ((w & 3) << 5)
```

On top of that decoder sit about 70 VMX128 instructions, including:
- `vmaddfp128`, `vmsum3fp128` / `vmsum4fp128` and the other float maths
- `vperm128`, `vpermwi128`, `vrlimi128` and `vsldoi128`
- the pack/unpack families, including the Direct3D-format `vpkd3d128` / `vupkd3d128`
- compares and float rounding

The module also adds the Xenon `dcbz` (a 32-byte line, versus 128 bytes on the Cell), `dcbz128`, and `mfmsr` / `mtmsr` / `mtmsrd`, which XDK code uses around short critical sections. The decoding follows the instruction tables published by the Xenia project (BSD licence).

### 3. Loading console binaries

**PS3 PRX and SELF** (`loader/prx.py`, `loader/self.py`, `loader/elf.py`)
- A PRX is an ELF of type `0xFFA4` with its own relocation segment (`PT_PRX_RELOC`). The loader applies the PowerPC relocation types menus actually use: `ADDR32`, `ADDR64`, `ADDR16_LO/HI/HA`, `ADDR16_LO_DS`, `REL24` and `REL14`. It then walks the module info, export and import tables.
- PS3 libraries are linked by **NID**, not by name. A NID is the first four bytes (little-endian) of `SHA-1(name + fixed 16-byte suffix)`. `hle/nids.py` hashes the known function names of `sysPrxForUser`, `sys_io`, `cellSysutil`, `sys_fs`, `sys_net` and others, so every import slot resolves to a named HLE handler.
- Calls go through **OPDs** (function descriptors `{entry, TOC}`). The game's TOC is recovered the same way menus find it: `*(*(0x1001C) + 4)` on Black Ops II.
- Encrypted `.sprx` files are decrypted by the user's own scetool. Debug or fake-signed SELFs (key revision `0x8000`, sections stored in plain text) are rebuilt into ELFs directly, with no keys at all.

**Xbox 360 XEX2** (`loader/xex.py`, `loader/lzx.py`)
- The XEX2 header is a list of optional-header records keyed by ID. The loader reads these:

  | ID | Header |
  |---|---|
  | `0x000003FF` | File format info |
  | `0x00010100` | Entry point |
  | `0x00010201` | Image base |
  | `0x000103FF` | Import libraries |
  | `0x000183FF` | Original PE name |
  | `0x00020104` | TLS info |
  | `0x00040006` | Execution info |

  It also reads the security info: image size, load address and export table.
- Images may be uncompressed, "basic" compressed (data blocks with zero-fill runs) or "normal" compressed with **LZX**. `loader/lzx.py` is a from-scratch Python port of the LZX algorithm, after libmspack's `lzxd`. It covers Huffman pre-trees, aligned-offset blocks and the x86 E8 call translation step.
- The image's PE section table separates code from data. Imports are thunk stubs (`lis r11 / ori / mtctr / bctr`) that are rewritten to point at HLE trampolines, resolved by **ordinal** against `xboxkrnl.exe` / `xam.xex` export tables.
- Encrypted plugins go through the user's xextool. `tools/xexunpack.py` is an optional standalone stand-in for `xextool -e u -c u` with its own table-driven AES-128, verified against the FIPS-197 test vector. It derives the session key by ECB-decrypting the file key, then decrypts the image with AES-128-CBC (IV 0) and decompresses it.

### 4. Recovering the calling convention from disassembly

An HLE handler has to read its arguments exactly where the compiler put them, and that cannot be guessed. It was established by reading call sites in the games and the menus.

| | PS3 (PPC64 ELFv1) | Xbox 360 |
|---|---|---|
| Integer / pointer args | `r3`–`r10` | `r3`–`r10` |
| Float args | `f1`–`f13`, **and they still consume a parameter slot** | same |
| Slot *n* ≥ 8 | caller `r1 + 0x30 + 8n` (u32 at +4) | caller `r1 + 0x50 + 8(n-8)` (u32 at +4) |
| Function pointers | OPD `{entry, TOC}`, TOC in `r2` | plain code address; `r13` = KPCR |

The detail that floats consume a parameter slot matters for drawing. `R_AddCmdDrawText(text, maxChars, font, x, y, xScale, yScale, rot, color, style)` has five float arguments. So on the Xbox 360, `text`, `maxChars` and `font` arrive in `r3`–`r5`, the five floats in `f1`–`f5`, and **`color` and `style` arrive on the stack** in slots 8 and 9, not in `r6` / `r7`. An early version read colour from `r6`. Disassembling a Zhiva call site showed the colour pointer going into slot 8 of the caller's parameter area (`r1 + 0x54`), which settled it.

### 5. Mapping the game engine

Each supported game has a **profile** (`gugaview/game/*.py`) that describes the engine boundary at real addresses:
- the draw functions (`R_AddCmdDrawText`, `R_AddCmdDrawStretchPic`, rotated and quad variants)
- font and material registration (`R_RegisterFont`, `Material_RegisterHandle`, `DB_FindXAssetHeader` with asset types 6 = material and `0x15` = font)
- text measurement (`R_TextWidth` / `R_TextHeight`)
- the dvar system (`Dvar_FindVar`, with the current value at `dvar_t + 0x18` on T6), `va`, `Cbuf_AddText`, `CG_GameMessage`
- the per-frame entry points and the controller path

These addresses were recovered with a few repeatable techniques:

- **Argument patterns at call sites.** A function called with `(ptr, int, ptr, f1..f5, color*, int)` and whose result is never used is a text draw call. One called with `(f1..f8, color*, material)` is a stretch-pic.
- **The menu's own address tables.** Xbox 360 menus such as Zhiva build a table of game addresses at boot, keyed to the title update. Reading which table entries the menu calls with which arguments names them. For example, the COD4 call table sits at menu `0x90050360..0x900503D4` and the WaW table is copied to `0x9005A564`.
- **Struct offsets from dereferences.** For example, the menu copies 44 bytes from `0x83BA29F0` and later reads `+0x1C` / `+0x20` as screen width and height, which identifies BO2 TU18's `vidConfig`.
- **Cross-checking.** BO2 PS3 1.19 addresses were cross-referenced with decompiled sources of the Kebab menu, and BO2 Xbox 360 TU18 addresses with public offset lists.
- **Engine quirks.** MW2 on PS3 has two TOCs (`0x724C38` and the renderer's `0x734BE8`), joined by small `addis r2,r2,1; addi r2,r2,-0x50` stubs. Menus call the stubs, so every renderer function is emulated at both the stub and the target.

Anything a profile does not know yet is still safe. A call into game code that has no handler returns 0 and is logged with its caller and arguments. That log is the to-do list for the next round of reverse engineering.

### 6. Following the menu's patches: detours and trampolines

Menus take over the game by patching its code, and each platform does it differently:

| Platform | How menus write to game code |
|---|---|
| PS3, Kebab / Guga | `sys_dbg_write_process_memory` (lv2 syscall 905), or the Cobra/PS3MAPI process-memory poke (syscall 8, opcode `0x7777`/`0x32`) |
| PS3, Paradise (WaW) and Xbox 360 | plain stores straight into game text |

GugaView catches all of them: the syscalls are emulated, and a memory write callback watches the game's text ranges. Each patch is recorded, and contiguous patches are merged and decoded as jumps. The decoder follows `lis` / `addis` / `ori` / `addi` / `lwz` / `mtctr` / `bctr` sequences and direct `b` branches to a target address:

```asm
lis    r11, hook@h        ; PatchInJump(game_fn, hook)
ori    r11, r11, hook@l
mtctr  r11
bctr
```

The hard part is the **trampoline**. A typical detour copies the first four instructions of the game function into a code cave, so the hook can call the original. The cave then branches back to `target + 16`. Inside GugaView the rest of that game function is an emulated stub. So when the copied prologue runs (`stdu r1,-X(r1)`, `mflr r0`, `std r0,…`), the stack frame it allocated would never be torn down.

To handle this, GugaView reads the original prologue from the executable. It works out:
- the frame size
- the link-register save slot
- which non-volatile GPRs and FPRs were saved

It then installs a continuation hook at `target + 16` that unwinds exactly that frame and returns to the caller. The menu's call to the "original" function behaves like the real game's.

### 7. Standing in for the game

GugaView needs only a thin slice of a game executable: the words a menu reads directly, the import stubs it hooks, the prologues it copies, and a few leaf functions. Everything else can be faked.

- **PS3 synthetic executables** (`game/synth_*.py`) are ELF64 images written from scratch with the same segment layout as the real EBOOT. Every hardcoded address is therefore mapped, and the PRX still loads at `0x03000000`.
  - The code area is filled with `ori r2,r2,0`, a harmless no-op that never appears in the real executable.
  - The 325 import stubs (BO2) sit at their real addresses, with a self-written library table.
  - Leaf functions the menus depend on are rewritten by hand.
  - No code, data or strings from the real game are copied. Users with their own decrypted EBOOT can use it instead.
- **Xbox 360 stand-in title.** The game's text is all `blr` (return), its data is zero pages mapped on demand, and a small import table exists so `PatchModuleImport`-style hooks (for example on `XamInputGetState`) have something to patch.
  - Console facts the menus check are planted: the retail flag at `0x8E038610`, kernel version 2.0.17559, the title ID from `XamGetCurrentTitleId`, and the `default_mp.xex` module name.
  - Some plugins also fingerprint game memory before patching. For example, the Anti Crash Plugin compares the string at `0x82015E04` with `"nonce"`, and profiles plant those values too.
  - A real `default_mp.xex` can be supplied. GugaView checks that the profile's engine functions are function starts in it, and rejects a disc build or another title update with a clear warning rather than crashing.
- **Kernel HLE** (`hle/x360/kernel.py`) covers more than 200 exports (about 115 handlers, with aliases):
  - threads, waits, events, TLS and Sleep
  - `XexGetModuleHandle` / `XexGetProcedureAddress` / `RtlImageXexHeaderField`, backed by real `LDR_DATA_TABLE_ENTRY` structures
  - `DbgPrint` / `sprintf`
  - XInput, `XNotifyQueueUI`, and the user name and XUID

### 8. Finding the render hook automatically

The profile does not need to know where a menu draws. After boot, every detour the menu installed is a candidate. During the first frames GugaView calls each detoured game function once per frame, counts the draw calls it produces, and drops candidates that fault or never draw. The ones left are the render hooks, and they appear in the inspector's **Boot** tab. This is how a new menu on an existing profile usually works on the first try.

### 9. Script-based menus: a GSC interpreter

Some "host" menus (for example Zhiva BO1Host) do not draw through the renderer at all. They inject a GSC script as a rawfile, and the menu is built from the game's HUD elements. The stand-in has no script VM, so `game/bo1_gsc.py` implements one, which includes:
- a parser for the GSC syntax menus use
- cooperative script threads on game time, with `wait`, `waittill`, `notify` and `endon`
- the HUD utilities as natives: `createFontString`, `createIcon` and `setPoint`
- conversion of HUD elements into ordinary `DrawCmd`s on the game's 640×480 virtual screen

### 10. From draw calls to pixels

`render/raster.py` turns a frame's draw list into an image:
- DejaVu fonts sized to the game's font metrics
- `^1`-style colour codes
- PlayStation or Xbox button glyphs
- materials approximated by name, with alignment, rotation and texture coordinates

`render/checks.py` lints each frame for:
- text and shapes that are off-screen, overlapping or have NaN coordinates
- CPU faults and unhandled game calls
- writes into emulator-owned memory

---

## Case studies

**Guga / Kebab (PS3, Black Ops II 1.19).** The menu writes its detours with syscall 905. Each detour copies four game instructions into a cave and branches to the handler's OPD. It hooks the per-frame render function at `0x76BD90` and the `cellPadGetData` import stub at `0x8DDD84` to read the controller. It finds the screen size in two EBOOT BSS globals (`0x01C1DAAC` = 1280, `0x01C1DAB0` = 720) and keeps its in-match flag inside the PRX. GugaView reproduces the menu's whole frame. A run of the original Kebab integration harness on GugaView's interpreter and on the reference simulator produced **16,782 identical draw calls**.

**Zhiva BO2 (Xbox 360, Black Ops II TU18).** Boot takes about 0.2 s of wall time. In that time the plugin:
1. waits for title ID `415608C3`
2. checks that the game module is `default_mp.xex`
3. reads the retail flag and kernel version
4. patches 13 game locations and detours 17 functions

It reads the controller itself through `XamInputGetState`. GugaView's hook discovery finds that it draws from its detour of `0x828B9F58`. The engine calls it makes identify the TU18 renderer:

| Function | Address |
|---|---|
| `R_AddCmdDrawText` | `0x828B8BA0` |
| `R_AddCmdDrawStretchPic` | `0x828B86C0` |
| `R_TextWidth` | `0x828B6FD8` |
| `DB_FindXAssetHeader` | `0x822CAE50` |
| `Dvar_FindVar` | `0x82496430` |

<p align="center">
  <img src="docs/images/zhiva-bo2-x360.png" alt="Zhiva BO2 menu on Xbox 360 rendered by GugaView" width="420">
  <br>
  <sub>Zhiva BO2 (Xbox 360 TU18), opened and navigated by an input script on the stand-in engine.</sub>
</p>

---

## Supported games

**PlayStation 3** (`.sprx` / `.prx`)

| Game | Build | Profile | Menus tested | Game file |
|---|---|---|---|---|
| Black Ops II | TU 1.19 (NPUB31055) | `bo2_119` | Guga, Kebab, Genisys, Lunar, Nexus Reflex, TheErsysEnding | real EBOOT or synthetic stand-in |
| World at War | MP (HEN EBOOT) | `waw` | Paradise | real EBOOT or synthetic stand-in |
| Modern Warfare 2 | TU 1.14 MP (NPUB30585 / BLUS30377) | `mw2` | Synergy Framework, Bonk | real `default_mp` or synthetic stand-in |

**Xbox 360** (`.xex`; `--game auto` picks the profile from the file and PE name)

| Game | Title update | Title ID | Profile | Status |
|---|---|---|---|---|
| Black Ops II | TU18 | `415608C3` | `bo2_tu18` | Supported and tested (Zhiva BO2, Anti Crash Plugin) |
| Call of Duty 4 | TU4 | `415607E6` | `cod4_x360` | Supported and tested (Zhiva COD4) |
| World at War | TU7 | `4156081C` | `waw_x360` | Supported and tested (Zhiva WAW) |
| Black Ops | TU11 | `41560855` | `bo1_tu11` | Implemented (Zhiva BO1, Zhiva BO1Host via GSC) |
| Ghosts | TU17 | `415608FC` | `ghosts_tu17` | Implemented (Zhiva Ghosts) |
| Modern Warfare 2 | TU9 | `41560817` | `mw2_tu9` | Work in progress |
| Modern Warfare 3 | TU24 | `415608CB` | `mw3_tu24` | Early research |

---

## Getting started

Requires Python 3.10 or newer.

```bash
git clone https://github.com/Gioooooooooo/gugaview.git
cd gugaview
pip install -e ".[gui,disasm]"      # Pillow, plus pygame for the window and capstone for the disassembly view
python -m gugaview gui               # or: gugaview gui
```

To build a standalone Windows executable, run `packaging\build_exe.bat`. The output goes to `dist\GugaView\`.

### Configuration

Settings live in `gugaview.json`, next to the executable or in `%APPDATA%\GugaView\`. Most paths can also be set with environment variables.

```json
{
  "scetool_path": "C:\\tools\\scetool\\scetool.exe",
  "xextool_path": "C:\\tools\\xextool.exe",
  "eboot_paths": { "bo2_119": "C:\\dumps\\bo2\\EBOOT.elf" },
  "game_exe_paths": { "bo2_tu18": "C:\\dumps\\bo2\\default_mp.xex" },
  "background": "dark"
}
```

| Key | Environment variable | Purpose |
|---|---|---|
| `scetool_path` | `GUGAVIEW_SCETOOL` | Decrypts `.sprx`. A non-`.exe` (Linux) build runs through WSL, using `scetool_wsl_distro`. |
| `xextool_path` | `GUGAVIEW_XEXTOOL` | Unpacks encrypted `.xex`. `tools\xexunpack.cmd` can be used instead. |
| `eboot_paths` | `GUGAVIEW_EBOOT_BO2_119`, … | Optional decrypted PS3 game executable. Without it, the synthetic stand-in is used. |
| `game_exe_paths` | | Optional decrypted Xbox 360 `default_mp.xex`, which must match the profile's title update. |
| `keymap` | | Keyboard remapping, for example `{"k": "triangle"}`. |

---

## Usage

### Desktop GUI

Open a file with `Ctrl+O` or drag it onto the window. The menu reloads automatically when the file changes on disk, and recorded input is replayed so the menu returns to the same page after every rebuild.

| Keyboard | PS3 | Xbox 360 | | Key | Action |
|---|---|---|---|---|---|
| Arrows | D-pad | D-pad | | F1 | Help |
| Enter / Space | Cross | A | | F2 | Run / pause |
| Backspace / Esc | Circle | B | | F3 / F4 | Step 1 / 10 frames |
| X | Square | X | | F5 / F6 | Record / replay input |
| V | Triangle | Y | | F7 / F8 | Save / load recording |
| Q / E | L1 / R1 | LB / RB | | F9 | Reload |
| 1 / 3 | L2 / R2 | LT / RT | | F12 | Screenshot |
| Z / C | L3 / R3 | LS / RS | | Ctrl+C / Ctrl+S | Copy / save frame JSON |
| Tab / S | Select / Start | Back / Start | | + / − | Speed |

Game controllers work too. The inspector has these tabs:
- **Draws**: every draw call, with its position, size, colour, font, material and the menu code address that issued it. Clicking a draw outlines it on screen.
- **Boot**: installed hooks, patches, imports and unhandled game calls.
- **Log**: the menu's printf and TTY output.
- **Checks**: lint results.

### Command line

```text
gugaview render  FILE [--game G] [--frames N] [--press SCRIPT] [--hold] [--out f.png] [--json f.json]
                      [--all-frames DIR] [--scale 2] [--bg dark|black|checker|image.png] [--debug-materials]
gugaview check   FILE [input options] [--strict] [--json findings.json]
gugaview inspect FILE [input options]                 # boot report + draw table
gugaview watch   FILE --src DIR --cmd "build command" [--out f.png] [--once]
gugaview gui [FILE]
gugaview mcp
```

**Input scripts** are comma-separated events:
- `button@frame` taps a button for 3 frames
- `button@start-end` holds it for a range of frames
- `+` combines buttons

For example, `"l1+r3@5, down@20, down@30, cross@40-41"`. Button names are `cross circle square triangle up down left right l1 r1 l2 r2 l3 r3 start select`, plus the Xbox names `a b xb_x y lb rb lt rt ls rs back`.

```bash
gugaview render BO2.xex --frames 50 --press "left@4,down@14,down@24,a@34" --out out/zhiva_bo2.png
```

`render` writes three files: a PNG, a JSON file with the boot report and every draw call of the last frame, and a log. It exits with code 2 if the menu hit a CPU fault. `check` exits 2 on errors, and 1 on warnings when `--strict` is set.

### MCP server

`gugaview mcp` exposes the emulator over the Model Context Protocol, so an AI assistant can load a menu, press buttons, render frames and read draw lists while editing menu code.

```json
{ "mcpServers": { "gugaview": { "command": "gugaview-cli.exe", "args": ["mcp"] } } }
```

The server provides these tools:
- `load(path)`, `boot_report`, `reload`
- `press(buttons, frames)`, `hold`, `release`, `step(frames)`
- `render(scale, frames, highlight)`, which returns a PNG
- `draws(kind, text)`, `check`

### Web preview

`web/` is a static site that runs the GugaView Python package in a Web Worker through Pyodide (Python compiled to WebAssembly). To try it, run `python -m http.server 8000 --directory web` and open `http://localhost:8000`.
- Visitors drop a menu and drive it with an on-screen controller or the keyboard.
- Files never leave the browser tab.
- The page includes pre-recorded captures of PS3 and Xbox 360 menus.
- Encrypted `.sprx` files need the visitor's own scetool keys file. Decrypted `.prx` files need nothing extra.

---

## Testing and validation

| Test | What it covers |
|---|---|
| `tests/test_core_unit.py` | Memory, carries, rotates, VMX, floating-point corner cases, hooks / `HOOK_JUMP` / `PASS`, nested calls, cooperative stops, self-modifying code |
| `tests/test_core_coverage.py` | Disassembles real menus and EBOOT code with capstone and checks that every instruction is supported. Result: **0 unsupported instructions** across Guga, Genisys, Lunar, TheErsysEnding, Nexus Reflex and BO2's EBOOT text |
| `tests/test_core_diff.py` | Differential fuzzing: **30,000 random instruction cases** against an independent reference simulator, with **0 mismatches**. The run found five places where the reference was wrong (wrapping `rlwinm` masks, double-rounded `fmadd`, division by −0.0, `bc` with BO=20, `fctiwz` of NaN). They are documented in the test |
| `tests/test_core_kebab.py` | The Kebab menu's integration scenario on both interpreters: 16,782 draw calls identical |
| `tests/test_core_bench.py` | Steady-state interpreter speed on the real menu loop |
| `tests/test_x360.py` | VMX128 decoding; a hand-assembled synthetic Xbox 360 plugin (DllMain, threads, title check, `PatchInJump`, XInput, VMX128 maths, draws); the real Anti Crash Plugin and Zhiva BO2 when present |
| `tests/test_x360_cod4.py`, `tests/test_x360_waw.py` | Zhiva COD4 and Zhiva WAW boot, open, navigate and draw on the stand-in engines |
| `tests/test_frontend.py` | Rasterizer, lint checks, input scripts, CLI, headless GUI and an MCP round trip |
| `tests/test_runtime_boot.py` | Boots every PS3 test menu, opens it with its button combo and reports its status |

Run any test with `python tests/<name>.py`. Tests that need menu binaries, game executables or the reference simulator look under `testdata/`, which is not distributed.

---

## Project layout

```text
gugaview/
  core/        cpu.py (PPC64 interpreter) · vmx128.py (Xenon) · memory.py (paged address space)
  loader/      elf.py · prx.py · self.py (PS3) · xex.py · lzx.py (Xbox 360)
  hle/         syscalls.py · imports.py · nids.py · threads.py · printf.py · vfs.py (PS3)
  hle/x360/    kernel.py · exports.py (xboxkrnl / xam, ordinal tables from Xenia)
  game/        engine profiles: bo2_119 · waw · mw2 · synth_* (PS3); x360_base · bo2_tu18 · cod4_x360 ·
               waw_x360 · bo1_tu11 (+ bo1_gsc) · ghosts_tu17 · mw2_tu9 · mw3_tu24 (Xbox 360)
  session.py   PS3 session: load → boot → frame(pad) → Frame
  session360.py Xbox 360 session (XEX DLL plugins)
  render/      raster.py (frame → image) · checks.py (lint)
  app/         cli.py · gui.py (pygame) · mcp_server.py · config.py
  model.py     DrawCmd / Frame / PadState: the contract between emulator and front ends
tools/         ppcdis.py (quick PPC disassembler) · xexunpack.py (standalone XEX unpacker) · un7z.py
web/           browser build (Pyodide worker, UI, recorded captures)
packaging/     PyInstaller spec and Windows build script
tests/         unit, coverage, differential, integration and benchmark tests
DESIGN.md      internal contracts between the modules
```

---

## Keys, dumps and scope

GugaView is a preview and preservation tool for mod menus. It does not run games and shows nothing of the game world behind a menu.
- **Not in the repository:** game executables, console dumps, menu plugins and Sony keys. Encrypted inputs are decrypted with the user's own tools (scetool, xextool) and dumps.
- **The `gugaview` package** contains no Microsoft keys.
- **The standalone `tools/xexunpack.py`** contains the publicly documented XEX2 retail key, the same one used by the Xenia emulator, so it can stand in for xextool.

## Acknowledgements

- [Xenia](https://github.com/xenia-project/xenia): Xbox 360 export ordinal tables and VMX128 decoding tables (BSD licence, see `gugaview/hle/x360/LICENSE-xenia.txt`).
- [libmspack](https://www.cabextract.org.uk/libmspack/): the `lzxd` LZX decompressor that `loader/lzx.py` follows.
- [DejaVu fonts](https://dejavu-fonts.github.io/): substitute UI font (`gugaview/render/fonts/LICENSE-DejaVu.txt`).
- [Pyodide](https://pyodide.org/): runs the Python emulator in the browser.
- [Capstone](https://www.capstone-engine.org/): optional disassembly in the inspector and the coverage test.
