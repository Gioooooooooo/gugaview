"""Call of Duty: Ghosts, Xbox 360 multiplayer (default_mp.xex), title update 17. Title id 415608FC.

Both Zhiva Ghosts menus wait on XamGetCurrentTitleId == 415608FC, compare the game module's BaseDllName
(XexPcToFileHeader(0x82000000)) with "default_mp.xex", then fill a table of TU17 game addresses and patch / detour
from it. The addresses below are the menus' own call targets (identified by their argument patterns):

  Zhiva Ghosts (Ghosts.xex): client-side, draws with the renderer from its detour of 0x8266BFE0 every frame
  R_AddCmdDrawText          0x8266CEB8  (text, maxChars, font, x, y, xScale, yScale, rot, color@slot8, style@slot9)
  R_AddCmdDrawStretchPic    0x8266AF28  (x, y, w, h, s0, t0, s1, t1, color@slot8, material@slot9)
  R_TextWidth               0x8264DC78  (text, maxChars, font)
  DB_FindXAssetHeader       0x82376680  (type, name, allowCreateDefault): type 5 = material, 0x18 = font
  CG_DrawRotatedPicPhysical 0x82270138  (scrPlace, x, y, w, h, angle, color r9, material r10): check marks
  CG_GameMessage            0x82282090  (localClientNum, text): "No Recoil [^2ON^7]" feed messages
  Cbuf_AddText              0x8244C738  (localClientNum, text)
  va                        0x8256E970
  SL_GetStringOfSize        0x82493100  (str, user, len, type)
  Dvar_GetBool / GetInt / GetFloat / GetString  0x825639B0 / 0x82563A18 / 0x82563A80 / 0x82563AF0  (name)
  UI_GetMapDisplayName / UI_GetGameTypeDisplayName  0x82527AD0 / 0x82527CF8 (internal name -> display name)
  render hook               0x8266BFE0  (detoured; the menu draws from there)
  Game data it dereferences (pointer variables; the stand-in points them at zeroed blocks):
  0x82AD56FC cg_t*  0x82AD56F8 cgs_t*  0x82AD11AC clientInfo (0x1EC each)  0x82BAC404 centities
  0x83D51E20 vidConfig copy (0x30 bytes: displayWidth +0x20, displayHeight +0x24)

  Zhiva Ghosts Host (GhostsHost.xex): server-side, builds its menu out of game hud elements (game_hudelem_t)
  and drives it from script notifies (VM_Notify detour): "begin" sets up a client (host check), "dpad_left" etc.
  from notifyOnPlayerCommand move it. The stand-in plays the game's part: it sends "begin" / "spawned_player"
  for client 0, turns pad presses into the button notifies, advances level.time and draws the hud elements.
  VM_Notify                 0x8249B538  (notifyListOwnerId, stringValue, top)  detoured by the menu
  Scr_GetSelf               0x82494B78  (id) -> entity number
  SL_ConvertToString        0x82492318  (stringValue) -> char*
  HudElem_Alloc / Free      0x823EBB10 (clientNum, team) / 0x823EBC48 (elem)
  G_MaterialIndex           0x8215DC68  (name) -> index (hudelem +0x4C)
  G_LocalizedStringIndex    0x8215FEB8  (text) -> index (hudelem +0x84)
  SV/party "is host"        0x825FE998  (session 0x8413DD08, clientNum) -> bool
  0x8337B680 g_entities (0x280 each, gclient_t* at +0x158)  0x83377238 level.time
  hudelem layout used: type +0 (1 text, 4 material), x +4, y +8, fontScale +0x14, font +0x24, alignOrg +0x28,
  alignScreen +0x2C, color +0x30 (RGBA bytes), width +0x44, height +0x48, material +0x4C, text +0x84, sort +0x88

No game exe ships for Ghosts here: the stand-in engine (HLE at these TU17 addresses) is what the profile is tested on.
"""
import struct

from .bo2_119 import FONTS, text_width
from .x360_base import Engine360, FrameCall360, X360Profile
from ..model import Button, DrawCmd

M32 = 0xFFFFFFFF
TITLE_ID = 0x415608FC
SCREEN = (1280, 720)

