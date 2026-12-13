"""Call of Duty 4: Modern Warfare, Xbox 360 multiplayer (default_mp.xex), title update 4. Title id 415607E6.

No game executable is used: everything below is the stand-in engine. The addresses come from the Zhiva COD4 menu
(COD4.xex), which builds a table of TU4 game addresses at boot (a heap block the pointer at menu 0x90059AE4 points
to) and copies the function entries it calls into a call table at menu 0x90050360..0x900503D4. What each one is was
read from its argument patterns at the call sites:

  R_AddCmdDrawText          0x8216C0B8  (text, maxChars, font, x, y, xScale, yScale, rot, color@slot8, style@slot9)
  R_AddCmdDrawStretchPic    0x8216BAE8  (x, y, w, h, s0, t0, s1, t1, color@slot8, material@slot9)
  R_TextWidth               0x8216EB00  (text, maxChars, font)
  DB_FindXAssetHeader       0x822A0298  (type, name): 4 = material ("white"), 0x14 = font ("fonts/normalFont")
  Dvar_GetBool              0x821D15D8  (name)         "cl_ingame"
  Dvar_GetInt               0x821D1570  (name)         "sv_serverId"
  Dvar_GetString            0x821D1478  (name)         "g_gametype", "ui_mapname"
  Dvar_SetFromStringByName  0x821D4718  (name, value)  "loc_warnings"
  va                        0x821CD858
  Cbuf_AddText              0x82239FD0  (localClientNum, text)
  SL_GetStringOfSize        0x8221F268  (str, user, len, type): bone tags "j_head" ...
  CG_DrawRotatedPicPhysical 0x82318A88  (scrPlace 0x8246F420, x, y, w, h, angle, color r9, material r10): check marks
  CG_GameMessage            0x8230AAF0  (localClientNum, text): "No Flinch [^2ON^7]", "^1You're not Host!"
  SV_GameSendServerCommand  0x82204BB8  (clientNum, type, text); 0x821FFE30 is its (0, 1, text) sibling
  render hook               0x8216CAA0  (detoured by the menu: it reads the pad and draws the menu, then calls it)
The menu also detours R_AddCmdDrawText / R_AddCmdDrawStretchPic (it renames "PARTY"/"LOBBY" and reskins the
front-end backgrounds); the HLE at those addresses takes precedence, so its own draws go straight to the previewer.
Other menu-called game functions (world-to-screen 0x822E9758, tag positions 0x822EC4D0 / 0x8232C478, gametype /
map display names 0x821EAA08 / 0x821ECA78 / 0x821ED5A8, stat set 0x821A2430, 0x82346880) stay unknown game calls
(return 0): with no players in the stand-in they are not needed for the menu.

Game data the menu reads every frame (pointer variables get zeroed blocks; memcpy sources are zero pages on demand,
since image_size covers 0x82000000-0x85000000):
  0x823F28A0 cg_t*    0x823F2890 (cgs?)*    0x823F5054 centity_t* (0x1D0 each)    0x82435AB8 / 0x824302E0 pointers
  0x849F2DF0 UiContext (copied 0x878 bytes; screenWidth +0x1C, screenHeight +0x20, aspect +0x24)
  0x84F8C730 (0xAC), 0x824386A0 / 0x8243C2A8 (0x2590 each), 0x824303A0 (0x144), 0x84C5E23C (0x421C): copied raw
"""
import struct

from .bo2_119 import FONTS
from .x360_base import Engine360, FrameCall360, X360Profile

TITLE_ID = 0x415607E6

R_ADDCMD_DRAWTEXT = 0x8216C0B8
R_ADDCMD_DRAWSTRETCHPIC = 0x8216BAE8
R_TEXTWIDTH = 0x8216EB00
DB_FINDXASSETHEADER = 0x822A0298
DVAR_GETBOOL = 0x821D15D8
DVAR_GETINT = 0x821D1570
DVAR_GETSTRING = 0x821D1478
DVAR_SETFROMSTRINGBYNAME = 0x821D4718
VA = 0x821CD858
CBUF_ADDTEXT = 0x82239FD0
SL_GETSTRINGOFSIZE = 0x8221F268
CG_DRAWROTATEDPICPHYSICAL = 0x82318A88
CG_GAMEMESSAGE = 0x8230AAF0
SV_GAMESENDSERVERCOMMAND = 0x82204BB8
SV_SENDSERVERCOMMAND_0 = 0x821FFE30
RENDER_HOOK = 0x8216CAA0

CG_PTR = 0x823F28A0
CGS_PTR = 0x823F2890
CENTITY_PTR = 0x823F5054
PTR_435AB8 = 0x82435AB8
PTR_4302E0 = 0x824302E0
UI_DC = 0x849F2DF0

STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000      # stand-in cg / cgs / centities / ...
SCREEN = (1280, 720)

