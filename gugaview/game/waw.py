"""Call of Duty: World at War (Treyarch T4, PS3) engine boundary for GugaView.

Work in progress. Addresses recovered by reverse-engineering the decrypted WaW HEN EBOOT:
  TOC (r2)                 0x897620
  R_AddCmdDrawText         0x587588
  R_AddCmdDrawStretchPic   0x587A18

Remaining engine functions (fonts, materials, dvars, text metrics, the per-frame render entry) are
discovered empirically from the menu's unhandled calls and filled in below. T4 is PPC64 ELFv1 like T6,
so the parameter-slot mechanics (doubleword slots, floats in FPRs, slots 8+ in the caller save area)
match BO2; only the function signatures and addresses differ.
"""
import struct

from ..model import DrawCmd
from .base import FrameCall, GameProfile
from .bo2_119 import BO2Profile, FONTS

M32 = 0xFFFFFFFF

TOC = 0x897620
R_ADDCMD_DRAWTEXT = 0x587588
R_ADDCMD_DRAWSTRETCHPIC = 0x587A18


class WaWProfile(BO2Profile):
    """Reuses BO2Profile's generic helpers (slot reads, colour/font parsing, caches) but wires only the
    T4 engine addresses. Does NOT call BO2Profile.install (that maps BO2-specific addresses and BSS)."""

    def install(self, s):
        self.s = s
        self.font_cache = {}
        self.mat_cache = {}
        self.dvar_cache = {}
        self.sl = {}
        self.rand_state = 0x1234567
        self.va_bufs = [s.game_heap.alloc(0x400) for _ in range(8)]
        self.va_i = 0

        h = s.game_hle
        # known T4 draw functions (arg conventions verified during bring-up)
        h[R_ADDCMD_DRAWTEXT] = self.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = self.draw_pic

        # raw render-command machinery reused from BO2 (harmless if the menu never uses it)
        self.cmd_arena = s.game_heap.alloc(0x40000)
        self.cmd_off = 0
        self.pending = []
        s.frame_end_hooks.append(self.flush_commands)


PROFILE = WaWProfile(
    key="waw",
    title="Call of Duty: World at War (PS3)",
    title_id="WaW",
    toc=TOC,
    eboot_names=("EBOOT_waw.elf", "EBOOT.elf"),
    frame_calls=[],
    fonts=FONTS,
    native=[],
    menu_hints={},
)
