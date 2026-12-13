"""gugaview command line.

  gugaview render  <file> [--frames N] [--press "l1+r3@5,down@20,cross@30"] [--out f.png] [--json f.json] ...
  gugaview check   <file> [same input options] [--strict]
  gugaview inspect <file> [same input options]
  gugaview watch   <file> --src DIR --cmd "python tools/patch_visuals.py" [--out f.png]
  gugaview gui     [file]
  gugaview mcp
Add --fake to any command to use the capture-replay FakeSession instead of the emulator.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from ..model import Frame
from .config import load_config
from .runtime import open_session, parse_script, pad_at, script_length, to_plain, menu_hints


def _input_args(p):
    p.add_argument("file", nargs="?", help=".prx / .sprx / .elf (decrypted PRX, or SPRX decrypted via scetool) or .xex (Xbox 360 plugin)")
    p.add_argument("--game", default="bo2_119", help="PS3 profile (bo2_119); for .xex: bo2_tu18 or auto (default)")
    p.add_argument("--fake", action="store_true", help="use the capture-replay FakeSession (no emulator)")
    p.add_argument("--config", help="path to gugaview.json")
    p.add_argument("--frames", type=int, help="frames to run (default: script length + 30, min 60)")
    p.add_argument("--press", default="", help='input script, e.g. "l1+r3@5,down@20-24,cross@30"')
    p.add_argument("--hold", action="store_true", help="each scripted press stays held until the next event")
    p.add_argument("--tap", type=int, help="frames a scripted press is held (default from config, 3)")
    p.add_argument("--scale", type=float, default=1.0)
    p.add_argument("--bg", help="background: dark | black | checker | image path")
    p.add_argument("--debug-materials", action="store_true")


def _run(args, cfg, keep_all=False, on_frame=None):
    s = open_session(args.file, game=args.game, fake=args.fake, config=cfg)
    t0 = time.perf_counter()
    report = s.boot()
    boot_ms = (time.perf_counter() - t0) * 1000
    events = parse_script(args.press, tap=args.tap or cfg.tap_frames, hold_until_next=args.hold)
    n = args.frames or max(60, script_length(events))
    frames, pads, last = [], [], None
    for i in range(n):
        pad = pad_at(events, i)
        try:
            last = s.frame(pad)
        except Exception as e:
            last = Frame(index=i, time_ms=0, error=f"{type(e).__name__}: {e}")
        pads.append(int(pad.buttons))
        if keep_all:
            frames.append(last)
        else:
            frames = (frames + [last])[-8:]
            pads = pads[-8:]
        if on_frame:
            on_frame(i, last)
        if last.error:
            break
    return s, report, boot_ms, frames, pads, last


def cmd_render(args, cfg):
    from ..render.raster import Renderer
    rend = Renderer(scale=args.scale, supersample=cfg.supersample, background=args.bg or cfg.background,
                    debug_materials=args.debug_materials)
    if args.all_frames:
        os.makedirs(args.all_frames, exist_ok=True)
    def each(i, f):
        if args.all_frames:
            rend.render(f).save(os.path.join(args.all_frames, f"frame_{i:05d}.png"))
    s, report, boot_ms, frames, pads, last = _run(args, cfg, on_frame=each)
    out = args.out or "frame.png"
    rend.render(last).save(out)
    jpath = args.json or os.path.splitext(out)[0] + ".json"
    data = {"file": args.file, "game": args.game, "boot_ms": round(boot_ms, 1), "boot": to_plain(report),
            "menu_hints": menu_hints(s), "frame": last.to_json(),
            "unhandled": to_plain(getattr(s, "unhandled", []))}
    with open(jpath, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    log_lines = list(getattr(s, "log", []) or [])
    for f in frames:
        log_lines += list(f.log)
    with open(os.path.splitext(out)[0] + ".log", "w", encoding="utf-8") as fh:
        fh.write("\n".join(map(str, log_lines)))
    texts = [t for t in last.texts() if t][:12]
    print(f"frame {last.index}: {len(last.draws)} draws, {last.instructions} instr, {last.wall_ms:.1f} ms")
    print(f"wrote {out}, {jpath}")
    if texts:
        print("texts:", " | ".join(texts))
    if last.error:
        print("CPU FAULT:", last.error, file=sys.stderr)
        return 2
    return 0


def cmd_check(args, cfg):
    from ..render.checks import check_frame, check_sequence, check_session, worst
    s, report, boot_ms, frames, pads, last = _run(args, cfg, keep_all=True)
    findings = check_frame(last) + check_sequence(frames, pads) + check_session(s)
    if isinstance(report, dict) and report.get("error"):
        from ..render.checks import Finding
        findings.insert(0, Finding("error", "boot", str(report["error"])))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump([f.to_json() for f in findings], fh, indent=1)
    for f in findings:
        print(f)
    w = worst(findings)
    print(f"{len(findings)} findings, worst: {w if findings else 'none'}")
    if w == "error":
        return 2
    if w == "warn" and args.strict:
        return 1
    return 0


def _hexify(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return hex(v) if v >= 0x1000 else v
    if isinstance(v, (list, tuple)):
        return [_hexify(x) for x in v]
    if isinstance(v, dict):
        return {k: (_hexify(x) if k != "count" else x) for k, x in v.items()}
    return v


def cmd_inspect(args, cfg):
    from ..render.raster import cmd_rect, strip_codes
    s, report, boot_ms, frames, pads, last = _run(args, cfg)
    print(f"== boot ({boot_ms:.0f} ms)")
    print(json.dumps(to_plain(report), indent=1)[:8000])
    hooks = to_plain(getattr(s, "hooks", []))
    if hooks:
        print(f"== hooks ({len(hooks)})")
        for h in hooks[:80]:
            print("  ", _hexify(h))
    un = to_plain(getattr(s, "unhandled", []))
    if un:
        print(f"== unhandled game calls ({len(un)})")
        for u in un[:80]:
            print("  ", _hexify(u))
    hint = menu_hints(s)
    if hint:
        print("== menu:", hint)
    print(f"== frame {last.index}: {len(last.draws)} draws" + (f"  ERROR {last.error}" if last.error else ""))
    print(f"{'seq':>4} {'kind':7} {'x':>7} {'y':>7} {'w':>7} {'h':>7}  {'rgba':23} caller    what")
    for d in last.draws:
        x, y, w, h = cmd_rect(d) if d.kind == "text" else (d.x, d.y, d.w, d.h)
        what = repr(strip_codes(d.text)) if d.kind == "text" else (d.material or "white")
        col = ",".join(f"{c:.2f}" for c in d.color)
        print(f"{d.seq:4} {d.kind:7} {x:7.1f} {y:7.1f} {w:7.1f} {h:7.1f}  {col:23} {d.caller:#08x} {what}")
    return 2 if last.error else 0


def _snapshot(src):
    snap = {}
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "output", "build")]
        for f in files:
            if f.endswith((".py", ".prx", ".sprx", ".bin", ".json", ".txt", ".c", ".cpp", ".h")):
                p = os.path.join(root, f)
                try:
                    snap[p] = os.path.getmtime(p)
                except OSError:
                    pass
    return snap


def cmd_watch(args, cfg):
    src = args.src or os.path.dirname(os.path.abspath(args.file))
    print(f"watching {src} (Ctrl+C to stop)")
    last = None
    while True:
        snap = _snapshot(src)
        if args.file and os.path.exists(args.file):
            snap[args.file] = os.path.getmtime(args.file)
        if snap != last:
            last = snap
            if args.cmd:
                print(f"$ {args.cmd}")
                r = subprocess.run(args.cmd, shell=True, cwd=args.cwd or src)
                if r.returncode != 0:
                    print(f"build failed ({r.returncode}); not rendering")
                    if args.once:
                        return r.returncode
                    time.sleep(args.interval)
                    last = _snapshot(src)
                    continue
                last = _snapshot(src)
            rc = cmd_render(args, cfg)
            print(f"render rc={rc} at {time.strftime('%H:%M:%S')}")
            if args.once:
                return rc
        time.sleep(args.interval)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gugaview", description="Render PS3 SPRX mod menus without a PS3.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("render", help="boot, play an input script, write PNG + JSON + log")
    _input_args(p)
    p.add_argument("--out", "-o")
    p.add_argument("--json")
    p.add_argument("--all-frames", metavar="DIR")
    p = sub.add_parser("check", help="run lint checks on the frames")
    _input_args(p)
    p.add_argument("--json")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings")
    p = sub.add_parser("inspect", help="boot report + draw list table")
    _input_args(p)
    p = sub.add_parser("watch", help="rebuild on source change, re-render (AI loop)")
    _input_args(p)
    p.add_argument("--src", help="directory to watch (default: the file's folder)")
    p.add_argument("--cmd", help="build command run before each render")
    p.add_argument("--cwd")
    p.add_argument("--out", "-o")
    p.add_argument("--json")
    p.add_argument("--all-frames", metavar="DIR")
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--once", action="store_true", help="build+render once and exit")
    p = sub.add_parser("gui", help="open the GugaView window")
    p.add_argument("file", nargs="?")
    p.add_argument("--game", default="bo2_119", help="PS3 profile (bo2_119); for .xex: bo2_tu18 or auto (default)")
    p.add_argument("--fake", action="store_true")
    p.add_argument("--config")
    p = sub.add_parser("mcp", help="run the MCP stdio server")
    p.add_argument("--config")
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = load_config(getattr(args, "config", None))
    if args.cmd == "gui":
        from .gui import run_gui
        return run_gui(args.file, game=args.game, fake=args.fake, config=cfg)
    if args.cmd == "mcp":
        from .mcp_server import serve
        return serve(cfg)
    if not args.file and not args.fake:
        ap.error("a file is required (or --fake)")
    from ..loader.self import DecryptError
    from ..loader.xex import XexError
    try:
        return {"render": cmd_render, "check": cmd_check, "inspect": cmd_inspect, "watch": cmd_watch}[args.cmd](args, cfg)
    except (XexError, DecryptError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