DVARS = {
    "cl_ingame": True, "cg_fov": 65.0, "ui_mapname": "mp_crash", "g_gametype": "war", "sv_hostname": "GugaView",
    "sv_serverid": 1, "party_maxplayers": 18, "name": "GugaView", "ui_host": True,
}


class COD4Engine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, cgs, centities ...)", "rw")
        blocks = {CG_PTR: STATE_BASE, CGS_PTR: STATE_BASE + 0x100000, CENTITY_PTR: STATE_BASE + 0x200000,
                  PTR_435AB8: STATE_BASE + 0x300000, PTR_4302E0: STATE_BASE + 0x400000}
        for ptr, block in blocks.items():
            if not m.is_mapped(ptr, 4) or m.u32(ptr) == 0:
                self.poke(ptr, struct.pack(">I", block))
        w, h = s.profile.screen
        self.poke(UI_DC + 0x1C, struct.pack(">IIf", w, h, w / h))

    # the TU4 Dvar_Get* take the dvar name (no dvar_t* in the menu's hands)
    def _dvar_value(self, s, cpu):
        a = cpu.r[3] & 0xFFFFFFFF
        name = s.mem.cstr(a, 128) if a else ""
        key = name.lower()
        if key not in self.p.dvars:
            s.warn_once(f"dvar {name} not in the profile (0)")
        return self.p.dvars.get(key, 0)

    def dvar_get_bool(self, s, cpu):
        cpu.r[3] = 1 if self._dvar_value(s, cpu) else 0

    def dvar_get_int(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = (0 if isinstance(v, str) else int(v)) & 0xFFFFFFFF

    def dvar_get_string(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = self.static_str(v if isinstance(v, str) else str(v))

    def dvar_set_by_name(self, s, cpu):
        a, b = cpu.r[3] & 0xFFFFFFFF, cpu.r[4] & 0xFFFFFFFF
        s.log_line(f"dvar set {s.mem.cstr(a, 128) if a else ''} = {s.mem.cstr(b, 256) if b else ''}")
        cpu.r[3] = 0


class COD4TU4(X360Profile):
    def install(self, s):
        e = self.eng = COD4Engine(self)
        e.setup(s)
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_TEXTWIDTH] = e.text_width
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[DVAR_GETBOOL] = e.dvar_get_bool
        h[DVAR_GETINT] = e.dvar_get_int
        h[DVAR_GETSTRING] = e.dvar_get_string
        h[DVAR_SETFROMSTRINGBYNAME] = e.dvar_set_by_name
        h[VA] = e.va
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[SL_GETSTRINGOFSIZE] = e.sl_get_string
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[CG_GAMEMESSAGE] = e.game_message
        h[SV_GAMESENDSERVERCOMMAND] = e.send_server_command
        h[SV_SENDSERVERCOMMAND_0] = e.send_server_command


ZHIVA = {"menu": "Zhiva COD4 (Xbox 360, TU4)", "open": "left", "hold": 3, "close": "left",
         "nav": "up/down scroll, A select, RB/LB tabs", "render_hook": RENDER_HOOK, "boot_virtual_s": 20,
         "notes": "opens with D-pad Left while LT is released; the boot waits on XamGetCurrentTitleId == "
                  "415607E6, checks the game module name default_mp.xex, the retail flag at 0x8E038610 and "
                  "kernel 2.0.17559"}

PROFILE = COD4TU4(
    key="cod4_x360",
    title="Call of Duty 4: Modern Warfare (Xbox 360, MP TU4)",
    title_id="415607E6",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x03000000,                 # code + data + bss: the menu reads 0x849F2DF0 / 0x84F8C730
    text_range=(0x82000000, 0x823A0000),   # highest code address the menu uses: 0x8236E0C4; data from 0x823F0000
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
        FrameCall360("render hook 0x8216CAA0", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={"cod4.exe": ZHIVA, "cod4.xex": ZHIVA},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC,
            "R_TextWidth": R_TEXTWIDTH, "DB_FindXAssetHeader": DB_FINDXASSETHEADER, "Dvar_GetBool": DVAR_GETBOOL,
            "Dvar_GetInt": DVAR_GETINT, "Dvar_GetString": DVAR_GETSTRING,
            "Dvar_SetFromStringByName": DVAR_SETFROMSTRINGBYNAME, "va": VA, "Cbuf_AddText": CBUF_ADDTEXT,
            "SL_GetStringOfSize": SL_GETSTRINGOFSIZE, "CG_DrawRotatedPicPhysical": CG_DRAWROTATEDPICPHYSICAL,
            "CG_GameMessage": CG_GAMEMESSAGE, "SV_GameSendServerCommand": SV_GAMESENDSERVERCOMMAND},
    dvars=DVARS,
    xasset_material=(4,),
    xasset_font=(0x14,),
    update_name="TU4",
)
