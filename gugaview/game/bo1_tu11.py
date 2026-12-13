"""Call of Duty: Black Ops (BO1), Xbox 360 multiplayer (default_mp.xex), title update 11. Title id 41560855.

No game executable is used: everything below is the stand-in engine. The addresses are the Zhiva menus' own call
targets (both menus fill a table of TU11 game addresses at boot; Zhiva BO1Host's is at menu 0x900506DC..0x90050714),
named from their argument patterns at the call sites:

  Zhiva BO1 (BO1.xex): client-side, draws with the renderer from its detour of 0x82234B00 every frame
  R_AddCmdDrawText          0x8263EF00  (text, maxChars, font, x, y, xScale, yScale, rot, color@slot8, style@slot9)
  R_AddCmdDrawStretchPic    0x8263EA68  (x, y, w, h, s0, t0, s1, t1, color@slot8, material@slot9)
  R_TextWidth               0x8263D378  (text, maxChars, font)
  DB_FindXAssetHeader       0x82286370  (type, name, ...): 6 = material, 0x15 = font
  CG_DrawRotatedPicPhysical 0x821B86A8, CG_GameMessage 0x821CD128, Cbuf_AddText 0x8233E8D8, va 0x823EECA0,
  SL_GetString 0x824612D0, SV_GameSendServerCommand 0x82364E18,
  Dvar_GetBool / GetInt / GetString / SetFromStringByName 0x823E28F8 / 0x823E2980 / 0x823E2E18 / 0x823E5380
  game data read every frame (pointer variables -> zeroed blocks): cg 0x82964EA0, cgs 0x82964E64,
  centities 0x8296808C, clientActive 0x829D9728, vidConfig 0x83911158

  Zhiva BO1 Host (BO1Host.xex): a GSC menu. The C++ part carries the whole menu as GSC source (menu 0x90036060,
  "maps/mp/mod/main.gsc") and hands it to the game's script system through 5 detours:
  Scr_LoadScript            0x8245C230  (inst, file) detoured: when the game loads the map script "maps/mp/<mapname>"
                                        (mapname != "frontend") the menu builds a RawFile for its source, links it
                                        (DB_LinkXAssetEntry), loads "maps/mp/mod/main" and stores the handle of "init"
  Scr_GetFunctionHandle     0x8245BC48  (inst, file, func)
  DB_LinkXAssetEntry        0x82282C18  (XAssetEntry{type 0x26 rawfile, RawFile*{name, len, buffer}}, override)
  Dvar_FindVar("mapname")   0x8235A440 + 0x823E2768 (dvar_t*, current string at +0x18)
  0x822FF420 (detoured)     after the original runs: Scr_ExecThread 0x82471000 (inst, handle, 0) then
                            Scr_FreeThread 0x8246B050 -> the menu's init() runs in the game's script VM
  Scr_GetFunction 0x822FE300 (detoured: adds the native builtin "setmemory"), 0x8245D5A0 (detoured: serves
  "maps/mp/mod/*" source buffers), 0x824662F0 (detoured: restores per-instance compiler state the menu saved).
  The stand-in plays the game's side: it calls the menu's Scr_LoadScript hook for "maps/mp/mp_nuked", then its
  0x822FF420 hook; the HLE above "compiles" the linked rawfile with GugaView's GSC interpreter (bo1_gsc.py) and
  runs init(); a host player connects and spawns, pad buttons become the GSC button queries (LT ads, RT attack,
  RS melee, X use, RB frag, LB smoke, A jump), and the script's hud elements are drawn every frame.
"""
import struct

from .bo2_119 import FONTS
from .x360_base import Engine360, FrameCall360, X360Profile, M32
from ..model import Button

TITLE_ID = 0x41560855
SCREEN = (1280, 720)

R_ADDCMD_DRAWTEXT = 0x8263EF00
R_ADDCMD_DRAWSTRETCHPIC = 0x8263EA68
R_TEXTWIDTH = 0x8263D378
DB_FINDXASSETHEADER = 0x82286370
DVAR_GETBOOL = 0x823E28F8
DVAR_GETINT = 0x823E2980
DVAR_GETSTRING = 0x823E2E18
DVAR_SETFROMSTRINGBYNAME = 0x823E5380
CG_GAMEMESSAGE = 0x821CD128
CG_DRAWROTATEDPICPHYSICAL = 0x821B86A8
SV_GAMESENDSERVERCOMMAND = 0x82364E18
CBUF_ADDTEXT = 0x8233E8D8
VA = 0x823EECA0
SL_GETSTRING = 0x824612D0
RENDER_HOOK = 0x82234B00          # menu draw hook
CG_HOOK = 0x823AFA98              # ESP / in-game hook (cg)
CGS_PTR = 0x82964E64
CG_PTR = 0x82964EA0
CENTITY_PTR = 0x8296808C
CLIENTACTIVE_PTR = 0x829D9728
VIDCONFIG = 0x83911158
STATE_BASE, STATE_SIZE = 0x43000000, 0x00800000

