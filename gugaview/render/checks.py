"""Lint frames and sessions: things that look wrong on screen or went wrong while running the menu."""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Optional

from ..model import Frame
from .raster import cmd_rect, strip_codes

SEVERITY_ORDER = {"info": 0, "warn": 1, "error": 2}


@dataclass
class Finding:
    severity: str                 # info | warn | error
    code: str
    message: str
    seq: Optional[int] = None     # draw index in the frame
    rect: Optional[tuple] = None  # x, y, w, h
    frame: Optional[int] = None

    def to_json(self):
        d = asdict(self)
        if self.rect:
            d["rect"] = [round(v, 1) for v in self.rect]
        return d

    def __str__(self):
        where = f" [draw {self.seq}]" if self.seq is not None else ""
        fr = f" (frame {self.frame})" if self.frame is not None else ""
        return f"{self.severity.upper():5} {self.code}{where}{fr}: {self.message}"


def _finite(*v):
    return all(isinstance(x, (int, float)) and math.isfinite(x) for x in v)


def _label(cmd):
    if cmd.kind == "text":
        return repr(strip_codes(cmd.text)[:40])
    return f"{cmd.kind} {cmd.material or 'white'} {cmd.w:.0f}x{cmd.h:.0f}"


def _inter(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    w = min(ax + aw, bx + bw) - max(ax, bx)
    h = min(ay + ah, by + bh) - max(ay, by)
    return w * h if w > 0 and h > 0 else 0.0


def check_frame(frame: Frame, max_draws: int = 1500) -> list:
    out = []
    W, H = frame.width or 1280, frame.height or 720
    F = lambda sev, code, msg, cmd=None, rect=None: out.append(
        Finding(sev, code, msg, cmd.seq if cmd is not None else None, rect, frame.index))
    if frame.error:
        F("error", "cpu-fault", frame.error)
    if len(frame.draws) > max_draws:
        F("warn", "draw-count", f"{len(frame.draws)} draw calls in one frame (> {max_draws}); BO2's command buffer may overflow")
    texts = []
    for cmd in frame.draws:
        nums = (cmd.x, cmd.y, cmd.w, cmd.h) if cmd.kind != "text" else (cmd.x, cmd.y, cmd.scale_x, cmd.scale_y)
        if not _finite(*nums) or not _finite(*cmd.color):
            F("error", "nan", f"non-finite coordinates/colour in {_label(cmd)}", cmd)
            continue
        if any(c < -0.001 or c > 1.001 for c in cmd.color):
            F("info", "color-range", f"colour {tuple(round(c, 2) for c in cmd.color)} outside 0..1 in {_label(cmd)}", cmd)
        if cmd.color[3] <= 0.001:
            F("info", "invisible", f"alpha 0 draw {_label(cmd)}", cmd)
            continue
        if cmd.kind == "text":
            if not cmd.text:
                F("info", "empty-text", "empty text draw", cmd)
                continue
            if cmd.scale_y <= 0 or cmd.scale_x <= 0:
                F("warn", "zero-size", f"text scale {cmd.scale_x:.2f}x{cmd.scale_y:.2f} {_label(cmd)}", cmd)
                continue
        elif cmd.w == 0 or cmd.h == 0:
            F("info", "zero-size", f"zero-size {_label(cmd)}", cmd)
            continue
        elif cmd.w < 0 or cmd.h < 0:
            F("warn", "negative-size", f"negative size {_label(cmd)}", cmd)
        rect = cmd_rect(cmd)
        x, y, w, h = rect
        if not _finite(x, y, w, h):
            continue
        if x >= W or y >= H or x + w <= 0 or y + h <= 0:
            F("warn", "offscreen", f"{_label(cmd)} is completely off-screen at ({x:.0f},{y:.0f})", cmd, rect)
        elif (x < -0.5 or y < -0.5 or x + w > W + 0.5 or y + h > H + 0.5) and not (w >= W - 1 and h >= H - 1):
            F("info", "clipped", f"{_label(cmd)} runs off the screen edge", cmd, rect)
        if cmd.kind == "text":
            texts.append((cmd, rect))
    # text over text (ignoring identical shadow copies drawn at the same spot)
    for i in range(len(texts)):
        a, ra = texts[i]
        for j in range(i + 1, len(texts)):
            b, rb = texts[j]
            if a.text == b.text and abs(a.x - b.x) < 3 and abs(a.y - b.y) < 3:
                continue
            area = _inter(ra, rb)
            small = min(ra[2] * ra[3], rb[2] * rb[3]) or 1
            if area / small > 0.35:
                F("warn", "text-overlap", f"{_label(a)} overlaps {_label(b)} ({area / small:.0%})", b, rb)
    return out


def _r(v):
    """round() that tolerates NaN/inf (those draws are reported by the bad-number check)."""
    return round(v) if math.isfinite(v) else -999999


def _key(cmd):
    if cmd.kind == "text":
        return ("t", strip_codes(cmd.text), _r(cmd.x), _r(cmd.y))
    return (cmd.kind, cmd.material, _r(cmd.x), _r(cmd.y), _r(cmd.w), _r(cmd.h))


def _moved(k, others, radius=40):
    """True when a same-looking element sits nearby in the other frame (animation, not flicker)."""
    for o in others:
        if o[0] != k[0] or o[1] != k[1]:
            continue
        if k[0] != "t" and (o[4], o[5]) != (k[4], k[5]):
            continue
        ix, iy = (2, 3)
        if abs(o[ix] - k[ix]) <= radius and abs(o[iy] - k[iy]) <= radius:
            return True
    return False


def check_sequence(frames: list, pads: Optional[list] = None, settle: int = 20) -> list:
    """Flicker: an element appears and disappears again within 3 frames while the input stays the same."""
    out = []
    if len(frames) < 3:
        return out
    keys = [set(_key(d) for d in f.draws if d.color[3] > 0.02) for f in frames]
    for i in range(1, len(frames) - 1):
        if i < settle:
            continue
        if pads and not (pads[i - 1] == pads[i] == pads[i + 1]):
            continue
        blink = (keys[i] - keys[i - 1]) - keys[i + 1]
        vanish = (keys[i - 1] - keys[i]) & keys[i + 1]
        blink = [k for k in blink if not (_moved(k, keys[i - 1]) or _moved(k, keys[i + 1]))]
        vanish = [k for k in vanish if not _moved(k, keys[i])]
        for k in list(blink)[:5] + list(vanish)[:5]:
            out.append(Finding("warn", "flicker", f"{k[1] if k[0] == 't' else k[0]} at ({k[2]},{k[3]}) blinks for one frame",
                               frame=frames[i].index))
    seen, dedup = set(), []
    for f in out:
        if f.message not in seen:
            seen.add(f.message)
            dedup.append(f)
    return dedup[:40]


def check_session(session) -> list:
    out = []
    for u in list(getattr(session, "unhandled", []) or [])[:200]:
        if isinstance(u, dict):
            addr, caller, cnt, name = u.get("addr"), u.get("caller"), u.get("count", 1), u.get("name")
        else:
            addr, caller, cnt, name = (getattr(u, "addr", u), getattr(u, "caller", None),
                                       getattr(u, "count", 1), getattr(u, "name", None))
        msg = f"menu called game function {hex(addr) if isinstance(addr, int) else addr}"
        if name:
            msg += f" ({name})"
        msg += " which has no HLE; it returned 0"
        if caller is not None:
            msg += f" (caller {hex(caller) if isinstance(caller, int) else caller}, {cnt}x)"
        out.append(Finding("info", "unhandled-call", msg))
    for fault in list(getattr(session, "faults", []) or [])[:50]:
        out.append(Finding("error", "cpu-fault", str(fault)))
    for g in list(getattr(session, "guard_writes", []) or [])[:50]:
        out.append(Finding("warn", "guard-write", str(g)))
    return out


def worst(findings) -> str:
    return max((f.severity for f in findings), key=lambda s: SEVERITY_ORDER[s], default="info")