R_ADDCMD_DRAWTEXT = 0x8266CEB8
R_ADDCMD_DRAWSTRETCHPIC = 0x8266AF28
R_TEXTWIDTH = 0x8264DC78
DB_FINDXASSETHEADER = 0x82376680
CG_DRAWROTATEDPICPHYSICAL = 0x82270138
CG_GAMEMESSAGE = 0x82282090
CBUF_ADDTEXT = 0x8244C738
VA = 0x8256E970
SL_GETSTRINGOFSIZE = 0x82493100
SL_CONVERTTOSTRING = 0x82492318
SCR_GETSELF = 0x82494B78
DVAR_GETBOOL = 0x825639B0
DVAR_GETINT = 0x82563A18
DVAR_GETFLOAT = 0x82563A80
DVAR_GETSTRING = 0x82563AF0
UI_GETMAPDISPLAYNAME = 0x82527AD0
UI_GETGAMETYPEDISPLAYNAME = 0x82527CF8
HUDELEM_ALLOC = 0x823EBB10
HUDELEM_FREE = 0x823EBC48
G_MATERIALINDEX = 0x8215DC68
G_LOCALIZEDSTRINGINDEX = 0x8215FEB8
SESSION_ISHOST = 0x825FE998
VM_NOTIFY = 0x8249B538
RENDER_HOOK = 0x8266BFE0

CGS_PTR = 0x82AD56F8
CG_PTR = 0x82AD56FC
CLIENTINFO_PTR = 0x82AD11AC
CENTITY_PTR = 0x82BAC404
VIDCONFIG = 0x83D51E20
G_ENTITIES = 0x8337B680
G_ENTITY_HEALTH = 0x1A8
LEVEL_TIME = 0x83377238

STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000
GCLIENTS = STATE_BASE + 0x500000          # 18 x 0x4000 stand-in gclient_t
HUDELEMS = STATE_BASE + 0x700000          # stand-in g_hudElems
HUDELEM_SIZE, HUDELEM_COUNT = 0xC0, 1024
NOTIFY_OWNER = 0x1000                    # notifyListOwnerId of player entity n = NOTIFY_OWNER + n

DVARS = {"cl_ingame": True, "g_gametype": "war", "ui_mapname": "mp_prisonbreak", "party_maxplayers": 12,
         "cg_fov": 65.0, "sv_running": True, "party_host": True, "name": "GugaView"}

# pad button -> the notify the game sends for it (the commands the host menu binds with notifyOnPlayerCommand)
BUTTON_NOTIFIES = [(Button.UP, "dpad_up"), (Button.DOWN, "dpad_down"), (Button.LEFT, "dpad_left"),
                   (Button.RIGHT, "dpad_right"), (Button.CROSS, "button_a"), (Button.CIRCLE, "button_b"),
                   (Button.SQUARE, "button_x"), (Button.TRIANGLE, "button_y"), (Button.L1, "button_lshldr"),
                   (Button.R1, "button_rshldr"), (Button.L2, "button_ltrig"), (Button.R2, "button_rtrig"),
                   (Button.L3, "button_lstick"), (Button.R3, "button_rstick"), (Button.SELECT, "button_back")]

VIRTUAL_H = 480.0
HUD_FONT_PX = 12.0                        # virtual-pixel height of a hud font at fontScale 1 (_hud_util level.fontHeight)


