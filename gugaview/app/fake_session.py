"""FakeSession: replays real emulated draws of the user's Guga menu (captured by the old Kebab-only harness)
so the renderer / GUI / CLI / MCP can be developed and tested without the CPU core. Behind `--fake`.

Behaviour: menu starts open; circle closes it; L1+R3 opens it (fade in); up/down move a selection bar over
the option rows; a short rainbow segment scrolls along the top edge so animation is visible.
"""
from __future__ import annotations

import colorsys
import json
import os
import sys
import time

from ..model import Button, DrawCmd, Frame, PadState

MENU_HINTS = "Fake session: L1+R3 open, Circle close, Up/Down move"


def _data_path(name):
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "gugaview", "app", "data", name)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", name)


def load_capture(path=None):
    path = path or os.environ.get("GUGAVIEW_FAKE_CAPTURE") or _data_path("fake_capture.json")
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    out = []
    for i, c in enumerate(raw):
        kind = c.get("kind", "Rect")
        col = tuple(c.get("color", (1, 1, 1, 1)))
        if kind == "Text":
            sc = float(c.get("scale", 1.0))
            out.append(DrawCmd("text", float(c["x"]), float(c["y"]), color=col, text=c.get("text", ""),
                               font="fonts/normalFont", font_px=24.0, scale_x=sc, scale_y=sc,
                               align=int(c.get("align", 0) or 0), seq=i))
        else:
            mat = c.get("material") or ("white" if kind == "Rect" else None)
            out.append(DrawCmd("rect" if kind == "Rect" else "pic", float(c["x"]), float(c["y"]),
                               float(c.get("w", 0)), float(c.get("h", 0)), color=col, material=mat, seq=i))
    return out


class FakeBootReport(dict):
    pass


class FakeSession:
    fake = True
    MENU_HINTS = MENU_HINTS

    def __init__(self, path=None, game="bo2_119", config=None, capture=None):
        self.path = path
        self.game = game
        self.config = config
        self._capture_path = capture
        self.base = load_capture(capture)
        self.log, self.unhandled, self.hooks = [], [], []
        self.module = type("Module", (), {"name": "FakeGuga (capture replay)", "base": 0})()
        self.frame_index = 0
        self.time_ms = 0
        self._reset_state()

    def _reset_state(self):
        self.menu_open = True
        self.open_t = 99
        self.sel = 0
        self.prev = Button.NONE
        rows = [d for d in self.base if d.kind == "text" and abs(d.x - 439) < 3 and abs(d.scale_y - 0.68) < 0.01]
        self.rows = rows

    def boot(self, max_virtual_seconds=120):
        self.frame_index, self.time_ms = 0, 0
        self.hooks = [(0x76BD90, 0x1F000, "hk_76BD90_Render"), (0x8DDD84, 0x1F100, "hk_8DDD84_cellPadGetData")]
        self.log = ["[fake] module_start", "[fake] Kebab_Init: 33 detours installed (simulated)"]
        self.unhandled = [{"addr": 0x42FC8, "caller": 0x1A2B4, "count": 3, "name": None}]
        return FakeBootReport(module=self.module.name, path=self.path, hooks=self.hooks, imports=["cellPad", "sysPrxForUser"],
                              unhandled=self.unhandled, virtual_ms=40000, notes=["fake session - capture replay"])

    def reload(self):
        self.base = load_capture(self._capture_path)
        self._reset_state()
        return self.boot()

    def peek(self, addr, n):
        return bytes(n)

    def poke(self, addr, data):
        pass

    def frame(self, pad: PadState = None) -> Frame:
        t0 = time.perf_counter()
        pad = pad or PadState()
        b = pad.buttons
        pressed = b & ~self.prev
        self.prev = b
        if self.menu_open and pressed & Button.CIRCLE:
            self.menu_open = False
        elif not self.menu_open and (b & Button.L1) and (b & Button.R3) and (pressed & (Button.L1 | Button.R3)):
            self.menu_open, self.open_t = True, 0
        if self.menu_open and self.rows:
            if pressed & Button.DOWN:
                self.sel = (self.sel + 1) % len(self.rows)
            if pressed & Button.UP:
                self.sel = (self.sel - 1) % len(self.rows)
        self.open_t += 1
        fade = min(1.0, self.open_t / 8.0)

        draws = []
        menu_x0, menu_x1 = 425, 860
        for d in self.base:
            in_menu = menu_x0 - 5 <= d.x <= menu_x1 + 5 and 195 <= d.y <= 575
            if in_menu and not self.menu_open:
                continue
            c = DrawCmd(**{k: getattr(d, k) for k in d.__dataclass_fields__})
            if in_menu and fade < 1:
                c.color = c.color[:3] + (c.color[3] * fade,)
            if in_menu and self.rows and d is self.rows[self.sel]:
                draws.append(DrawCmd("rect", 432, d.y - 16, 420, 20, color=(0.27, 0.9, 0.52, 0.22 * fade), material="white"))
            draws.append(c)
        if self.menu_open:
            seg = 80
            pos = (self.frame_index * 6) % (menu_x1 - menu_x0 - seg)
            for i in range(8):
                hue = ((self.frame_index * 0.02) + i / 8) % 1.0
                r, g, bb = colorsys.hsv_to_rgb(hue, 0.8, 1.0)
                draws.append(DrawCmd("rect", menu_x0 + pos + i * seg / 8, 199, seg / 8, 2, color=(r, g, bb, fade),
                                     material="white"))
        else:
            draws.append(DrawCmd("text", 640, 700, color=(1, 1, 1, 0.8), text="^BPS3ButtonL1^ + ^BPS3ButtonR3^ open gugahacks",
                                 font="fonts/smallFont", font_px=24, scale_x=0.5, scale_y=0.5, align=2))
        for i, d in enumerate(draws):
            d.seq = i
            d.caller = 0x10000 + i * 4
        f = Frame(index=self.frame_index, time_ms=self.time_ms, draws=draws,
                  log=[f"[fake] frame {self.frame_index}"] if self.frame_index % 60 == 0 else [],
                  instructions=len(draws) * 900, wall_ms=(time.perf_counter() - t0) * 1000)
        self.frame_index += 1
        self.time_ms += 17
        return f
