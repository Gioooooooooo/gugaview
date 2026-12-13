"""Call of Duty: World at War, Xbox 360 multiplayer (default_mp.xex), title update 7. Title id 4156081C.

There is no game executable here: the stand-in engine (HLE at the TU7 addresses) is all there is. The addresses
come from the Zhiva WAW menu (WAW.xex) itself: at boot it fills a table of TU7 game addresses (a heap struct whose
pointer is at 0x900638D0, copied to 0x9005A564..) and calls every engine function through it. What each one is was
worked out from the menu's argument patterns:

  R_AddCmdDrawText          0x82401C30  (text, maxChars, font, x, y, xScale, yScale, rot, color@slot8, style@slot9)
  R_AddCmdDrawStretchPic    0x82401410  (x, y, w, h, s0, t0, s1, t1, color@slot8, material@slot9)
  R_TextWidth               0x823FFF28  (text, maxChars, font)
  DB_FindXAssetHeader       0x821EA5D8  (type, name, allowCreateDefault, -1): 6 = material, 0x15 = font
  CG_DrawRotatedPicPhysical 0x8215CEC0  (scrPlace 0x8274F6A8, x, y, w, h, angle, color r9, material r10)
  Dvar_GetBool / GetInt / GetString  0x822BE0E8 / 0x822BE158 / 0x822BE230  (name)  ("cl_ingame" gates all drawing)
  Dvar_SetStringByName      0x822BFD88  (name, value)
  va                        0x822C38D8
  Cbuf_AddText              0x8226FF08  (localClientNum, text)
  SL_GetString              0x8222D368  (str, user)
  CG_GameMessage            0x8216EC68  (localClientNum, text): "No Flinch [^2ON^7]"
  SV_GameSendServerCommand  0x82285FA8  (clientNum, type, text)
  UI_GetMapDisplayName / UI_GetGameTypeDisplayName  0x8229FA18 / 0x8229F7A0  (name) -> display name
  render hook               0x82402A00  (detoured; the menu reads its pad, runs its input and draws from there)
Other detours (0x822B2F38: ESP / host checks, 0x82401410 / 0x82401C30: the draw functions themselves, and
0x82164458 0x82165518 0x821A80C0 0x821B13A8 0x822EBC50 0x82338B00 0x82437B20 0x82463714: aimbot,
anti-derank, stat reset guard ...) are not called by the stand-in; unknown table functions (compass, tag
positions, Com_GetClientDObj ...) return 0.
Game data the menu dereferences (the stand-in points the pointer variables at zeroed blocks):
  0x84FAA578 vidConfig (0x2C bytes: displayWidth +0x1C, displayHeight +0x20)   0x8268CD98 cg_t* (clientNum @0)
  0x8268FC30 centity array (0x2B0 each)   0x8268CD78 0x826E8BD8 0x826E8BDC other pointers
  0x852336B5 the player's name (copied into the menu's gamertag editor)
"""
import struct

from .bo2_119 import FONTS
from .x360_base import Engine360, FrameCall360, X360Profile, M32

TITLE_ID = 0x4156081C
SCREEN = (1280, 720)

DB_FINDXASSETHEADER = 0x821EA5D8
DVAR_GETBOOL = 0x822BE0E8
DVAR_GETINT = 0x822BE158
DVAR_GETSTRING = 0x822BE230
DVAR_SETSTRINGBYNAME = 0x822BFD88
R_TEXTWIDTH = 0x823FFF28
VA = 0x822C38D8
CBUF_ADDTEXT = 0x8226FF08
SL_GETSTRING = 0x8222D368
R_ADDCMD_DRAWSTRETCHPIC = 0x82401410
R_ADDCMD_DRAWTEXT = 0x82401C30
CG_DRAWROTATEDPICPHYSICAL = 0x8215CEC0
CG_GAMEMESSAGE = 0x8216EC68
SV_GAMESENDSERVERCOMMAND = 0x82285FA8
UI_GETMAPDISPLAYNAME = 0x8229FA18
UI_GETGAMETYPEDISPLAYNAME = 0x8229F7A0
RENDER_HOOK = 0x82402A00

VIDCONFIG = 0x84FAA578
CG_PTR = 0x8268CD98
CENTITY_PTR = 0x8268FC30
PTR_VARS = (0x8268CD78, 0x826E8BD8, 0x826E8BDC)
PLAYER_NAME = 0x852336B5
STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000

DVARS = {
    "cl_ingame": True, "g_gametype": "tdm", "ui_mapname": "mp_castle", "sv_serverid": 1, "cg_fov": 65.0,
    "party_maxplayers": 18, "name": "GugaView",
}


