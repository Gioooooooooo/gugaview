"""Frame -> PIL image.

Approximates what BO2's renderer would put on screen for the draw calls a menu made:
- text is baseline-positioned (y = baseline), size = font pixel height * yScale, ^0-^9 colour codes,
  ^B<name>^ button glyphs drawn as small PS3-style icons;
- pics are filled rectangles / ellipses / gradients depending on the material name.
It uses a substitute font (DejaVu), so text widths are close to, not identical with, the console.
"""
from __future__ import annotations

import math
import os
import re
import sys
from functools import lru_cache
from typing import Iterable, Optional

from PIL import Image, ImageDraw, ImageFont

from ..model import DrawCmd, Frame


def _resource_dir() -> str:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "gugaview", "render", "fonts")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


FONT_DIR = _resource_dir()
FONT_FILES = {
    "regular": "DejaVuSans.ttf",
    "bold": "DejaVuSans-Bold.ttf",
    "condensed": "DejaVuSansCondensed.ttf",
    "condensed_bold": "DejaVuSansCondensed-Bold.ttf",
    "mono": "DejaVuSansMono.ttf",
}

# BO2 font name -> (pixel height at scale 1, substitute face). Used when DrawCmd.font_px is 0.
FONT_TABLE = {
    "smallfont": (24, "condensed"),
    "normalfont": (24, "condensed"),
    "italicfont": (24, "condensed"),
    "boldfont": (24, "condensed_bold"),
    "bigfont": (32, "condensed_bold"),
    "extrabigfont": (48, "condensed_bold"),
    "objectivefont": (24, "condensed"),
    "consolefont": (16, "mono"),
    "hudsmallfont": (24, "condensed"),
    "hudbigfont": (32, "condensed_bold"),
}
DEFAULT_FONT_PX = 24

# ^0..^9 (BO2 palette; ^8/^9 are team colours in game - shown as their usual defaults)
COLOR_CODES = {
    "0": (0.0, 0.0, 0.0), "1": (1.0, 0.36, 0.36), "2": (0.40, 1.0, 0.40), "3": (1.0, 0.92, 0.33),
    "4": (0.33, 0.55, 1.0), "5": (0.33, 1.0, 1.0), "6": (1.0, 0.36, 1.0), "7": (1.0, 1.0, 1.0),
    "8": (0.55, 0.75, 1.0), "9": (1.0, 0.55, 0.35),
}

BG_DARK = (16, 21, 28)
_TOKEN = re.compile(r"\^B([^\^]+)\^|\^([0-9])|\^.")


def font_spec(cmd: DrawCmd):
    name = (cmd.font or "").lower().replace("\\", "/").split("/")[-1]
    px, face = FONT_TABLE.get(name, (DEFAULT_FONT_PX, "condensed"))
    if cmd.font_px:
        px = cmd.font_px
    return px, face


@lru_cache(maxsize=512)
def get_font(face: str, size: int):
    size = max(1, int(size))
    try:
        return ImageFont.truetype(os.path.join(FONT_DIR, FONT_FILES.get(face, FONT_FILES["regular"])), size)
    except OSError:
        return ImageFont.load_default()


def glyph_kind(name: str) -> str:
    n = name.lower().replace("button", "").replace("ps3", "").replace("_", "")
    for key, kind in (("cross", "cross"), ("circle", "circle"), ("square", "square"), ("triangle", "triangle"),
                      ("dpadup", "up"), ("dpaddown", "down"), ("dpadleft", "left"), ("dpadright", "right"),
                      ("dpadu", "up"), ("dpadd", "down"), ("dpadl", "left"), ("dpadr", "right"),
                      ("dpad", "dpad"), ("up", "up"), ("down", "down"), ("left", "left"), ("right", "right"),
                      ("l1", "L1"), ("r1", "R1"), ("l2", "L2"), ("r2", "R2"), ("l3", "L3"), ("r3", "R3"),
                      ("lstick", "L3"), ("rstick", "R3"), ("start", "START"), ("select", "SELECT"),
                      ("back", "SELECT")):
        if key in n:
            return kind
    if n in ("x", "a"):
        return "cross"
    if n in ("b", "o"):
        return "circle"
    if n == "y":
        return "triangle"
    return "?"


def parse_text(text: str, base_rgb):
    """-> list of ('text', str, rgb) / ('glyph', kind, rgb)."""
    out, rgb, pos = [], base_rgb, 0
    for m in _TOKEN.finditer(text):
        if m.start() > pos:
            out.append(("text", text[pos:m.start()], rgb))
        if m.group(1) is not None:
            out.append(("glyph", glyph_kind(m.group(1)), rgb))
        elif m.group(2) is not None:
            rgb = COLOR_CODES[m.group(2)]
        pos = m.end()
    if pos < len(text):
        out.append(("text", text[pos:], rgb))
    return out