# script system (GSC menus)
SCR_LOADSCRIPT = 0x8245C230              # detoured by the host menu: not HLE'd, the stand-in calls the menu's hook
SCR_GETFUNCTIONHANDLE = 0x8245BC48
SCR_EXECTHREAD = 0x82471000
SCR_FREETHREAD = 0x8246B050
SCR_LEVEL_HOOK = 0x822FF420              # detoured: the menu starts its init thread after it
DB_LINKXASSETENTRY = 0x82286370 if False else 0x82282C18
DVAR_FINDVAR_MAPNAME = 0x8235A440
DVAR_CHECK = 0x823E2768
ASSET_RAWFILE = 0x26
MAP_SCRIPT = "maps/mp/mp_nuked"

DVARS = {"cl_ingame": True, "g_gametype": "tdm", "ui_mapname": "mp_nuked", "mapname": "mp_nuked",
         "party_maxplayers": 18, "cg_fov": 65.0, "sv_hostname": "GugaView", "name": "GugaView"}

# pad -> GSC button queries (BO1 default layout on the 360)
GSC_BUTTONS = [(Button.L2, "ads"), (Button.R2, "attack"), (Button.R3, "melee"), (Button.SQUARE, "use"),
               (Button.R1, "frag"), (Button.L1, "smoke"), (Button.CROSS, "jump"), (Button.UP, "dpad_up"),
               (Button.DOWN, "dpad_down"), (Button.LEFT, "dpad_left"), (Button.RIGHT, "dpad_right")]


