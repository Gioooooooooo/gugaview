"""GugaView configuration: gugaview.json.

Search order: $GUGAVIEW_CONFIG, ./gugaview.json, <exe or package dir>/gugaview.json,
%APPDATA%/GugaView/gugaview.json (Windows) or ~/.config/gugaview/gugaview.json.
Environment overrides: GUGAVIEW_SCETOOL, GUGAVIEW_EBOOT_<GAME> (e.g. GUGAVIEW_EBOOT_BO2_119).
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, asdict

DEFAULT_KEYMAP = {
    "up": "up", "down": "down", "left": "left", "right": "right",
    "return": "cross", "space": "cross", "backspace": "circle", "escape": "circle",
    "x": "square", "v": "triangle", "q": "l1", "e": "r1", "1": "l2", "3": "r2",
    "z": "l3", "c": "r3", "tab": "select", "s": "start",
}


@dataclass
class Config:
    scetool_path: str = ""                       # external scetool used to decrypt .sprx (no keys are shipped)
    scetool_wsl: bool = False                    # informational: a non-.exe scetool runs through WSL automatically on Windows
    scetool_wsl_distro: str = "Arch"             # WSL distro that has the Linux scetool (wsl -l to list)
    eboot_paths: dict = field(default_factory=dict)   # game id -> decrypted EBOOT.elf
    eboot_path: str = ""                         # fallback EBOOT for any game (the session reads this one)
    xextool_path: str = ""                       # Xbox 360: external xextool that unpacks encrypted/LZX .xex (no keys ship)
    game_exe_paths: dict = field(default_factory=dict)   # Xbox 360: profile id -> decrypted default(_mp).xex
    x360_game: str = ""                          # Xbox 360: force a profile (e.g. "bo2_tu18"); empty = detect from the file
    player_name: str = ""                        # name the fake game reports to menus
    background: str = "dark"                     # dark | black | checker | path to an image
    keymap: dict = field(default_factory=lambda: dict(DEFAULT_KEYMAP))
    fps: int = 60
    tap_frames: int = 3                          # how long a scripted "press" is held
    supersample: int = 2
    extra: dict = field(default_factory=dict)
    path: str = ""                               # where it was loaded from

    def get(self, key, default=None):
        if hasattr(self, key):
            return getattr(self, key)
        return self.extra.get(key, default)

    def eboot_for(self, game: str):
        env = os.environ.get("GUGAVIEW_EBOOT_" + game.upper())
        return env or self.eboot_paths.get(game) or self.eboot_path or None

    def for_game(self, game: str) -> "Config":
        """Copy with eboot_path resolved for this game and scetool_path in the session's form ("wsl:..." for WSL)."""
        import copy
        c = copy.copy(self)
        c.eboot_path = self.eboot_for(game) or ""
        # The loader runs a non-.exe scetool through WSL by itself on Windows (Windows path, converted to /mnt/x/...).
        c.scetool_path = self.scetool_path[4:] if self.scetool_path.startswith("wsl:") else self.scetool_path
        return c

    def save(self, path=None):
        path = path or self.path or default_config_path()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        d = asdict(self)
        d.pop("path", None)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=2)
        self.path = path
        return path


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def default_config_path():
    if os.name == "nt" and os.environ.get("APPDATA"):
        return os.path.join(os.environ["APPDATA"], "GugaView", "gugaview.json")
    return os.path.join(os.path.expanduser("~"), ".config", "gugaview", "gugaview.json")


def candidate_paths():
    out = []
    if os.environ.get("GUGAVIEW_CONFIG"):
        out.append(os.environ["GUGAVIEW_CONFIG"])
    out += [os.path.join(os.getcwd(), "gugaview.json"), os.path.join(app_dir(), "gugaview.json"), default_config_path()]
    return out


def load_config(path=None) -> Config:
    cfg = Config()
    for p in ([path] if path else candidate_paths()):
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            known = {k: v for k, v in data.items() if k in Config.__dataclass_fields__ and k != "path"}
            extra = {k: v for k, v in data.items() if k not in Config.__dataclass_fields__}
            for k, v in known.items():
                setattr(cfg, k, v)
            if "keymap" in known:
                km = dict(DEFAULT_KEYMAP)
                km.update(known["keymap"])
                cfg.keymap = km
            cfg.extra.update(extra)
            cfg.path = p
            break
    if os.environ.get("GUGAVIEW_SCETOOL"):
        cfg.scetool_path = os.environ["GUGAVIEW_SCETOOL"]
    if os.environ.get("GUGAVIEW_XEXTOOL"):
        cfg.xextool_path = os.environ["GUGAVIEW_XEXTOOL"]
    return cfg
