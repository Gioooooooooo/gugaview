"""Minimal MCP stdio server for GugaView (JSON-RPC 2.0, newline-delimited). No dependency on the `mcp` package.

Tools: load, boot_report, press, hold, release, step, render, draws, check, reload.
Run with `gugaview mcp` (or `gugaview-cli.exe mcp`). Logs go to stderr; stdout carries protocol only.
"""
from __future__ import annotations

import base64
import io
import json
import sys
import traceback

from ..model import BUTTON_NAMES
from .config import Config, load_config
from .runtime import Controller, menu_hints, to_plain

PROTOCOL = "2024-11-05"
BTN_HELP = "Buttons joined with '+': " + ", ".join(sorted(BUTTON_NAMES))

TOOLS = [
    {"name": "load", "description": "Load a PS3 menu plugin (.sprx/.prx/.elf) or an Xbox 360 menu plugin (.xex) "
                                    "and boot it in the emulator. "
                                    "Returns the boot report (hooks installed, unhandled game calls).",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Path to the .sprx/.prx/.xex on this computer"},
         "game": {"type": "string", "default": "bo2_119",
                  "description": "PS3 profile, or for .xex an Xbox profile (bo2_tu18) / auto"},
         "fake": {"type": "boolean", "default": False, "description": "Use the capture-replay fake session"}},
         "required": ["path"]}},
    {"name": "boot_report", "description": "Boot report of the loaded menu: module, hooks, imports, unhandled calls.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "press", "description": "Tap buttons for a few frames, then release. " + BTN_HELP,
     "inputSchema": {"type": "object", "properties": {
         "buttons": {"type": "string", "description": "e.g. 'l1+r3', 'down', 'cross'"},
         "frames": {"type": "integer", "default": 3}}, "required": ["buttons"]}},
    {"name": "hold", "description": "Keep buttons held for following steps. " + BTN_HELP,
     "inputSchema": {"type": "object", "properties": {"buttons": {"type": "string"}}, "required": ["buttons"]}},
    {"name": "release", "description": "Release held buttons (all when empty).",
     "inputSchema": {"type": "object", "properties": {"buttons": {"type": "string"}}}},
    {"name": "step", "description": "Run N frames with the currently held buttons.",
     "inputSchema": {"type": "object", "properties": {"frames": {"type": "integer", "default": 1}}}},
    {"name": "render", "description": "Render the current frame as a PNG image (optionally stepping first).",
     "inputSchema": {"type": "object", "properties": {
         "scale": {"type": "number", "default": 1.0, "description": "1.0 = 1280x720"},
         "frames": {"type": "integer", "default": 0, "description": "frames to run before rendering"},
         "highlight": {"type": "array", "items": {"type": "integer"}, "description": "draw seq numbers to outline"}}}},
    {"name": "draws", "description": "Draw calls of the current frame as JSON (filter by kind or text substring).",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string"}, "text": {"type": "string"}, "limit": {"type": "integer", "default": 400}}}},
    {"name": "check", "description": "Lint the current frame and session (off-screen, overlaps, flicker, faults).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "reload", "description": "Reload the file from disk (after a rebuild), boot again and replay the input.",
     "inputSchema": {"type": "object", "properties": {"replay": {"type": "boolean", "default": True}}}},
]


class Server:
    def __init__(self, config: Config = None):
        self.cfg = config or load_config()
        self.ctl = Controller(self.cfg)

    def _need(self):
        if not self.ctl.session:
            raise ValueError("no menu loaded - call load first")

    def _summary(self):
        f = self.ctl.last_frame
        if f is None:
            return "no frame yet"
        texts = [t for t in f.texts() if t][:25]
        s = f"frame {f.index}: {len(f.draws)} draws, {f.instructions} instructions"
        if f.error:
            s += f"\nCPU FAULT: {f.error}"
        if texts:
            s += "\ntexts: " + " | ".join(texts)
        h = menu_hints(self.ctl.session)
        if h:
            s += f"\nmenu: {h}"
        return s

    def call(self, name, a):
        c = self.ctl
        if name == "load":
            rep = c.load(a["path"], game=a.get("game", "bo2_119"), fake=bool(a.get("fake")))
            c.step(1)
            return [_text(json.dumps(to_plain(rep), indent=1, default=str)[:20000]), _text(self._summary())]
        self._need()
        if name == "boot_report":
            data = {"boot": to_plain(c.boot_report), "hooks": to_plain(getattr(c.session, "hooks", [])),
                    "unhandled": to_plain(getattr(c.session, "unhandled", [])), "menu": menu_hints(c.session)}
            return [_text(json.dumps(data, indent=1, default=str)[:30000])]
        if name == "press":
            c.press(a["buttons"], int(a.get("frames") or self.cfg.tap_frames))
            return [_text(self._summary())]
        if name == "hold":
            c.hold(a["buttons"])
            return [_text(f"holding {int(c.held):#06x}")]
        if name == "release":
            c.release(a.get("buttons"))
            return [_text(f"holding {int(c.held):#06x}")]
        if name == "step":
            c.step(int(a.get("frames") or 1))
            return [_text(self._summary())]
        if name == "render":
            if int(a.get("frames") or 0) > 0:
                c.step(int(a["frames"]))
            if c.last_frame is None:
                c.step(1)
            from ..render.raster import Renderer
            img = Renderer(scale=float(a.get("scale") or 1.0), supersample=self.cfg.supersample,
                           background=self.cfg.background).render(c.last_frame, highlight=a.get("highlight"))
            buf = io.BytesIO()
            img.save(buf, "PNG")
            return [{"type": "image", "data": base64.b64encode(buf.getvalue()).decode(), "mimeType": "image/png"},
                    _text(self._summary())]
        if name == "draws":
            f = c.last_frame or c.step(1)
            out = [d.to_json() for d in f.draws
                   if (not a.get("kind") or d.kind == a["kind"]) and (not a.get("text") or a["text"].lower() in (d.text or "").lower())]
            return [_text(json.dumps(out[:int(a.get("limit") or 400)], default=str))]
        if name == "check":
            from ..render.checks import check_frame, check_sequence, check_session
            f = c.last_frame or c.step(1)
            fs = check_frame(f) + check_sequence(c.frames_tail) + check_session(c.session)
            return [_text("\n".join(map(str, fs)) or "no findings")]
        if name == "reload":
            rep = c.reload(replay=a.get("replay", True))
            c.step(1)
            return [_text(json.dumps(to_plain(rep), indent=1, default=str)[:20000]), _text(self._summary())]
        raise ValueError(f"unknown tool {name}")

    def handle(self, msg):
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            return _ok(mid, {"protocolVersion": params.get("protocolVersion", PROTOCOL),
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": "gugaview", "version": "0.1.0"},
                             "instructions": "Render PS3 SPRX menus: load a file, press buttons, render to see the frame."})
        if method in ("notifications/initialized", "notifications/cancelled") or (mid is None and method):
            return None
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            try:
                content = self.call(params.get("name"), params.get("arguments") or {})
                return _ok(mid, {"content": content, "isError": False})
            except Exception as e:
                print(traceback.format_exc(), file=sys.stderr)
                return _ok(mid, {"content": [_text(f"{type(e).__name__}: {e}")], "isError": True})
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def _text(s):
    return {"type": "text", "text": s}


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(config: Config = None, stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    srv = Server(config)
    real_stdout = sys.stdout
    sys.stdout = sys.stderr            # anything printed by the emulator must not corrupt the protocol stream
    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            else:
                resp = srv.handle(msg)
            if resp is not None:
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()
    finally:
        sys.stdout = real_stdout
    return 0
