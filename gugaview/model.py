"""Shared data model. The frontend (renderer, GUI, CLI, MCP) only consumes these types."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import IntFlag
from typing import Optional


class Button(IntFlag):
    """PS3 pad buttons, bit layout of CellPadData digital words (DIGITAL1 << 8 | DIGITAL2)."""
    NONE = 0
    # CELL_PAD_BTN_OFFSET_DIGITAL1 (high byte)
    SELECT = 1 << 8
    L3 = 1 << 9
    R3 = 1 << 10
    START = 1 << 11
    UP = 1 << 12
    RIGHT = 1 << 13
    DOWN = 1 << 14
    LEFT = 1 << 15
    # CELL_PAD_BTN_OFFSET_DIGITAL2 (low byte)
    L2 = 1 << 0
    R2 = 1 << 1
    L1 = 1 << 2
    R1 = 1 << 3
    TRIANGLE = 1 << 4
    CIRCLE = 1 << 5
    CROSS = 1 << 6
    SQUARE = 1 << 7

    @property
    def digital1(self) -> int:
        return (int(self) >> 8) & 0xFF

    @property
    def digital2(self) -> int:
        return int(self) & 0xFF


BUTTON_NAMES = {b.name.lower(): b for b in Button if b.name and b != Button.NONE}
# Xbox 360 names for the same pad positions (A = cross, B = circle, X = square, Y = triangle). The PS3 shorthand
# "x" stays cross; use "xb_x" or "square" for the Xbox X button.
XBOX_NAMES = {"a": Button.CROSS, "b": Button.CIRCLE, "xb_x": Button.SQUARE, "y": Button.TRIANGLE,
              "lb": Button.L1, "rb": Button.R1, "lt": Button.L2, "rt": Button.R2, "ls": Button.L3, "rs": Button.R3,
              "back": Button.SELECT, "view": Button.SELECT, "menu": Button.START}
BUTTON_NAMES.update(XBOX_NAMES)


@dataclass
class PadState:
    buttons: Button = Button.NONE
    lx: int = 0x80          # analog sticks 0..255, 0x80 = centre
    ly: int = 0x80
    rx: int = 0x80
    ry: int = 0x80

    @classmethod
    def parse(cls, spec: str) -> "PadState":
        """'up+cross' / 'l1,r3' -> PadState."""
        b = Button.NONE
        for tok in spec.replace(",", "+").split("+"):
            tok = tok.strip().lower()
            if tok:
                b |= BUTTON_NAMES[tok]
        return cls(b)


@dataclass
class DrawCmd:
    kind: str                       # "text" | "pic" | "pic_rot" | "quad" | "rect" (pic with the white material)
    x: float
    y: float
    w: float = 0.0
    h: float = 0.0
    color: tuple = (1.0, 1.0, 1.0, 1.0)   # RGBA floats 0..1 (as passed to the engine)
    text: Optional[str] = None      # text draws: raw string including ^1 colour codes and ^B...^ button glyphs
    font: Optional[str] = None      # font name, e.g. "fonts/smallFont"
    font_px: float = 0.0            # font pixel height at scale 1
    scale_x: float = 1.0
    scale_y: float = 1.0
    max_chars: int = 0x7FFFFFFF
    style: int = 0
    align: int = 0                  # 0 left, 1 right, 2 centre (when a menu passes it through; engine draws left)
    rot: float = 0.0
    material: Optional[str] = None  # material name for pics ("white", "circle", "gradient_fadein", ...)
    st: tuple = (0.0, 0.0, 1.0, 1.0)  # s0, t0, s1, t1 texture coords
    caller: int = 0                 # return address in the menu (PRX image address) - lets the inspector jump to code
    caller_sym: Optional[str] = None
    seq: int = 0                    # order within the frame
    verts: Optional[list] = None    # "quad" draws: [(x, y, (r, g, b, a)), ...] 4 per quad, corner order as given

    def to_json(self) -> dict:
        d = asdict(self)
        d["color"] = [round(c, 4) for c in self.color]
        return d


@dataclass
class Frame:
    index: int
    time_ms: int
    draws: list = field(default_factory=list)       # list[DrawCmd]
    log: list = field(default_factory=list)         # text lines printed by the menu (tty, printf) this frame
    warnings: list = field(default_factory=list)    # problems found while running (unhandled calls, faults)
    instructions: int = 0
    wall_ms: float = 0.0
    width: int = 1280
    height: int = 720
    error: Optional[str] = None                     # set when the frame aborted (CPU fault etc.)
    platform: str = "ps3"                           # "ps3" | "x360" (button glyph style)

    def to_json(self) -> dict:
        return {
            "index": self.index, "time_ms": self.time_ms, "width": self.width, "height": self.height,
            "instructions": self.instructions, "wall_ms": round(self.wall_ms, 2), "error": self.error,
            "warnings": self.warnings, "log": self.log, "draws": [d.to_json() for d in self.draws],
            "platform": self.platform,
        }

    def texts(self) -> list:
        return [d.text for d in self.draws if d.kind == "text"]
