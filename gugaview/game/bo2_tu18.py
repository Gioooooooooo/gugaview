"""Call of Duty: Black Ops II, Xbox 360 multiplayer (default_mp.xex), title update 18. Title id 415608C3.

The engine addresses below were identified from what the Zhiva BO2 menu (BO2.xex) calls and patches (it keeps a
table of TU18 game addresses: see ZHIVA in MENU_HINTS) and agree with the public TU18 offset lists:

  R_AddCmdDrawText          0x828B8BA0  (text, maxChars, font, x, y, xScale, yScale, rot, color@slot8, style@slot9)
  R_AddCmdDrawStretchPic    0x828B86C0  (x, y, w, h, s0, t0, s1, t1, color@slot8, material@slot9)
  R_TextWidth               0x828B6FD8  (localClientNum, text, maxChars, font)
  DB_FindXAssetHeader       0x822CAE50  (type, name, allowCreateDefault): type 6 = material, 0x15 = font
  Dvar_FindVar              0x82496430  (name) -> dvar_t* (current value at +0x18)
  va                        0x8249E440
  Cbuf_AddText              0x824015E0  (localClientNum, text)
  SL_GetString              0x82533528  (str, user) -> scr_string_t
  CG_DrawRotatedPicPhysical 0x821C7F58  (scrPlace 0x82CBC168, x, y, w, h, angle, color r9, material r10): check marks
  CG_GameMessage            0x821E6518  (localClientNum, text): "No Flinch [^2ON^7]" feed messages
  CL_AllLocalClientsDisconnected 0x827504D0 () -> 0 in a match (the menu's in-game test, with dvar cl_ingame)
  game XInputGetState       0x8293D884  (statically linked XInput; the menu detours it to hide its buttons)
  render hook               0x828B9F58  (detoured by the menu; it draws the menu from there every frame)
Game data the menu dereferences (pointer variables in the TU18 image; the stand-in points them at zeroed blocks):
  0x82BBAE68 cg_t*   0x82BBAE44 cgs_t*   0x82BBC554 centity_t* (0x374 each)   0x82C70F4C clientActive_t*
  0x83BA29F0 vidConfig (0x2C bytes: displayWidth +0x1C, displayHeight +0x20, aspect +0x28)

Only TU18 code matches these addresses. A disc / other-TU default_mp.xex in game_exe_paths is detected
(X360Profile.exe_mismatch) and ignored with a warning: the stand-in engine (HLE at the TU18 addresses) is used.
"""
import struct

from .bo2_119 import FONTS
from .x360_base import Engine360, FrameCall360, X360Profile

TITLE_ID = 0x415608C3

R_ADDCMD_DRAWTEXT = 0x828B8BA0
R_ADDCMD_DRAWSTRETCHPIC = 0x828B86C0
R_TEXTWIDTH = 0x828B6FD8
DB_FINDXASSETHEADER = 0x822CAE50
DVAR_FINDVAR = 0x82496430
VA = 0x8249E440
CBUF_ADDTEXT = 0x824015E0
SL_GETSTRING = 0x82533528
CG_DRAWROTATEDPICPHYSICAL = 0x821C7F58
CG_GAMEMESSAGE = 0x821E6518
CL_ALLLOCALCLIENTSDISCONNECTED = 0x827504D0
XINPUTGETSTATE = 0x8293D884
RENDER_HOOK = 0x828B9F58

CG_PTR = 0x82BBAE68
CGS_PTR = 0x82BBAE44
CENTITY_PTR = 0x82BBC554
CLIENTACTIVE_PTR = 0x82C70F4C
VIDCONFIG = 0x83BA29F0

STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000      # stand-in cg / cgs / centities / clientActive
SCREEN = (1280, 720)

DVARS = {
    "cl_ingame": True, "cg_fov": 65.0, "cg_fovscale": 1.0, "cg_thirdperson": False, "r_fullbright": False,
    "ui_mapname": "mp_nuketown_2020", "ui_gametype": "tdm", "sv_hostname": "GugaView", "party_host": True,
    "name": "GugaView", "com_maxfps": 60,
}


class BO2Engine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, cgs, centities, clientActive)", "rw")
        blocks = {CG_PTR: STATE_BASE, CGS_PTR: STATE_BASE + 0x200000, CENTITY_PTR: STATE_BASE + 0x300000,
                  CLIENTACTIVE_PTR: STATE_BASE + 0x400000}
        for ptr, block in blocks.items():
            if not m.is_mapped(ptr, 4) or m.u32(ptr) == 0:
                self.poke(ptr, struct.pack(">I", block))
        w, h = s.profile.screen
        vid = bytearray(0x2C)
        struct.pack_into(">IIII", vid, 0, w, h, w, h)
        struct.pack_into(">II", vid, 0x1C, w, h)
        struct.pack_into(">f", vid, 0x28, w / h)
        self.poke(VIDCONFIG, bytes(vid))

    def text_width4(self, s, cpu):
        self.text_width(s, cpu, text_reg=4, max_reg=5, font_reg=6)


class BO2TU18(X360Profile):
    def install(self, s):
        e = self.eng = BO2Engine(self)
        e.setup(s)
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_TEXTWIDTH] = e.text_width4
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[DVAR_FINDVAR] = e.dvar_find_var
        h[VA] = e.va
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[SL_GETSTRING] = e.sl_get_string
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[CG_GAMEMESSAGE] = e.game_message
        h[CL_ALLLOCALCLIENTSDISCONNECTED] = e.ret0          # 0 = in a match


ZHIVA = {"menu": "Zhiva BO2 (Xbox 360, TU18)", "open": "left", "hold": 3, "close": "left",
         "nav": "up/down scroll, A select, B back", "render_hook": RENDER_HOOK, "boot_virtual_s": 20,
         "notes": "opens with D-pad Left while LT is released; the boot waits on XamGetCurrentTitleId == "
                  "415608C3, checks the game module name default_mp.xex, the retail flag at 0x8E038610 and "
                  "kernel 2.0.17559"}

PROFILE = BO2TU18(
    key="bo2_tu18",
    title="Call of Duty: Black Ops II (Xbox 360, MP TU18)",
    title_id="415608C3",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x02A00000,
    text_range=(0x82000000, 0x82A00000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
        FrameCall360("render hook 0x828B9F58", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={"bo2.exe": ZHIVA, "bo2.xex": ZHIVA},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC,
            "R_TextWidth": R_TEXTWIDTH, "DB_FindXAssetHeader": DB_FINDXASSETHEADER, "Dvar_FindVar": DVAR_FINDVAR,
            "va": VA, "Cbuf_AddText": CBUF_ADDTEXT, "SL_GetString": SL_GETSTRING,
            "CG_DrawRotatedPicPhysical": CG_DRAWROTATEDPICPHYSICAL, "CG_GameMessage": CG_GAMEMESSAGE,
            "CL_AllLocalClientsDisconnected": CL_ALLLOCALCLIENTSDISCONNECTED},
    dvars=DVARS,
    xasset_material=(6,),
    xasset_font=(0x15,),
    update_name="TU18",
    pokes={
        0x82015E04: b"nonce\0",          # TU18 fingerprint string (plugins strcmp it before they patch)
    },
)