class BO1Engine(Engine360):
    def setup(self, s):
        super().setup(s)
        m = s.mem
        if not m.is_mapped(STATE_BASE, 1):
            m.map(STATE_BASE, STATE_SIZE, "stand-in game state (cg, cgs, centities, clientActive)", "rw")
        cg, cgs, cent, ca = STATE_BASE, STATE_BASE + 0x200000, STATE_BASE + 0x300000, STATE_BASE + 0x400000
        for ptr, block in {CG_PTR: cg, CGS_PTR: cgs, CENTITY_PTR: cent, CLIENTACTIVE_PTR: ca}.items():
            self.poke(ptr, struct.pack(">I", block))
        w, h = s.profile.screen
        m.write(cg + 0x41A08, struct.pack(">II", w, h))
        vid = bytearray(0x30)
        struct.pack_into(">IIII", vid, 0, w, h, w, h)
        struct.pack_into(">II", vid, 0x1C, w, h)
        struct.pack_into(">f", vid, 0x28, w / h)
        self.poke(VIDCONFIG, bytes(vid))
        # script system state (GSC menus)
        self.rawfiles = {}            # name -> source text (DB_LinkXAssetEntry'd by the menu)
        self.handles = [None]         # Scr_GetFunctionHandle -> (file, func)
        self.vm = None
        self.loaded = set()
        self.map_loaded = False
        self.player = None
        self.spawn_at = None
        s.frame_start_hooks.append(self.frame_start)
        s.frame_end_hooks.append(self.draw_gsc)

    def dvar_get_bool(self, s, cpu):
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128).lower() if a else ""
        if name not in self.p.dvars:
            s.log_line(f"dvar {name} not in the profile (0)")
        cpu.r[3] = 1 if self.p.dvars.get(name) else 0

    def _dvar_value(self, s, cpu):
        a = cpu.r[3] & M32
        name = s.mem.cstr(a, 128).lower() if a else ""
        if name not in self.p.dvars:
            s.log_line(f"dvar {name} not in the profile (0)")
        return self.p.dvars.get(name, 0)

    def dvar_get_int(self, s, cpu):
        """Dvar_GetInt(name)."""
        v = self._dvar_value(s, cpu)
        cpu.r[3] = (int(v) if isinstance(v, (int, float, bool)) else 0) & M32

    def dvar_get_string(self, s, cpu):
        """Dvar_GetString(name) -> static string."""
        v = self._dvar_value(s, cpu)
        cpu.r[3] = self.static_str(v if isinstance(v, str) else ("" if v == 0 else str(v)))

    def dvar_set_by_name(self, s, cpu):
        """Dvar_SetFromStringByName(name, value): logged."""
        n, v = cpu.r[3] & M32, cpu.r[4] & M32
        name = s.mem.cstr(n, 128) if n else ""
        val = s.mem.cstr(v, 256) if v else ""
        s.log_line(f"dvar set: {name} = {val}")
        cpu.r[3] = 0

    def dvar_find_mapname(self, s, cpu):
        """0x8235A440(name, 0) -> dvar_t* (the host menu asks for "mapname")."""
        self.dvar_find_var(s, cpu)

    def passthrough(self, s, cpu):
        """0x823E2768(dvar) -> dvar (the menu reads the current string at +0x18 of the result)."""
        cpu.r[3] = cpu.r[3] & M32

    # ------------------------------------------------------------------ script system: the game's half of a GSC menu
    def db_link_xasset_entry(self, s, cpu):
        """DB_LinkXAssetEntry(XAssetEntry* {type, header}, allowOverride): rawfiles are kept for the script loader."""
        e = cpu.r[3] & M32
        t, hdr = s.mem.u32(e), s.mem.u32(e + 4)
        if t == ASSET_RAWFILE and hdr:
            name = s.mem.cstr(s.mem.u32(hdr), 256)
            size, buf = s.mem.s32(hdr + 4), s.mem.u32(hdr + 8)
            text = s.mem.read(buf, max(0, size)).split(b"\0")[0].decode("latin1") if buf and size > 0 else ""
            self.rawfiles[name.lower()] = text
            s.log_line(f"rawfile linked: {name} ({len(text)} bytes)")
        else:
            s.warn_once(f"DB_LinkXAssetEntry asset type {t:#x} ignored")
        cpu.r[3] = e

    def _vm(self, s):
        if self.vm is None:
            from .bo1_gsc import GscVM
            self.vm = GscVM(s, player_name=getattr(s, "player_name", "GugaView"), dvars=self.p.dvars)
        return self.vm

    def scr_get_function_handle(self, s, cpu):
        """Scr_GetFunctionHandle(inst, file, func): "compiles" the rawfile file + ".gsc" with the GSC interpreter."""
        f, fn = cpu.r[4] & M32, cpu.r[5] & M32
        file = s.mem.cstr(f, 256) if f else ""
        func = s.mem.cstr(fn, 128) if fn else ""
        key = file.lower().replace("\\", "/")
        src = self.rawfiles.get(key + ".gsc", self.rawfiles.get(key))
        if src is None:
            s.warn_once(f"Scr_GetFunctionHandle: no script {file} (the stand-in only has the menu's own rawfiles)")
            cpu.r[3] = 0
            return
        vm = self._vm(s)
        if key not in self.loaded:
            self.loaded.add(key)
            try:
                vm.load(file, src)
            except Exception as ex:  # noqa: BLE001
                s.warn(f"GSC {file} does not parse: {ex}")
                cpu.r[3] = 0
                return
        if func.lower() not in {k.lower() for k in vm.funcs}:
            s.warn_once(f"Scr_GetFunctionHandle: {file}::{func} not found")
            cpu.r[3] = 0
            return
        self.handles.append((file, next(k for k in vm.funcs if k.lower() == func.lower())))
        cpu.r[3] = len(self.handles) - 1

    def scr_exec_thread(self, s, cpu):
        """Scr_ExecThread(inst, handle, paramCount): start the function on level in the GSC interpreter."""
        h = cpu.r[4] & M32
        if 0 < h < len(self.handles) and self.vm is not None:
            file, func = self.handles[h]
            s.log_line(f"gsc: level thread {file}::{func}()")
            self.vm.spawn(func, self.vm.level)
            cpu.r[3] = 0x100 + h
        else:
            cpu.r[3] = 0

    def frame_start(self, s):
        """The game's side: load the map scripts once (the menu's Scr_LoadScript hook injects its own), then run
        the script VM, connect / spawn the host and feed it the pad."""
        if not self.map_loaded and SCR_LOADSCRIPT in s.detours:
            self.map_loaded = True
            nm = s.game_heap.alloc(len(MAP_SCRIPT) + 1)
            s.mem.write(nm, MAP_SCRIPT.encode() + b"\0")
            s.guest_call(s.detours[SCR_LOADSCRIPT].target, 0, (0, nm))
            if SCR_LEVEL_HOOK in s.detours:
                s.guest_call(s.detours[SCR_LEVEL_HOOK].target, 0, (0, 0, 0, 0))
        vm = self.vm
        if vm is None:
            return
        now = s.clock_us / 1e6
        b = int(s.pad.buttons)
        vm.pad_state = {name for flag, name in GSC_BUTTONS if b & flag}
        if self.player is None and vm.threads:
            vm.tick(now)
            self.player = vm.connect_player(vm.player_name, host=True)
            self.spawn_at = now + 0.1
        if self.spawn_at is not None and now >= self.spawn_at:
            self.spawn_at = None
            vm.notify(self.player, "spawned_player")
            vm.notify(vm.level, "prematch_over")
            vm.notify(vm.level, "game_started")
        vm.tick(now)

    def draw_gsc(self, s):
        if self.vm is None:
            return
        for cmd in self.vm.draws(s.profile.screen):
            s.add_draw(cmd, 0)