class WaWEngine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, centities, ...)", "rw")
        blocks = {CG_PTR: STATE_BASE, CENTITY_PTR: STATE_BASE + 0x200000}
        for i, p in enumerate(PTR_VARS):
            blocks[p] = STATE_BASE + 0x400000 + 0x80000 * i
        for ptr, block in blocks.items():
            self.poke(ptr, struct.pack(">I", block))
        w, h = s.profile.screen
        vid = bytearray(0x2C)
        struct.pack_into(">IIII", vid, 0, w, h, w, h)
        struct.pack_into(">II", vid, 0x1C, w, h)
        struct.pack_into(">f", vid, 0x28, w / h)
        self.poke(VIDCONFIG, bytes(vid))
        self.poke(PLAYER_NAME, s.player_name.encode("latin1")[:31] + b"\0")

    def _dvar_value(self, s, cpu):
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128) if a else ""
        if name.lower() not in self.p.dvars:
            s.log_line(f"dvar {name} not in the profile (0)")
        return self.p.dvars.get(name.lower(), 0)

    def dvar_get_bool(self, s, cpu):
        cpu.r[3] = 1 if self._dvar_value(s, cpu) else 0

    def dvar_get_int(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = int(v) & M32 if isinstance(v, (int, float)) else 0

    def dvar_get_string(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = self.static_str(v if isinstance(v, str) else str(v))

    def dvar_set_string(self, s, cpu):
        n, v = cpu.r[3] & M32, cpu.r[4] & M32
        s.log_line(f"dvar set {s.mem.cstr(n, 128) if n else ''} = {s.mem.cstr(v, 256) if v else ''!r}")
        cpu.r[3] = 0

    def passthrough(self, s, cpu):
        pass                                     # returns its string argument (display name = internal name)


class WaWTU7(X360Profile):
    def install(self, s):
        e = self.eng = WaWEngine(self)
        e.setup(s)
        h = s.game_hle
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[DVAR_GETBOOL] = e.dvar_get_bool
        h[DVAR_GETINT] = e.dvar_get_int
        h[DVAR_GETSTRING] = e.dvar_get_string
        h[DVAR_SETSTRINGBYNAME] = e.dvar_set_string
        h[R_TEXTWIDTH] = e.text_width
        h[VA] = e.va
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[SL_GETSTRING] = e.sl_get_string
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[CG_GAMEMESSAGE] = e.game_message
        h[SV_GAMESENDSERVERCOMMAND] = e.send_server_command
        h[UI_GETMAPDISPLAYNAME] = e.passthrough
        h[UI_GETGAMETYPEDISPLAYNAME] = e.passthrough



ZHIVA = {"menu": "Zhiva WAW (Xbox 360, TU7)", "open": "left", "hold": 3, "close": "left",
         "nav": "up/down scroll, LB/RB tabs, A select, B back", "render_hook": RENDER_HOOK, "boot_virtual_s": 20,
         "notes": "opens with D-pad Left while LT is released; the boot checks XamGetCurrentTitleId == 4156081C, "
                  "the game module name default_mp.xex, the retail flag at 0x8E038610 and kernel 2.0.17559"}

PROFILE = WaWTU7(
    key="waw_x360",
    title="Call of Duty: World at War (Xbox 360, MP TU7)",
    title_id="4156081C",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x04000000,
    text_range=(0x82000000, 0x82800000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
        FrameCall360("render hook 0x82402A00", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
    ],
    auto_render=False,
    fonts=FONTS,
    native=[],
    menu_hints={"waw.exe": ZHIVA, "waw.xex": ZHIVA},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC,
            "R_TextWidth": R_TEXTWIDTH, "DB_FindXAssetHeader": DB_FINDXASSETHEADER, "Dvar_GetBool": DVAR_GETBOOL,
            "Dvar_GetInt": DVAR_GETINT, "Dvar_GetString": DVAR_GETSTRING,
            "Dvar_SetStringByName": DVAR_SETSTRINGBYNAME, "va": VA, "Cbuf_AddText": CBUF_ADDTEXT,
            "SL_GetString": SL_GETSTRING, "CG_DrawRotatedPicPhysical": CG_DRAWROTATEDPICPHYSICAL,
            "CG_GameMessage": CG_GAMEMESSAGE, "SV_GameSendServerCommand": SV_GAMESENDSERVERCOMMAND,
            "UI_GetMapDisplayName": UI_GETMAPDISPLAYNAME, "UI_GetGameTypeDisplayName": UI_GETGAMETYPEDISPLAYNAME},
    dvars=DVARS,
    xasset_material=(6,),
    xasset_font=(0x15,),
    update_name="TU7",
)
