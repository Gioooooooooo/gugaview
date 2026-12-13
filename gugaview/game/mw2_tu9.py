"""Call of Duty: Modern Warfare 2, Xbox 360 multiplayer (default_mp.xex), title update 9. Title id 41560817.
(work in progress)"""
import struct

from .bo2_119 import FONTS
from .x360_base import M32, Engine360, FrameCall360, X360Profile

TITLE_ID = 0x41560817

R_ADDCMD_DRAWTEXT = 0x82350278
R_ADDCMD_DRAWSTRETCHPIC = 0x8234F9B8
R_TEXTWIDTH = 0x8234DD20
DB_FINDXASSETHEADER = 0x8219BBC8
CG_DRAWROTATEDPICPHYSICAL = 0x820F7900
CG_GAMEMESSAGE = 0x821071D0
CBUF_ADDTEXT = 0x82224990
DVAR_GETBOOL = 0x8229EEE8
DVAR_GETINT = 0x8229EF50
DVAR_GETSTRING = 0x8229F0A8
SL_GETSTRINGOFSIZE = 0x82241E90
VA = 0x822A7028
UI_GETMAPDISPLAYNAME = 0x822729A0
UI_GETGAMETYPEDISPLAYNAME = 0x82272BD0
SV_GAMESENDSERVERCOMMAND = 0x822548D8
XAMINPUTGETSTATE = 0x823B64C4          # the game's XamInputGetState wrapper (userIndex, flags, XINPUT_STATE*)
FRAME_HOOK = 0x82285C98             # per-frame game update the menu runs its logic from
RENDER_HOOK = 0x82351748            # end of the frame's 2D drawing: the menu draws from here
VIDCONFIG = 0x83647860              # 0x34 bytes the menu copies each frame: width +0x20, height +0x24

CGS_PTR = 0x825B861C
CG_PTR = 0x825B8638
CENTITY_PTR = 0x825BE150
CLIENTACTIVE_PTR = 0x8268BBD8

# server side (MW2Host.xex: a host menu built from HUD elements)
HUDELEM_ALLOC = 0x821DF928           # (clientNum, teamNum) -> game_hudelem_t*
HUDELEM_FREE = 0x821DF9C0            # (game_hudelem_t*)
G_LOCALIZEDSTRINGINDEX = 0x8220C7A0  # (text) -> configstring index (hudelem .text)
G_MATERIALINDEX = 0x8220C960         # (name) -> material index (hudelem .materialIndex)
G_ENTITIES = 0x82F03600
LEVEL_TIME = 0x8310A12C              # level.time (ms)
HUD_POOL, HUD_STRIDE, HUD_COUNT = 0x43600000, 0xC0, 1024
# script side (from MW2Host.xex's game function table at menu 0x90048C00..0x90048D84, filled at boot)
SL_CONVERTTOSTRING = 0x822418C8      # (scr_string_t) -> const char*            (menu table 0x90048D48)
SCR_GETSELF = 0x82243758             # (notifyListOwnerId) -> entity number      (menu table 0x90048D4C)
VM_NOTIFY = 0x8224A9A0               # (notifyListOwnerId, stringValue, top): every script notify; host menus hook it
NOTIFY_ON_PLAYER_COMMAND = 0x82225858  # (ent, "+actionslot 3", "dpad_left"): client command -> notify (0x90048CDC)
IS_CLIENT_HOST = 0x82320138          # (session*, clientNum) -> bool: host check (menu table 0x90048D50)
DVAR_SET_STRING = 0x822A1100         # (dvarName, value): MW2Host sets loc_warnings(UI) "0" (menu table 0x90048C48)
CLIENT_NAME = 0x820E22F0             # (g_entities[n].client->[+0x2B4]) -> player name string (menu table 0x90048CB8)
ENT_SIZE, ENT_CLIENT = 0x280, 0x158  # gentity_t size / ->client (as MW2Host indexes g_entities)
GCLIENT_BASE, GCLIENT_SIZE = 0x43500000, 0x4000   # stand-in gclient_t blocks (inside STATE_BASE)
OWNER_BASE = 0x1000                  # stand-in script object id of client n = OWNER_BASE + n
# pad button -> notify name a host menu registers for it (the menu's own table at mw2_h 0x9002F348: MW2's default
# Xbox bindings, e.g. dpad_left = "+actionslot 3", button_a = "+gostand")
PAD_NOTIFY = [("UP", "dpad_up"), ("DOWN", "dpad_down"), ("LEFT", "dpad_left"), ("RIGHT", "dpad_right"),
              ("L2", "button_ltrig"), ("R2", "button_rtrig"), ("R1", "button_rshldr"), ("L1", "button_lshldr"),
              ("R3", "button_rstick"), ("L3", "button_lstick"), ("CROSS", "button_a"), ("CIRCLE", "button_b"),
              ("SQUARE", "button_x"), ("TRIANGLE", "button_y"), ("SELECT", "button_back")]

STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000
SCREEN = (1280, 720)

DVARS = {
    "cl_ingame": True, "cg_fov": 65.0, "cg_thirdperson": False, "g_gametype": "war", "ui_mapname": "mp_rust",
    "party_maxplayers": 18, "sv_hostname": "GugaView", "party_host": True, "name": "GugaView",
}


class MW2Engine(Engine360):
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
        m.write(STATE_BASE + 0x6AC30, struct.pack(">II", w, h))      # cg_t refdef width / height
        self.poke(VIDCONFIG + 0x20, struct.pack(">II", w, h))

    def _dvar_name(self, s, cpu):
        a = cpu.r[3] & M32
        return s.mem.cstr(a, 128) if a else ""

    def dvar_get_bool(self, s, cpu):
        v = self.p.dvars.get(self._dvar_name(s, cpu).lower(), False)
        cpu.r[3] = 1 if v else 0

    def dvar_get_int(self, s, cpu):
        v = self.p.dvars.get(self._dvar_name(s, cpu).lower(), 0)
        cpu.r[3] = int(v) & M32 if not isinstance(v, str) else 0

    def dvar_get_string(self, s, cpu):
        v = self.p.dvars.get(self._dvar_name(s, cpu).lower(), "")
        cpu.r[3] = self.static_str(str(v))

    def ret_arg(self, s, cpu):
        pass                                    # r3 unchanged: display name = the name

    def sl_get_string_of_size(self, s, cpu):
        self.sl_get_string(s, cpu)

    # ------------------------------------------------------------------ server HUD elements (host menus)
    def hud_setup(self, s):
        self.hud_live = []                      # allocation order
        self.hud_strings = [""]                 # G_LocalizedStringIndex table (index 0 = none)
        self.hud_materials = [""]
        if not s.mem.is_mapped(HUD_POOL, 1):
            s.mem.map(HUD_POOL, HUD_STRIDE * HUD_COUNT, "stand-in g_hudelems", "rw")
        s.frame_start_hooks.append(self.hud_tick)
        for c in range(18):                     # g_entities[c].client -> a zeroed stand-in gclient_t
            self.poke(G_ENTITIES + c * ENT_SIZE + ENT_CLIENT, struct.pack(">I", GCLIENT_BASE + c * GCLIENT_SIZE))
        self.cmd_notify = {}
        self.spawned = False
        self.prev_buttons = 0
        s.frame_start_hooks.append(self.host_tick)

    def hud_tick(self, s):
        self.poke(LEVEL_TIME, struct.pack(">I", (s.clock_us // 1000) & M32))

    def hudelem_alloc(self, s, cpu):
        for i in range(HUD_COUNT):
            a = HUD_POOL + i * HUD_STRIDE
            if a not in self.hud_live:
                s.mem.write(a, bytes(HUD_STRIDE))
                self.hud_live.append(a)
                cpu.r[3] = a
                return
        s.warn_once("HudElem_Alloc: stand-in pool full")
        cpu.r[3] = 0

    def hudelem_free(self, s, cpu):
        a = cpu.r[3] & M32
        if a in self.hud_live:
            self.hud_live.remove(a)
            s.mem.w32(a, 0)
        cpu.r[3] = 0

    def _index(self, table, s, cpu):
        a = cpu.r[3] & M32
        text = s.mem.cstr(a, 512) if a else ""
        if text not in table:
            table.append(text)
        cpu.r[3] = table.index(text)

    def localized_string_index(self, s, cpu):
        self._index(self.hud_strings, s, cpu)

    def material_index(self, s, cpu):
        self._index(self.hud_materials, s, cpu)

    # ------------------------------------------------------------------ script notifies (host menus)
    def sl_id(self, text):
        tab = getattr(self, "_sl", None)
        if tab is None:
            tab = self._sl = {}
        return tab.setdefault(text, 0x100 + len(tab))

    def sl_convert_to_string(self, s, cpu):
        sid = cpu.r[3] & M32
        strs = getattr(self, "_sl_str", None)
        if strs is None:
            strs = self._sl_str = {}
        text = next((t for t, i in getattr(self, "_sl", {}).items() if i == sid), "")
        if text not in strs:
            a = s.game_heap.alloc(len(text) + 1)
            s.mem.write(a, text.encode("latin1", "replace") + b"\0")
            strs[text] = a
        cpu.r[3] = strs[text]

    def scr_get_self(self, s, cpu):
        o = cpu.r[3] & M32
        cpu.r[3] = o - OWNER_BASE if OWNER_BASE <= o < OWNER_BASE + 64 else 0x7FF

    def notify_on_player_command(self, s, cpu):
        cmd = s.mem.cstr(cpu.r[4] & M32, 64) if cpu.r[4] & M32 else ""
        name = s.mem.cstr(cpu.r[5] & M32, 64) if cpu.r[5] & M32 else ""
        if name not in self.cmd_notify:
            s.log_line(f"notifyOnPlayerCommand {cmd!r} -> {name!r} (ent {cpu.r[3] & M32:#x})")
        self.cmd_notify[name] = cmd
        cpu.r[3] = 0

    def is_client_host(self, s, cpu):
        """The previewing player (client 0) is the host (dvar party_host)."""
        cpu.r[3] = 1 if (cpu.r[4] & M32) == 0 and self.p.dvars.get("party_host", True) else 0

    def dvar_set_string(self, s, cpu):
        n = s.mem.cstr(cpu.r[3] & M32, 64) if cpu.r[3] & M32 else ""
        v = s.mem.cstr(cpu.r[4] & M32, 128) if cpu.r[4] & M32 else ""
        s.log_line(f"dvar set {n} {v!r}")
        cpu.r[3] = 0

    def client_name(self, s, cpu):
        cpu.r[3] = self.static_str(str(self.p.dvars.get("name", "GugaView")))

    def notify(self, s, name, client=0):
        try:
            s.guest_call(VM_NOTIFY, 0, (OWNER_BASE + client, self.sl_id(name), 0))
        except Exception as e:  # noqa: BLE001
            s.warn_once(f"notify {name}: {e}")

    def host_tick(self, s):
        """The host (server-side) menu reacts to script notifies only: first the player's "begin" and
        "spawned_player", then one notify per newly pressed button the menu registered with
        notifyOnPlayerCommand (what the server sends when the client runs "+actionslot 3" etc.)."""
        if VM_NOTIFY not in s.detours:
            return
        if not self.spawned:
            self.spawned = True
            self.notify(s, "begin")
            self.notify(s, "spawned_player")
            return
        from ..model import Button
        b = int(s.pad.buttons) if s.pad is not None else 0
        pressed = b & ~self.prev_buttons
        self.prev_buttons = b
        for flag, name in PAD_NOTIFY:
            if pressed & int(getattr(Button, flag)) and name in self.cmd_notify:
                self.notify(s, name)


class MW2TU9(X360Profile):
    def install(self, s):
        e = self.eng = MW2Engine(self)
        e.setup(s)
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_TEXTWIDTH] = e.text_width
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[CG_GAMEMESSAGE] = e.game_message
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[DVAR_GETBOOL] = e.dvar_get_bool
        h[DVAR_GETINT] = e.dvar_get_int
        h[DVAR_GETSTRING] = e.dvar_get_string
        h[SL_GETSTRINGOFSIZE] = e.sl_get_string_of_size
        h[VA] = e.va
        h[UI_GETMAPDISPLAYNAME] = e.ret_arg
        h[UI_GETGAMETYPEDISPLAYNAME] = e.ret_arg
        h[SV_GAMESENDSERVERCOMMAND] = e.send_server_command
        e.hud_setup(s)
        h[HUDELEM_ALLOC] = e.hudelem_alloc
        h[HUDELEM_FREE] = e.hudelem_free
        h[G_LOCALIZEDSTRINGINDEX] = e.localized_string_index
        h[G_MATERIALINDEX] = e.material_index
        h[SL_CONVERTTOSTRING] = e.sl_convert_to_string
        h[SCR_GETSELF] = e.scr_get_self
        h[NOTIFY_ON_PLAYER_COMMAND] = e.notify_on_player_command
        h[IS_CLIENT_HOST] = e.is_client_host
        h[DVAR_SET_STRING] = e.dvar_set_string
        h[CLIENT_NAME] = e.client_name


PROFILE = MW2TU9(
    key="mw2_tu9",
    title="Call of Duty: Modern Warfare 2 (Xbox 360, MP TU9)",
    title_id="41560817",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x02000000,
    text_range=(0x82000000, 0x82500000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("game XamInputGetState 0x823B64C4", XAMINPUTGETSTATE, args=(0, 0, "PAD"), when="hooked",
                     kind="pad"),
        FrameCall360("frame hook 0x82285C98", FRAME_HOOK, args=(0, 0), when="hooked", kind="render"),
        FrameCall360("render hook 0x82351748", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC},
    dvars=DVARS,
    xasset_material=(5,),
    xasset_font=(0x16,),
    update_name="TU9",
)