def strip_codes(text: str) -> str:
    return re.sub(r"\^B[^\^]+\^", "[]", re.sub(r"\^[0-9]", "", text or ""))


def text_metrics(cmd: DrawCmd, ss: float = 1.0):
    """(width, ascent, descent) in screen pixels * ss for a text draw."""
    px, face = font_spec(cmd)
    size = px * (cmd.scale_y or 1.0) * ss
    f = get_font(face, round(size))
    text = cmd.text or ""
    if cmd.max_chars and 0 < cmd.max_chars < len(text):
        text = text[:cmd.max_chars]
    width = 0.0
    for kind, val, _rgb in parse_text(text, (1, 1, 1)):
        width += f.getlength(val) if kind == "text" else size * 0.95
    sx = (cmd.scale_x or 1.0) / (cmd.scale_y or 1.0) if cmd.scale_y else 1.0
    asc, desc = f.getmetrics()
    return width * sx, asc, desc


def text_rect(cmd: DrawCmd):
    """Approximate screen rect (x, y, w, h) of a text draw (top-left, unscaled)."""
    w, asc, desc = text_metrics(cmd)
    x = cmd.x
    if cmd.align == 1:
        x -= w
    elif cmd.align == 2:
        x -= w / 2
    return x, cmd.y - asc, w, asc + desc


def cmd_rect(cmd: DrawCmd):
    if cmd.kind == "text":
        return text_rect(cmd)
    return cmd.x, cmd.y, cmd.w, cmd.h


def _rgba(color, alpha_mul=1.0):
    r, g, b, a = (list(color) + [1.0, 1.0, 1.0, 1.0])[:4]
    c = lambda v: max(0, min(255, round(v * 255))) if math.isfinite(v) else 0
    return c(r), c(g), c(b), c(a * alpha_mul)


def _finite(*vals):
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in vals)


