# GugaView (with Xbox 360 support: GugaView360)

Render PS3 SPRX and Xbox 360 XEX mod menus **without a console**. GugaView loads a menu plugin (`.prx`, or `.sprx` decrypted through
your own scetool), runs its real PowerPC code on a simulated Cell PPU, fakes the game engine at the game boundary
(Black Ops 2 TU 1.19 first), and records every draw call the menu makes. You see the frames live in a window; the CLI
and an MCP server give the same frames to an AI as PNG + JSON.

It is a preview tool: what you see is the menu's own layout, colours, animation and navigation, drawn with a
substitute font (DejaVu Sans Condensed) and approximated materials. It does not show the game world behind the menu,
real boot timing or system pop-ups.

## Quick start

```
GugaView.exe                          open the window, then Ctrl+O or drag a .sprx/.prx onto it
GugaView.exe menu.sprx                open straight away
gugaview-cli.exe render menu.prx --press "l1+r3@5,down@20,cross@30" --out shot.png
```

From source: `pip install pillow pygame capstone`, then `python -m gugaview ...` in this folder.
Build the exe on Windows: `packaging\build_exe.bat` -> `dist\GugaView\`.

### Decrypting .sprx

No Sony keys ship with GugaView. Point it at the scetool you already use, in `gugaview.json` (next to the exe, or
`%APPDATA%\GugaView\gugaview.json`) or the `GUGAVIEW_SCETOOL` environment variable:

```json
{
  "scetool_path": "C:\\Users\\you\\tools\\scetool\\scetool.exe",
  "scetool_wsl_distro": "Arch",
  "eboot_paths": {"bo2_119": "C:\\Users\\you\\Documents\\gugabo2sprx\\EBOOT\\CEX - HEN\\EBOOT.elf"},
  "background": "dark"
}
```

On Windows a scetool path that is not a `.exe` (a Linux build) is run through WSL automatically; give its Windows path and set `scetool_wsl_distro` (default `Arch`). A decrypted `.prx` needs no scetool. `eboot_paths` points at
the decrypted game executable so menus that read game data get real values (`GUGAVIEW_EBOOT_BO2_119` overrides it).

## Window

| Key | PS3 | | Key | Action |
|---|---|---|---|---|
| Arrows | D-pad | | F1 | help overlay |
| Enter / Space | Cross | | F2 | run / pause |
| Backspace / Esc | Circle | | F3 / F4 | step 1 / 10 frames |
| X | Square | | F5 / F6 | record input / replay it |
| V | Triangle | | F7 / F8 | save / load recorded input |
| Q / E | L1 / R1 | | F9 | reload the file (auto when it changes on disk) |
| 1 / 3 | L2 / R2 | | F12 | screenshot |
| Z / C | L3 / R3 | | Ctrl+O | open file |
| Tab / S | Select / Start | | Ctrl+C / Ctrl+S | copy / save frame JSON |
| | | | + / - | speed |

Game controllers work too (DualShock/DualSense by name, otherwise Xbox layout). Keys can be remapped in
`gugaview.json` under `"keymap"` (`{"k": "triangle"}`).

Inspector tabs: **Draws** (every draw call; click a row or click on the view to select and outline it; shows
position, size, colour, font, material and the menu code address that drew it), **Boot** (hooks the menu installed,
imports, unhandled game calls), **Log** (the menu's printf/tty output), **Checks** (lint results), **Help**.
When the loaded file changes on disk GugaView reloads it and replays your input, so the menu comes back to the
same page after every rebuild.

## CLI

```
gugaview render  FILE [--frames N] [--press SCRIPT] [--hold] [--out f.png] [--json f.json] [--all-frames DIR]
                      [--scale 2] [--bg dark|black|checker|image.png] [--debug-materials]
