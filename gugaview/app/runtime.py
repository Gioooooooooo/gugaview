"""Glue shared by CLI, GUI and MCP: open a session (real or fake), input scripts, a stateful controller."""
from __future__ import annotations

import dataclasses
import inspect
import re
import traceback

from ..model import Button, BUTTON_NAMES, Frame, PadState
from .config import Config, load_config


class SessionUnavailable(RuntimeError):
    pass


def real_session_class():
    try:
        from ..session import Session      # built by the runtime agent
        return Session
    except Exception as e:                  # ImportError or a half-written module
        raise SessionUnavailable(f"real emulator session not available: {e}") from e


def is_x360_file(path):
    if not path:
        return False
    if str(path).lower().endswith(".xex"):
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"XEX2"
    except OSError:
        return False


def x360_game_for(game):
    """PS3 profile names (the CLI default bo2_119) mean "detect" for an Xbox file."""
    from ..game.x360_games import profiles
    return game if game in profiles() else "auto"


def open_session(path, game="bo2_119", fake=False, config: Config = None):
    config = config or load_config()
    if not fake and is_x360_file(path):
        from ..session360 import Session360
        return Session360(path, game=x360_game_for(game), config=config)
    if fake:
        from .fake_session import FakeSession
        return FakeSession(path, game=game, config=config)
    Session = real_session_class()
    params = inspect.signature(Session).parameters
    kwargs = {}
    if "game" in params:
        kwargs["game"] = game
    if "config" in params:
        kwargs["config"] = config.for_game(game) if hasattr(config, "for_game") else config
    return Session(path, **kwargs)


def to_plain(obj, depth=0):
    """Best-effort conversion of a BootReport / module / anything into JSON-friendly data."""
    if depth > 4:
        return repr(obj)
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return obj.hex()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name), depth + 1) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k if not isinstance(k, int) else hex(k)): to_plain(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_plain(v, depth + 1) for v in list(obj)[:500]]
    if hasattr(obj, "to_json"):
        try:
            return obj.to_json()
        except Exception:
            pass
    if hasattr(obj, "__dict__"):
        return {k: to_plain(v, depth + 1) for k, v in vars(obj).items() if not k.startswith("_")}
    return repr(obj)


def menu_hints(session):
    prof = getattr(session, "profile", None)
    mh = getattr(prof, "menu_hints", None)
    mod = getattr(getattr(session, "module", None), "name", None)
    if isinstance(mh, dict) and mod in mh:
        h = mh[mod]
        if isinstance(h, dict):
            parts = [str(h.get("menu", "")), ("open: " + str(h["open"])) if h.get("open") else ""]
            return "  ".join(p for p in parts if p)
        return str(h)
    for holder in (session, getattr(session, "profile", None), getattr(session, "game_profile", None),
                   getattr(session, "game", None)):
        h = getattr(holder, "MENU_HINTS", None) if holder is not None and not isinstance(holder, str) else None
        if h:
            return h if isinstance(h, str) else "  ".join(map(str, h))
    return ""


# ---- input scripts ------------------------------------------------------------------------------------------
_EV = re.compile(r"^\s*([a-z0-9+ ]+?)\s*@\s*(\d+)(?:\s*-\s*(\d+))?\s*$", re.I)


def parse_buttons(spec: str) -> Button:
    b = Button.NONE
    for tok in re.split(r"[+ ]+", spec.strip().lower()):
        if not tok:
            continue
        alias = {"x": "cross", "o": "circle", "start": "start", "sel": "select", "tri": "triangle", "sq": "square"}
        tok = alias.get(tok, tok)
        if tok not in BUTTON_NAMES:
            raise ValueError(f"unknown button '{tok}' (known: {', '.join(sorted(BUTTON_NAMES))})")
        b |= BUTTON_NAMES[tok]
    return b


def parse_script(script: str, tap: int = 3, hold_until_next: bool = False):
    """'l1+r3@5,down@20-25,cross@30' -> list of (start, end_exclusive, Button)."""
    events = []
    if not script:
        return events
    for part in script.split(","):
        if not part.strip():
            continue
        m = _EV.match(part)
        if not m:
            raise ValueError(f"bad input event '{part}' (use buttons@frame or buttons@start-end)")
        b = parse_buttons(m.group(1))
        start = int(m.group(2))
        end = int(m.group(3)) + 1 if m.group(3) else start + tap
        events.append([start, end, b])
    events.sort(key=lambda e: e[0])
    if hold_until_next:
        for i, e in enumerate(events):
            if not e[1] > e[0] + tap:   # only stretch plain taps
                e[1] = events[i + 1][0] if i + 1 < len(events) else e[0] + 10 ** 9
    return [tuple(e) for e in events]


def pad_at(events, frame_no) -> PadState:
    b = Button.NONE
    for start, end, btn in events:
        if start <= frame_no < end:
            b |= btn
    return PadState(b)


def script_length(events, tail=30):
    return max((min(e[1], e[0] + 600) for e in events), default=0) + tail


class Controller:
    """Holds a session plus input state; used by the MCP server and the GUI worker."""

    def __init__(self, config: Config = None):
        self.config = config or load_config()
        self.session = None
        self.path = None
        self.game = "bo2_119"
        self.fake = False
        self.held = Button.NONE
        self.last_frame: Frame = None
        self.boot_report = None
        self.history = []          # buttons per frame since boot (for replay after reload)
        self.frames_tail = []      # last few frames (for flicker checks)
        self.error = None

    def load(self, path, game="bo2_119", fake=False):
        self.path, self.game, self.fake = path, game, fake
        self.session = open_session(path, game=game, fake=fake, config=self.config)
        self.history, self.frames_tail, self.held = [], [], Button.NONE
        self.boot()
        return self.boot_report

    def boot(self):
        self.error = None
        try:
            self.boot_report = self.session.boot()
        except Exception as e:
            self.error = f"boot failed: {e}"
            self.boot_report = {"error": self.error, "trace": traceback.format_exc(limit=8)}
        return self.boot_report

    def reload(self, replay=True):
        hist = list(self.history)
        try:
            self.boot_report = self.session.reload()
        except Exception as e:
            self.error = f"reload failed: {e}"
            self.boot_report = {"error": self.error, "trace": traceback.format_exc(limit=8)}
            return self.boot_report
        self.history, self.frames_tail = [], []
        if replay:
            for b in hist:
                self.step(1, Button(b), keep=False)
        return self.boot_report

    def step(self, n=1, buttons=None, keep=True):
        b = self.held if buttons is None else buttons
        f = None
        for _ in range(max(1, n)):
            try:
                f = self.session.frame(PadState(b))
            except Exception as e:
                f = Frame(index=len(self.history), time_ms=0, error=f"{type(e).__name__}: {e}")
            self.history.append(int(b))
            if keep:
                self.frames_tail.append(f)
                self.frames_tail = self.frames_tail[-8:]
        self.last_frame = f
        return f

    def press(self, spec, frames=None):
        frames = frames or self.config.tap_frames
        b = parse_buttons(spec) if isinstance(spec, str) else Button(spec)
        self.step(frames, b | self.held)
        return self.step(1, self.held)

    def hold(self, spec):
        self.held |= parse_buttons(spec)
        return self.held

    def release(self, spec=None):
        self.held = Button.NONE if not spec else self.held & ~parse_buttons(spec)
        return self.held