class Renderer:
    def __init__(self, scale: float = 1.0, supersample: int = 2, background="dark", debug_materials=False,
                 width: int = 1280, height: int = 720):
        self.scale = scale
        self.ss = max(1, int(supersample))
        self.background = background
        self.debug_materials = debug_materials
        self.width, self.height = width, height
        self._bg_cache = {}

    # -- background ----------------------------------------------------------------------------------------
    def _background(self, w, h):
        key = (self.background, w, h)
        if key in self._bg_cache:
            return self._bg_cache[key].copy()
        bg = self.background or "dark"
        if bg == "dark":
            img = Image.new("RGBA", (w, h), BG_DARK + (255,))
        elif bg == "black":
            img = Image.new("RGBA", (w, h), (0, 0, 0, 255))
        elif bg == "checker":
            img = Image.new("RGBA", (w, h), (40, 40, 46, 255))
            d = ImageDraw.Draw(img)
            step = max(8, w // 80)
            for yy in range(0, h, step):
                for xx in range((yy // step) % 2 * step, w, step * 2):
                    d.rectangle((xx, yy, xx + step - 1, yy + step - 1), fill=(56, 56, 64, 255))
        elif os.path.isfile(str(bg)):
            img = Image.open(bg).convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
        else:
            img = Image.new("RGBA", (w, h), BG_DARK + (255,))
        self._bg_cache[key] = img
        return img.copy()

    # -- main ------------------------------------------------------------------------------------------------
    def render(self, frame: Frame, highlight: Optional[Iterable[int]] = None, overlay_text: Optional[str] = None):
        W = int(round((frame.width or self.width) * self.scale))
        H = int(round((frame.height or self.height) * self.scale))
        k = self.scale * self.ss
        GLYPH_STYLE[0] = getattr(frame, "platform", "ps3") or "ps3"
        canvas = self._background(W * self.ss, H * self.ss)
        for cmd in frame.draws:
            try:
                self._draw(canvas, cmd, k)
            except Exception:              # one bad draw must not kill the frame
                continue
        if highlight:
            hl = set(highlight)
            d = ImageDraw.Draw(canvas)
            for cmd in frame.draws:
                if cmd.seq in hl:
                    x, y, w, h = cmd_rect(cmd)
                    if _finite(x, y, w, h):
                        d.rectangle((x * k - 2, y * k - 2, (x + w) * k + 2, (y + h) * k + 2),
                                    outline=(255, 0, 255, 255), width=max(2, self.ss * 2))
        if frame.error:
            d = ImageDraw.Draw(canvas)
            f = get_font("bold", round(18 * k))
            d.rectangle((0, 0, W * self.ss, 30 * k), fill=(160, 20, 20, 230))
            d.text((10 * k, 22 * k), f"CPU fault: {frame.error}"[:160], font=f, fill=(255, 255, 255, 255), anchor="ls")
        if overlay_text:
            d = ImageDraw.Draw(canvas)
            f = get_font("regular", round(13 * k))
            d.text((8 * k, (H / self.scale - 8) * k), overlay_text, font=f, fill=(150, 160, 170, 255), anchor="ls")
        img = canvas.convert("RGB")
        if self.ss > 1:
            img = img.resize((W, H), Image.Resampling.LANCZOS)
        return img

    def _draw(self, canvas, cmd: DrawCmd, k):
        if cmd.kind == "text":
            return self._text(canvas, cmd, k)
        if getattr(cmd, "verts", None):
            return self._quads(canvas, cmd, k)
        if not _finite(cmd.x, cmd.y, cmd.w, cmd.h):
            return
        rgba = _rgba(cmd.color)
        w, h = cmd.w * k, cmd.h * k
        if rgba[3] == 0 or abs(w) < 0.5 or abs(h) < 0.5:
            return
        x0, y0 = cmd.x * k, cmd.y * k
        if w < 0:
            x0, w = x0 + w, -w
        if h < 0:
            y0, h = y0 + h, -h
        iw, ih = max(1, int(round(w))), max(1, int(round(h)))
        if iw > canvas.width * 4 or ih > canvas.height * 4:
            iw, ih = min(iw, canvas.width * 2), min(ih, canvas.height * 2)
        quarter = cmd.rot and cmd.kind in ("pic_rot", "pic", "rect") and abs(cmd.rot) % 90 < 1e-3
        if quarter:
            # Right-angle rotations keep the rect where the menu put it and turn the texture inside it: menus pass
            # already-upright borders (w=3, h=380) with +-90 to point a gradient along them (Genisys, Lunar).
            turns = int(round(cmd.rot / 90)) % 4
            tw, th = (ih, iw) if turns % 2 else (iw, ih)
            tile = self._material_tile(cmd, tw, th, rgba)
            if turns:
                tile = tile.transpose({1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180,
                                       3: Image.Transpose.ROTATE_90}[turns])
        else:
            tile = self._material_tile(cmd, iw, ih, rgba)
        if cmd.rot and not quarter and cmd.kind in ("pic_rot", "pic", "rect"):
            tile = tile.rotate(-cmd.rot, expand=True, resample=Image.Resampling.BICUBIC)
            cx, cy = x0 + w / 2, y0 + h / 2
            x0, y0 = cx - tile.width / 2, cy - tile.height / 2
        self._paste(canvas, tile, x0, y0)

    def _quads(self, canvas, cmd, k):
        """Raw quad lists (render command 0x1A): 4 vertices per quad, each with its own colour (gradients)."""
        v = cmd.verts
        for i in range(0, len(v) - 3, 4):
            q = v[i:i + 4]
            pts = [(float(x) * k, float(y) * k) for x, y, _c in q]
            if not all(math.isfinite(a) and math.isfinite(b) for a, b in pts):
                continue
            cols = [_rgba(c) for _x, _y, c in q]
            if all(c[3] == 0 for c in cols):
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            x0, y0 = math.floor(min(xs)), math.floor(min(ys))
            iw, ih = max(1, math.ceil(max(xs)) - x0), max(1, math.ceil(max(ys)) - y0)
            if iw > canvas.width * 2 or ih > canvas.height * 2:
                continue
            if len(set(cols)) == 1:
                tile = Image.new("RGBA", (iw, ih), cols[0][:3] + (0,))
                ImageDraw.Draw(tile).polygon([(a - x0, b - y0) for a, b in pts], fill=cols[0])
            else:
                # Bilinear colour across the bounding box: each vertex sets the nearest box corner.
                corners = {}
                for (a, b), c in zip(pts, cols):
                    corners[(a - x0 > iw / 2, b - y0 > ih / 2)] = c
                tl = corners.get((False, False), cols[0]); tr = corners.get((True, False), tl)
                bl = corners.get((False, True), tl); br = corners.get((True, True), tr)
                g = Image.new("RGBA", (2, 2))
                g.putdata([tl, tr, bl, br])
                tile = g.resize((iw, ih), Image.Resampling.BILINEAR) if iw > 1 and ih > 1 else g.resize((iw, ih))
                mask = Image.new("L", (iw, ih), 0)
                ImageDraw.Draw(mask).polygon([(a - x0, b - y0) for a, b in pts], fill=255)
                alpha = Image.composite(tile.getchannel("A"), Image.new("L", (iw, ih), 0), mask)
                tile.putalpha(alpha)
            self._paste(canvas, tile, x0, y0)

    def _material_tile(self, cmd, iw, ih, rgba):
        mat = (cmd.material or "white").lower()
        s0, t0, s1, t1 = (list(cmd.st) + [0, 0, 1, 1])[:4]
        if "circle" in mat or "dot" == mat:
            tile = Image.new("RGBA", (iw, ih), rgba[:3] + (0,))
            ImageDraw.Draw(tile).ellipse((0, 0, iw - 1, ih - 1), fill=rgba)
            return tile
        if "gradient" in mat or "fade" in mat:
            horizontal = any(t in mat for t in ("fadein", "_left", "_right", "horiz"))
            ramp = Image.linear_gradient("L")            # 256x256, black top -> white bottom
            if horizontal:
                ramp = ramp.rotate(90, expand=True).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            if "top" in mat or "_right" in mat or "fadeout" in mat:
                ramp = ramp.transpose(Image.Transpose.FLIP_TOP_BOTTOM if not horizontal else Image.Transpose.FLIP_LEFT_RIGHT)
            if (s0 > s1 and horizontal) or (t0 > t1 and not horizontal):
                ramp = ramp.transpose(Image.Transpose.FLIP_LEFT_RIGHT if horizontal else Image.Transpose.FLIP_TOP_BOTTOM)
            alpha = ramp.resize((iw, ih)).point(lambda v: v * rgba[3] // 255)
            tile = Image.new("RGBA", (iw, ih), rgba[:3] + (255,))
            tile.putalpha(alpha)
            return tile
        tile = Image.new("RGBA", (iw, ih), rgba)
        known = mat in ("white", "black", "", "none", "line", "menu_white_line", "white_line", "$white", "hud_white")
        if self.debug_materials and not known:
            ImageDraw.Draw(tile).rectangle((0, 0, iw - 1, ih - 1), outline=(255, 0, 255, 255), width=max(1, self.ss))
        return tile

    @staticmethod
    def _paste(canvas, tile, x0, y0):
        x, y = int(round(x0)), int(round(y0))
        if x >= canvas.width or y >= canvas.height or x + tile.width <= 0 or y + tile.height <= 0:
            return
        cx0, cy0 = max(0, -x), max(0, -y)
        cx1, cy1 = min(tile.width, canvas.width - x), min(tile.height, canvas.height - y)
        if cx0 or cy0 or cx1 < tile.width or cy1 < tile.height:
            tile = tile.crop((cx0, cy0, cx1, cy1))
        canvas.alpha_composite(tile, dest=(x + cx0, y + cy0))

    def _text(self, canvas, cmd: DrawCmd, k):
        if not cmd.text or not _finite(cmd.x, cmd.y, cmd.scale_y or 1.0):
            return
        rgba = _rgba(cmd.color)
        if rgba[3] == 0:
            return
        px, face = font_spec(cmd)
        size = px * (cmd.scale_y or 1.0) * k
        if size < 1:
            return
        f = get_font(face, round(size))
        text = cmd.text
        if cmd.max_chars and 0 < cmd.max_chars < len(text):
            text = text[:cmd.max_chars]
        base = tuple(c / 255 for c in rgba[:3])
        parts = parse_text(text, base)
        widths = [f.getlength(v) if kind == "text" else size * 0.95 for kind, v, _ in parts]
        total = sum(widths)
        asc, desc = f.getmetrics()
        pad = int(size * 0.3) + 2
        tw, th = int(math.ceil(total)) + pad * 2, asc + desc + pad * 2
        if tw <= 0 or th <= 0 or tw > 20000:
            return
        tile = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        d = ImageDraw.Draw(tile)
        pen, baseline = float(pad), pad + asc
        for (kind, val, rgb), w in zip(parts, widths):
            col = tuple(round(c * 255) for c in rgb) + (rgba[3],)
            if kind == "text":
                if cmd.style in (3, 6):    # shadowed styles: 1px dark shadow
                    d.text((pen + max(1, size / 24), baseline + max(1, size / 24)), val, font=f,
                           fill=(0, 0, 0, rgba[3] // 2), anchor="ls")
                d.text((pen, baseline), val, font=f, fill=col, anchor="ls")
            else:
                draw_glyph(d, val, pen, baseline - size * 0.78, size * 0.86, rgba[3])
            pen += w
        sx = (cmd.scale_x / cmd.scale_y) if cmd.scale_y and cmd.scale_x else 1.0
        if abs(sx - 1.0) > 0.02:
            tile = tile.resize((max(1, int(tw * sx)), th), Image.Resampling.LANCZOS)
            total *= sx
            pad = int(pad * sx)
        x = cmd.x * k
        if cmd.align == 1:
            x -= total
        elif cmd.align == 2:
            x -= total / 2
        if cmd.rot:
            tile = tile.rotate(-cmd.rot, expand=True, resample=Image.Resampling.BICUBIC)
        self._paste(canvas, tile, x - pad, cmd.y * k - baseline)


GLYPH_COLORS = {"cross": (120, 160, 255), "circle": (255, 90, 90), "square": (240, 120, 220),
                "triangle": (80, 220, 160)}
GLYPH_STYLE = ["ps3"]          # set per frame by Renderer.render (Frame.platform)
XBOX_GLYPHS = {"cross": ("A", (90, 200, 70)), "circle": ("B", (230, 60, 50)), "square": ("X", (60, 120, 235)),
               "triangle": ("Y", (240, 200, 40)), "L1": ("LB", None), "R1": ("RB", None), "L2": ("LT", None),
               "R2": ("RT", None), "L3": ("LS", None), "R3": ("RS", None), "SELECT": ("BACK", None),
               "START": ("START", None)}


def draw_glyph(d: ImageDraw.ImageDraw, kind: str, x: float, y: float, s: float, alpha: int = 255):
    """PS3-style (or Xbox-style, GLYPH_STYLE) button icon in a box of size s at top-left (x, y)."""
    a = alpha
    if GLYPH_STYLE[0] == "x360" and kind in XBOX_GLYPHS:
        label, col = XBOX_GLYPHS[kind]
        fill = (col or (60, 60, 66)) + (a,)
        d.ellipse((x, y, x + s, y + s), fill=fill, outline=(235, 235, 235, a), width=max(1, int(s / 16)))
        f = get_font("condensed_bold", max(1, round(s * (0.62 if len(label) == 1 else 0.36))))
        d.text((x + s / 2, y + s / 2), label, font=f, fill=(255, 255, 255, a), anchor="mm")
        return
    d.ellipse((x, y, x + s, y + s), fill=(30, 30, 34, a), outline=(200, 200, 205, a), width=max(1, int(s / 14)))
    c = GLYPH_COLORS.get(kind, (235, 235, 235)) + (a,)
    m, lw = s * 0.28, max(1, int(s / 9))
    x0, y0, x1, y1 = x + m, y + m, x + s - m, y + s - m
    if kind == "cross":
        d.line((x0, y0, x1, y1), fill=c, width=lw)
        d.line((x0, y1, x1, y0), fill=c, width=lw)
    elif kind == "circle":
        d.ellipse((x0, y0, x1, y1), outline=c, width=lw)
    elif kind == "square":
        d.rectangle((x0, y0, x1, y1), outline=c, width=lw)
    elif kind == "triangle":
        d.polygon([(x + s / 2, y0), (x1, y1), (x0, y1)], outline=c, width=lw)
    elif kind in ("up", "down", "left", "right", "dpad"):
        cx, cy, r = x + s / 2, y + s / 2, s * 0.26
        pts = {"up": [(cx, cy - r), (cx + r, cy + r * 0.6), (cx - r, cy + r * 0.6)],
               "down": [(cx, cy + r), (cx + r, cy - r * 0.6), (cx - r, cy - r * 0.6)],
               "left": [(cx - r, cy), (cx + r * 0.6, cy - r), (cx + r * 0.6, cy + r)],
               "right": [(cx + r, cy), (cx - r * 0.6, cy - r), (cx - r * 0.6, cy + r)]}
        if kind == "dpad":
            d.rectangle((cx - r / 3, cy - r, cx + r / 3, cy + r), fill=c)
            d.rectangle((cx - r, cy - r / 3, cx + r, cy + r / 3), fill=c)
        else:
            d.polygon(pts[kind], fill=c)
    else:
        label = kind if kind != "?" else "?"
        f = get_font("condensed_bold", max(1, round(s * (0.5 if len(label) <= 2 else 0.3))))
        d.text((x + s / 2, y + s / 2), label, font=f, fill=c, anchor="mm")


def render_frame(frame: Frame, path: Optional[str] = None, scale: float = 1.0, background="dark",
                 supersample: int = 2, debug_materials=False, highlight=None, caption=None):
    img = Renderer(scale=scale, supersample=supersample, background=background,
                   debug_materials=debug_materials).render(frame, highlight=highlight, overlay_text=caption)
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        img.save(path)
    return img