gugaview check   FILE [same input options] [--strict] [--json findings.json]
gugaview inspect FILE [same input options]          boot report + draw table
gugaview watch   FILE --src DIR --cmd "python tools/patch_visuals.py" [--out f.png] [--once]
gugaview gui [FILE]      gugaview mcp
```
Add `--fake` to any command to use a capture replay of the Guga menu instead of the emulator (for UI testing).

Input scripts: `buttons@frame` taps for 3 frames, `buttons@start-end` holds, comma separated:
`"l1+r3@5, down@20, down@30, cross@40-41"`. Buttons: cross circle square triangle up down left right l1 r1 l2 r2
l3 r3 start select.

`render` writes the PNG, a JSON file (boot report + every draw call of the last frame) and a `.log`. Exit code 2 =
the menu hit a CPU fault. `check` exits 2 on errors (faults, NaN coordinates), 1 on warnings with `--strict`.

## AI workflow

1. Edit the menu (for the Guga build: a `tools/*_gui.py` module, then `python tools/patch_visuals.py`).
2. `gugaview render output/Guga_BO2_visual.prx --press "l1+r3@5,down@20" --out out/now.png`
3. Look at `out/now.png`, read `out/now.json` for exact positions/colours, run `gugaview check` for problems.
4. Repeat. `gugaview watch ... --cmd "python tools/patch_visuals.py"` does 2 after every save.

### MCP server (Claude desktop)

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "gugaview": {
      "command": "C:\\path\\to\\GugaView\\gugaview-cli.exe",
      "args": ["mcp"]
    }
  }
}
```
From source use `"command": "python", "args": ["-m", "gugaview", "mcp"], "cwd": "C:\\path\\to\\gugaview"`.
Tools: `load(path)`, `boot_report`, `press(buttons, frames)`, `hold`, `release`, `step(frames)`,
`render(scale, frames, highlight)` (returns the PNG), `draws(kind, text)`, `check`, `reload`.

## Xbox 360 menus (.xex)

Open a `.xex` plugin exactly like a `.sprx` (window, `Ctrl+O`, drag and drop, CLI, MCP). GugaView sees the XEX2 header
and switches to the Xbox side (`session360.py`):

* the plugin's own PowerPC code runs on the same interpreter with the Xenon additions (VMX128's 128 vector registers,
  32/128-byte `dcbz`, MSR moves): `core/vmx128.py`
* DllMain runs first, then the threads it creates; xboxkrnl/xam imports are resolved by ordinal to the HLE in
  `hle/x360/kernel.py` (threads, Sleep, TLS, events, DbgPrint/sprintf, XexGetModuleHandle / XexGetProcedureAddress,
  RtlImageXexHeaderField, XamGetCurrentTitleId, XamInputGetState, XNotifyQueueUI, user name/XUID, ...)
* game patches are plain stores (PatchInJump, HookFunctionStart, PatchModuleImport): every write into game code is
  recorded, detours are decoded, and each detoured game function is called once per frame for a while; the ones
  that draw are kept as render hooks (`Draws` shows them, `session.render_hooks`)
* pad: your keyboard / controller becomes XInput (A = Enter/Space, B = Backspace/Esc, X = `X`, Y = `V`, LB/RB =
  `Q`/`E`, LT/RT = `1`/`3`, LS/RS = `Z`/`C`, Back = Tab, Start = `S`); Xbox glyphs are drawn for `^B...^` codes
* input scripts accept Xbox names too: `a b y lb rb lt rt ls rs back` (`x` stays PS3 cross; Xbox X is `xb_x`)

Game profiles: `bo2_tu18` (Black Ops II MP TU18, title 415608C3). `--game auto` (the default for .xex) picks the
profile from the file / PE name.

### Unpacking

No Microsoft keys ship with GugaView. Unencrypted plugins load directly, including LZX-compressed ones (the LZX
decoder is plain decompression, `loader/lzx.py`). Encrypted plugins are unpacked by your own xextool:

```json
{ "xextool_path": "C:\\path\\to\\xextool.exe" }
```
(or `GUGAVIEW_XEXTOOL`). GugaView runs `xextool -e u -c u -o out.xex in.xex` and caches the result.

### The game: stand-in or your default_mp.xex

Without a game executable GugaView uses a stand-in title: game code is all `blr` (unknown engine calls return 0 and
are listed in the boot report with their arguments), data is zero pages on demand, and a small import table lets
PatchModuleImport-style hooks (XamInputGetState) work. Many plugins check a fingerprint in the game before they patch
(the Anti Crash Plugin compares the string at 0x82015E04 with "nonce"); profiles plant known ones in `pokes`.
For full fidelity point GugaView at your decrypted TU-patched executable:

```json
{ "game_exe_paths": { "bo2_tu18": "C:\\dumps\\bo2\\default_mp.xex" } }
```

The exe must be the build the profile's addresses belong to (`bo2_tu18`: title update 18). GugaView checks that the
profile's engine functions are function starts in it (`X360Profile.exe_mismatch`); a disc build or another TU is
ignored with a warning ("game exe is version 0x4 but the menu profile targets TU18 ...; using the stand-in engine at
TU18 addresses"), because running its unrelated code at TU18 addresses only crashes. The stand-in is what the
`bo2_tu18` profile is built and tested against.

Engine HLE on the 360 follows the PPC64-style ABI: every argument takes an 8-byte slot (floats use one too, in
f1..f13), slots 0-7 are r3..r10, slots 8+ are at caller r1 + 0x50 + 8*n (u32 at +4). So `R_AddCmdDrawText` gets its
colour and style from the stack, like on the PS3 (`Engine360.iarg`).

### Zhiva BO2 (BO2.xex, TU18)

Boots in ~0.2 s: waits for title 415608C3, checks the game module name `default_mp.xex`, the retail flag at
0x8E038610 and kernel 2.0.17559, patches 13 game locations and detours 17 functions. It draws from its detour of
0x828B9F58 and reads the pad itself with XamInputGetState. Open/close: **D-pad Left** (with LT released); Up/Down
move, A toggles, RB cycles the tabs (Main, Aimbot, ESP, Settings, Players). Items need ~125 ms between presses (the
menu's input delay), so space script presses ~10 frames apart:

```
gugaview-cli render BO2.xex --frames 50 --press "left@4,down@14,down@24,a@34" --out out\zhiva_bo2_nav.png
```

### Zhiva COD4 (COD4.xex, COD4 MP TU4, profile `cod4_x360`)

Stand-in only (no game exe). Waits for title 415607E6, checks `default_mp.xex`, the retail flag and kernel 17559,
makes 27 game patches / 11 detours and draws from its detour of 0x8216CAA0. Its game addresses (call table at menu
0x90050360) are documented in `gugaview/game/cod4_x360.py`. Same controls as Zhiva BO2: **D-pad Left** opens
(LT released), Up/Down, A, tabs Main / Aimbot / ESP / Settings / Players. Test: `python tests/test_x360_cod4.py`.

### Zhiva WAW (WAW.xex, World at War MP TU7, profile `waw_x360`)

Stand-in only (no game exe). Waits for title 4156081C, checks `default_mp.xex`, the retail flag and kernel 17559,
makes 33 game patches / 12 detours and draws from its detour of 0x82402A00. Its game addresses (a table the menu
fills at boot, copied to menu 0x9005A564) are documented in `gugaview/game/waw_x360.py`. **D-pad Left** opens
(LT released), Up/Down, A, LB/RB tabs Main / Aimbot / ESP / Settings / Players. Test: `python tests/test_x360_waw.py`.

### Tests

`python tests/test_x360.py`: VMX128 decoding, a hand-assembled synthetic BO2 plugin (DllMain, thread, title check,
PatchInJump hook, XInput, VMX128 maths, draws) and, if present, the real unencrypted Anti Crash Plugin
(`testdata/x360/other`): boots, passes its TU18 check, 13 patches + 2 hooks.

## Layout

```
gugaview/model.py        DrawCmd / Frame / PadState
gugaview/core/           memory + PPC64 interpreter
gugaview/loader/         EBOOT / PRX / SELF loaders
gugaview/hle/            syscalls, library imports by NID, threads
gugaview/game/           game profiles (bo2_119)
gugaview/session.py      load -> boot -> frame(pad)
gugaview/render/         raster.py (frame -> image), checks.py (lint)
gugaview/app/            cli, gui (pygame), mcp_server, config, fake_session
packaging/               PyInstaller spec + build_exe.bat
gugaview/session360.py   Xbox 360 session (XEX DLL plugins)
gugaview/core/vmx128.py  Xenon CPU additions (VMX128, dcbz128, MSR)
gugaview/loader/xex.py   XEX2 loader (+ lzx.py)
gugaview/hle/x360/       xboxkrnl / xam HLE, export tables (from Xenia, BSD)
gugaview/game/x360_*.py  Xbox profile base + detection; bo2_tu18.py
tools/ppcdis.py          tiny PPC disassembler for quick looks
```

Fonts: DejaVu (Bitstream Vera licence, `gugaview/render/fonts/LICENSE-DejaVu.txt`).

## Web preview

The static browser preview is in `web/`. Serve that directory over HTTP (for example, `python -m http.server 8000 --directory web`) and open `http://localhost:8000`. The page runs the PS3 emulator in a browser worker and includes recorded Xbox 360 renderer captures. It does not ship game executables, console dumps, plugin binaries, or decryption keys.