class BO1TU11(X360Profile):
    def install(self, s):
        e = self.eng = BO1Engine(self)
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
        h[CG_GAMEMESSAGE] = e.game_message
        h[CG_DRAWROTATEDPICPHYSICAL] = e.draw_rotated_pic
        h[SV_GAMESENDSERVERCOMMAND] = e.send_server_command
        h[CBUF_ADDTEXT] = e.cbuf_add_text
        h[VA] = e.va
        h[SL_GETSTRING] = e.sl_get_string
        h[DB_LINKXASSETENTRY] = e.db_link_xasset_entry
        h[SCR_GETFUNCTIONHANDLE] = e.scr_get_function_handle
        h[SCR_EXECTHREAD] = e.scr_exec_thread
        h[SCR_FREETHREAD] = e.ret0
        h[DVAR_FINDVAR_MAPNAME] = e.dvar_find_mapname
        h[DVAR_CHECK] = e.passthrough


ZHIVA = {"menu": "Zhiva BO1 (Xbox 360, TU11)", "open": "left", "hold": 3, "close": "left",
         "nav": "up/down scroll, A select, RB/LB tabs", "render_hook": RENDER_HOOK, "boot_virtual_s": 20,
         "notes": "opens with D-pad Left while LT is released; the boot waits on XamGetCurrentTitleId == "
                  "41560855 and checks the game module name default_mp.xex"}
ZHIVA_HOST = {"menu": "Zhiva BO1 Host (Xbox 360, TU11, GSC)", "open": "lt+rs", "hold": 3, "close": "rs",
              "nav": "LT up / RT down, X select, RS back", "boot_virtual_s": 20,
              "notes": "GSC menu run by GugaView's script interpreter: open with Aim (LT) + Melee (RS click) "
                       "(script: rs+lt / l2+r3 in press scripts)"}

PROFILE = BO1TU11(
    key="bo1_tu11",
    title="Call of Duty: Black Ops (Xbox 360, MP TU11)",
    title_id="41560855",
    toc=0,
    title_id_num=TITLE_ID,
    image_base=0x82000000,
    image_size=0x02A00000,
    text_range=(0x82000000, 0x82700000),
    screen=SCREEN,
    frame_calls=[
        FrameCall360("XamInputGetState (game import)", lambda s: s.game_import_thunk("xam.xex", 0x191),
                     args=(0, 0, "PAD"), when="hooked", kind="pad"),
        FrameCall360("render hook 0x82234B00", RENDER_HOOK, args=(0,), when="hooked", kind="render"),
        FrameCall360("cg hook 0x823AFA98", CG_HOOK, args=(0, 0), when="hooked", kind="render"),
    ],
    fonts=FONTS,
    native=[],
    menu_hints={"bo1.exe": ZHIVA, "bo1.xex": ZHIVA, "bo1_h.exe": ZHIVA_HOST, "bo1host.xex": ZHIVA_HOST},
    engine={"R_AddCmdDrawText": R_ADDCMD_DRAWTEXT, "R_AddCmdDrawStretchPic": R_ADDCMD_DRAWSTRETCHPIC,
            "R_TextWidth": R_TEXTWIDTH, "DB_FindXAssetHeader": DB_FINDXASSETHEADER, "Dvar_GetBool": DVAR_GETBOOL,
            "Dvar_GetInt": DVAR_GETINT, "Dvar_GetString": DVAR_GETSTRING,
            "Dvar_SetFromStringByName": DVAR_SETFROMSTRINGBYNAME, "CG_GameMessage": CG_GAMEMESSAGE,
            "CG_DrawRotatedPicPhysical": CG_DRAWROTATEDPICPHYSICAL, "Cbuf_AddText": CBUF_ADDTEXT, "va": VA,
            "SL_GetString": SL_GETSTRING, "SV_GameSendServerCommand": SV_GAMESENDSERVERCOMMAND,
            "Scr_GetFunctionHandle": SCR_GETFUNCTIONHANDLE, "Scr_ExecThread": SCR_EXECTHREAD,
            "Scr_FreeThread": SCR_FREETHREAD, "DB_LinkXAssetEntry": DB_LINKXASSETENTRY},
    dvars=DVARS,
    xasset_material=(6,),
    xasset_font=(0x15,),
    update_name="TU11",
)