class GhostsEngine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, cgs, clientinfo, centities, gclients, hud)",
                  "rw")
        for ptr, block in {CGS_PTR: STATE_BASE, CG_PTR: STATE_BASE + 0x200000,
                           CLIENTINFO_PTR: STATE_BASE + 0x400000, CENTITY_PTR: STATE_BASE + 0x600000}.items():
            self.poke(ptr, struct.pack(">I", block))
        for i in range(18):                                   # g_entities[i].client, .health
            self.poke(G_ENTITIES + 0x280 * i + 0x158, struct.pack(">I", GCLIENTS + 0x4000 * i))
            # the host menu closes itself every frame while its owner's health (+0x1A8) is <= 0 (menu 0x9002A1BC)
            self.poke(G_ENTITIES + 0x280 * i + G_ENTITY_HEALTH, struct.pack(">i", 100))
        w, h = s.profile.screen
        vid = bytearray(0x30)
        struct.pack_into(">IIII", vid, 0, w, h, w, h)
        struct.pack_into(">II", vid, 0x20, w, h)
        struct.pack_into(">f", vid, 0x2C, w / h)
        self.poke(VIDCONFIG, bytes(vid))
        self.poke(LEVEL_TIME, struct.pack(">I", 0))
        self.hud_used = set()
        self.loc_strings = [""]
        self.materials = [""]
        self.sl_ptrs = {}
        self.notify_top = s.game_heap.alloc(0x40)
        self.last_buttons = 0
        self.begun = False
        s.frame_start_hooks.append(self.frame_start)
        s.frame_end_hooks.append(self.draw_hud)

    # ------------------------------------------------------------------ dvars / strings
    def _dvar_value(self, s, cpu):
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128).lower() if a else ""
        if name not in self.p.dvars:
            s.log_line(f"dvar {name} not in the profile (0)")
        return self.p.dvars.get(name, 0)

    def dvar_get_bool(self, s, cpu):
        cpu.r[3] = 1 if self._dvar_value(s, cpu) else 0

    def dvar_get_int(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = int(v) & M32 if isinstance(v, (int, float)) else 0

    def dvar_get_float(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.f[1] = float(v) if isinstance(v, (int, float)) else 0.0

    def dvar_get_string(self, s, cpu):
        v = self._dvar_value(s, cpu)
        cpu.r[3] = self.static_str(v if isinstance(v, str) else str(v))

    def passthrough_str(self, s, cpu):
        a = cpu.r[3] & M32
        cpu.r[3] = a if a else self.static_str("")

    def text_width_ghosts(self, s, cpu):
        self.text_width(s, cpu, text_reg=3, max_reg=4, font_reg=5)

    def sl_id(self, text):
        tab = getattr(self, "_sl", None)
        if tab is None:
            tab = self._sl = {}
        return tab.setdefault(text, 0x100 + len(tab))

    def sl_convert_to_string(self, s, cpu):
        sid = cpu.r[3] & M32
        text = next((t for t, i in getattr(self, "_sl", {}).items() if i == sid), "")
        if text not in self.sl_ptrs:
            a = s.game_heap.alloc(len(text) + 1)
            s.mem.write(a, text.encode("latin1") + b"\0")
            self.sl_ptrs[text] = a
        cpu.r[3] = self.sl_ptrs[text]

    def scr_get_self(self, s, cpu):
        o = cpu.r[3] & M32
        cpu.r[3] = o - NOTIFY_OWNER if NOTIFY_OWNER <= o < NOTIFY_OWNER + 18 else 0x7FF

    def is_host(self, s, cpu):
        cpu.r[3] = 1 if (cpu.r[4] & M32) == 0 else 0

    # ------------------------------------------------------------------ hud elements (server-side menus)
    def hudelem_alloc(self, s, cpu):
        for i in range(HUDELEM_COUNT):
            if i not in self.hud_used:
                self.hud_used.add(i)
                a = HUDELEMS + HUDELEM_SIZE * i
                s.mem.write(a, bytes(HUDELEM_SIZE))
                s.mem.w32(a + HUDELEM_SIZE - 8, cpu.r[3] & M32)       # clientNum, team (game_hudelem_t tail)
                s.mem.w32(a + HUDELEM_SIZE - 4, cpu.r[4] & M32)
                cpu.r[3] = a
                return
        s.warn_once("hud elements exhausted")
        cpu.r[3] = 0

    def hudelem_free(self, s, cpu):
        a = cpu.r[3] & M32
        i = (a - HUDELEMS) // HUDELEM_SIZE
        if HUDELEMS <= a < HUDELEMS + HUDELEM_SIZE * HUDELEM_COUNT:
            self.hud_used.discard(i)
            s.mem.write(a, bytes(HUDELEM_SIZE))
        cpu.r[3] = 0

    def _index(self, s, cpu, table):
        a = cpu.r[3] & M32
        text = s.mem.cstr(a, 1024) if a else ""
        if text not in table:
            table.append(text)
        cpu.r[3] = table.index(text)

    def localized_string_index(self, s, cpu):
        self._index(s, cpu, self.loc_strings)

    def material_index(self, s, cpu):
        self._index(s, cpu, self.materials)

    def draw_hud(self, s):
        """CG_DrawHudElems for the stand-in: every live hud element, by sort, in 640x480 virtual space."""
        if not self.hud_used:
            return
        m = s.mem
        w, h = s.profile.screen
        k = h / VIRTUAL_H
        now = m.s32(LEVEL_TIME)

        def frac(a, start_off, dur_off):
            """Progress of a hud tween (moveOverTime / fadeOverTime) at level.time: 0..1, 1 = done/none."""
            dur = m.s32(a + dur_off)
            if dur <= 0:
                return 1.0
            return min(1.0, max(0.0, (now - m.s32(a + start_off)) / dur))

        elems = []
        for i in sorted(self.hud_used):
            a = HUDELEMS + HUDELEM_SIZE * i
            t = m.u32(a)
            if t not in (1, 4):
                continue
            col = m.read(a + 0x30, 4)
            k_fade = frac(a, 0x38, 0x3C)                   # fromColor +0x34, fadeStartTime +0x38, fadeTime +0x3C
            if k_fade < 1.0:
                fc = m.read(a + 0x34, 4)
                col = bytes(int(round(f + (c - f) * k_fade)) for c, f in zip(col, fc))
            if col[3] == 0:
                continue
            sort = struct.unpack(">f", m.read(a + 0x88, 4))[0]
            elems.append((sort, i, a, t, tuple(c / 255.0 for c in col)))
        elems.sort(key=lambda e: (e[0], e[1]))
        for _sort, _i, a, t, color in elems:
            x, y = struct.unpack(">ff", m.read(a + 4, 8))
            org, scr = m.u32(a + 0x28), m.u32(a + 0x2C)
            k_move = frac(a, 0x70, 0x74)                   # fromX/Y +0x60/+0x64, fromAlign +0x68/+0x6C
            if k_move < 1.0 and (m.u32(a + 0x68), m.u32(a + 0x6C)) == (org, scr):
                fx, fy = struct.unpack(">ff", m.read(a + 0x60, 8))
                x, y = fx + (x - fx) * k_move, fy + (y - fy) * k_move
            if t == 1:
                idx = m.u32(a + 0x84)
                text = self.loc_strings[idx] if idx < len(self.loc_strings) else ""
                if not text:
                    continue
                scale = struct.unpack(">f", m.read(a + 0x14, 4))[0] or 1.0
                px = HUD_FONT_PX * k
                ew = text_width(text, px) * scale
                eh = px * scale
                sx, sy = self._place(x, y, scr, w, h, k)
                sx -= ew * (org & 3) / 2.0
                sy -= eh * ((org >> 2) & 3) / 2.0
                s.add_draw(DrawCmd("text", sx, sy + eh, text=text, font=f"hudfont{m.u32(a + 0x24)}", font_px=px,
                                   scale_x=scale, scale_y=scale, color=color), 0)
            else:
                idx = m.u32(a + 0x4C)
                mat = self.materials[idx] if idx < len(self.materials) else ""
                ew, eh = m.s32(a + 0x44) * k, m.s32(a + 0x48) * k
                if (scr & 0xF) == 4:
                    ew = m.s32(a + 0x44) * w / 640.0
                sx, sy = self._place(x, y, scr, w, h, k)
                sx -= ew * (org & 3) / 2.0
                sy -= eh * ((org >> 2) & 3) / 2.0
                s.add_draw(DrawCmd("rect" if mat in ("", "white", "$white") else "pic", sx, sy, ew, eh,
                                   color=color, material=mat or "white"), 0)

    @staticmethod
    def _place(x, y, scr, w, h, k):
        """alignScreen: horizontal in the low nibble, vertical in the high nibble (1 left/top, 2 center/middle,
        3 right/bottom, 4 fullscreen)."""
        hz, vt = scr & 0xF, (scr >> 4) & 0xF
        side = (w - 640.0 * k) / 2.0
        sx = {1: side + x * k, 2: w / 2.0 + x * k, 3: w - side + x * k, 4: x * w / 640.0}.get(hz, x * k)
        sy = {2: h / 2.0 + y * k, 3: h + y * k}.get(vt, y * k)
        return sx, sy

    # ------------------------------------------------------------------ the game's side of a server-side menu
    def notify(self, s, client, name):
        s.guest_call(VM_NOTIFY, 0, (NOTIFY_OWNER + client, self.sl_id(name), self.notify_top))

    def frame_start(self, s):
        s.mem.w32(LEVEL_TIME, (s.clock_us - 1_000_000) // 1000)
        if VM_NOTIFY not in s.detours:
            return
        if not self.begun:
            self.begun = True
            self.notify(s, 0, "begin")
            self.notify(s, 0, "spawned_player")
        b = int(s.pad.buttons)
        new = b & ~self.last_buttons
        self.last_buttons = b
        for flag, name in BUTTON_NOTIFIES:
            if new & flag:
                self.notify(s, 0, name)


class GhostsTU17(X360Profile):
    def install(self, s):
        e = self.eng = GhostsEngine(self)
        e.setup(s)
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_TEXTWIDTH] = e.text_width_ghosts
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[CG_GAMEMESSAGE] = e.game_message
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[VA] = e.va
        h[SL_GETSTRINGOFSIZE] = e.sl_get_string
        h[SL_CONVERTTOSTRING] = e.sl_convert_to_string
        h[SCR_GETSELF] = e.scr_get_self
        h[DVAR_GETBOOL] = e.dvar_get_bool
        h[DVAR_GETINT] = e.dvar_get_int
        h[DVAR_GETFLOAT] = e.dvar_get_float
        h[DVAR_GETSTRING] = e.dvar_get_string
        h[UI_GETMAPDISPLAYNAME] = e.passthrough_str
        h[UI_GETGAMETYPEDISPLAYNAME] = e.passthrough_str
        h[HUDELEM_ALLOC] = e.hudelem_alloc
        h[HUDELEM_FREE] = e.hudelem_free
        h[G_MATERIALINDEX] = e.material_index
        h[G_LOCALIZEDSTRINGINDEX] = e.localized_string_index
        h[SESSION_ISHOST] = e.is_host


ZHIVA = {"menu": "Zhiva Ghosts (Xbox 360, TU17)", "open": "left", "hold": 3, "close": "left",
         "nav": "up/down scroll, A select, RB next tab", "render_hook": RENDER_HOOK, "boot_virtual_s": 20,
         "notes": "opens with D-pad Left while LT is released; the boot waits on XamGetCurrentTitleId == "
                  "415608FC and checks the game module name default_mp.xex"}
ZHIVA_HOST = {"menu": "Zhiva Ghosts Host (Xbox 360, TU17)", "open": "left", "hold": 3, "close": "left",
              "nav": "up/down scroll, X select, B back", "boot_virtual_s": 20,
              "notes": "server-side hud-element menu: the stand-in sends 'begin' for client 0 (the host) and turns "
                       "pad presses into notifyOnPlayerCommand notifies (dpad_left opens)"}

PROFILE = GhostsTU17(
    key="ghosts_tu17",
    title="Call of Duty: Ghosts (Xbox 360, MP TU17)",
    title_id="415608FC",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x02000000,
    text_range=(0x82000000, 0x82A00000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
        FrameCall360("render hook 0x8266BFE0", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={"ghosts.exe": ZHIVA, "ghosts.xex": ZHIVA, "ghosts_h.exe": ZHIVA_HOST, "ghostshost.xex": ZHIVA_HOST},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC,
            "R_TextWidth": R_TEXTWIDTH, "DB_FindXAssetHeader": DB_FINDXASSETHEADER,
            "CG_DrawRotatedPicPhysical": CG_DRAWROTATEDPICPHYSICAL, "CG_GameMessage": CG_GAMEMESSAGE,
            "Cbuf_AddText": CBUF_ADDTEXT, "va": VA, "SL_GetStringOfSize": SL_GETSTRINGOFSIZE,
            "SL_ConvertToString": SL_CONVERTTOSTRING, "Scr_GetSelf": SCR_GETSELF,
            "Dvar_GetBool": DVAR_GETBOOL, "Dvar_GetInt": DVAR_GETINT, "Dvar_GetFloat": DVAR_GETFLOAT,
            "Dvar_GetString": DVAR_GETSTRING, "UI_GetMapDisplayName": UI_GETMAPDISPLAYNAME,
            "UI_GetGameTypeDisplayName": UI_GETGAMETYPEDISPLAYNAME, "HudElem_Alloc": HUDELEM_ALLOC,
            "HudElem_Free": HUDELEM_FREE, "G_MaterialIndex": G_MATERIALINDEX,
            "G_LocalizedStringIndex": G_LOCALIZEDSTRINGINDEX, "IsHost": SESSION_ISHOST, "VM_Notify": VM_NOTIFY},
    dvars=DVARS,
    xasset_material=(5,),
    xasset_font=(0x18,),
    update_name="TU17",
)
