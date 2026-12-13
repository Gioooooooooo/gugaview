"""Game profile interface: describes the game boundary a menu talks to."""
import os
from dataclasses import dataclass, field


@dataclass
class FrameCall:
    name: str
    entry: int                 # code address in the EBOOT (called with the game TOC)
    args: tuple = ()           # integer args; "PAD" is replaced by the CellPadData buffer address
    when: str = "hooked"       # "hooked": only if a menu patched this function; "always": every frame
    kind: str = "render"       # "pad" | "render" | "update"


@dataclass
class GameProfile:
    key: str
    title: str
    title_id: str
    toc: int
    eboot_names: tuple = ("EBOOT.elf",)
    screen: tuple = (1280, 720)
    frame_calls: list = field(default_factory=list)
    fonts: dict = field(default_factory=dict)          # lowercase short name -> pixel height
    menu_hints: dict = field(default_factory=dict)     # PRX module name -> hint dict
    native: list = field(default_factory=list)         # (start, end) EBOOT ranges executed as real code

    def find_eboot(self, config):
        cands = []
        if getattr(config, "eboot_path", None):
            cands.append(config.eboot_path)
        env = os.environ.get("GUGAVIEW_EBOOT_" + self.key.upper()) or os.environ.get("GUGAVIEW_EBOOT")
        if env:
            cands.append(env)
        here = os.path.dirname(os.path.abspath(__file__))
        for root in (os.getcwd(), os.path.join(here, "..", ".."), os.path.join(here, "..", "..", "testdata"),
                     os.path.join(here, "..", "data", self.key)):
            for n in self.eboot_names:
                cands.append(os.path.join(root, n))
        for c in cands:
            if c and os.path.isfile(c):
                return os.path.abspath(c)
        return None

    # hooks the profile installs (engine HLE); implemented by subclasses
    def install(self, session):
        raise NotImplementedError

    def on_boot_done(self, session):
        pass
