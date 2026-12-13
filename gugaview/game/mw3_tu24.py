"""Call of Duty: Modern Warfare 3, Xbox 360 multiplayer (default_mp.xex), title update 24. Title id 415608CB.
(probing)"""
import struct

from .bo2_119 import FONTS
from .x360_base import Engine360, FrameCall360, X360Profile, M32

TITLE_ID = 0x415608CB
SCREEN = (1280, 720)

R_ADDCMD_DRAWTEXT = 0x8241F9E0
R_ADDCMD_DRAWSTRETCHPIC = 0x82164AF8
R_TEXTWIDTH = 0x82407B00
DB_FINDXASSETHEADER = 0x821EEBF0
CG_DRAWROTATEDPICPHYSICAL = 0x82117668
DVAR_GETBOOL = 0x8232E2C8
DVAR_GETINT = 0x8232E330
DVAR_GETSTRING = 0x8232E488
VA = 0x823365F0
CBUF_ADDTEXT = 0x82287F68
SL_GETSTRING = 0x822513A0
CG_GAMEMESSAGE = 0x82127BF8

DVARS = {
    "cl_ingame": True, "cg_fov": 65, "ui_gametype": "war", "g_gametype": "war", "ui_mapname": "mp_dome",
    "party_maxplayers": 18, "sv_hostname": "GugaView", "party_host": True, "name": "GugaView",
}

MENU_PROCESS_HEAP = {"mw3.exe": (0x90096B20, 0x900DECAC)}     # PE name -> (GetProcessHeap thunk, heap variable)


CG_PTR = 0x8263EE60              # cg_t*  (menu: refdef width/height at +0x6BAB4 / +0x6BAB8)
CENTITY_PTR = 0x826436B8         # centity_t* (0x1EC each)
GAME_PTR_A = 0x8263EE44          # copied by the menu next to cg_t* (not dereferenced in the menu's draw paths)
GAME_PTR_B = 0x82713DC4
VIDCONFIG = 0x836E5AF8           # 0x30 bytes copied every frame: width +0x20, height +0x24
STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000


class MW3Engine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, centities)", "rw")
        w, h = s.profile.screen
        blocks = {CG_PTR: STATE_BASE, CENTITY_PTR: STATE_BASE + 0x200000, GAME_PTR_A: STATE_BASE + 0x300000,
                  GAME_PTR_B: STATE_BASE + 0x400000}
        for ptr, block in blocks.items():
            self.poke(ptr, struct.pack(">I", block))
        m.write(STATE_BASE + 0x6BAB4, struct.pack(">ii", w, h))
        vid = bytearray(0x30)
        struct.pack_into(">IIII", vid, 0, w, h, w, h)
        struct.pack_into(">II", vid, 0x20, w, h)
        struct.pack_into(">f", vid, 0x28, w / h)
        self.poke(VIDCONFIG, bytes(vid))

    def dvar_value(self, s, cpu):
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128).lower() if a else ""
        if name not in self.p.dvars:
            s.warn_once(f"dvar {name} not in the profile (0)")
        return self.p.dvars.get(name, 0)

    def dvar_get_bool(self, s, cpu):
        cpu.r[3] = 1 if self.dvar_value(s, cpu) else 0

    def dvar_get_int(self, s, cpu):
        v = self.dvar_value(s, cpu)
        cpu.r[3] = int(v) & M32 if not isinstance(v, str) else 0

    def dvar_get_string(self, s, cpu):
        v = self.dvar_value(s, cpu)
        cpu.r[3] = self.static_str(v if isinstance(v, str) else str(v))


class MW3TU24(X360Profile):
    def install(self, s):
        e = self.eng = MW3Engine(self)
        e.setup(s)
        h = s.game_hle
        h[R_ADDCMD_DRAWTEXT] = e.draw_text
        h[R_ADDCMD_DRAWSTRETCHPIC] = e.draw_pic
        h[R_TEXTWIDTH] = e.text_width
        h[DB_FINDXASSETHEADER] = e.db_find_xasset_header
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[DVAR_GETBOOL] = e.dvar_get_bool
        h[DVAR_GETINT] = e.dvar_get_int
        h[DVAR_GETSTRING] = e.dvar_get_string
        h[VA] = e.va
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[SL_GETSTRING] = e.sl_get_string
        h[CG_GAMEMESSAGE] = e.game_message
        for name in s._peek_names():
            ph = MENU_PROCESS_HEAP.get((name or "").lower())
            if ph:
                thunk, var = ph

                def get_process_heap(s, cpu, _var=var):
                    cpu.r[3] = s.mem.u32(_var)
                h[thunk] = get_process_heap


PROFILE = MW3TU24(
    key="mw3_tu24",
    title="Call of Duty: Modern Warfare 3 (Xbox 360, MP TU24)",
    title_id="415608CB",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x02000000,
    text_range=(0x82000000, 0x825D0000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={},
    engine={},
    dvars=DVARS,
    xasset_material=(5,),
    xasset_font=(0x16,),
    update_name="TU24",
)
