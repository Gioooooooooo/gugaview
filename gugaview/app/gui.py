"""GugaView window (pygame): live view, PS3/Xbox 360 pad input, stepping, inspector, auto-reload.

Keys (defaults, remappable in gugaview.json "keymap"):
  arrows = d-pad, Enter/Space = Cross, Backspace/Esc = Circle, X = Square, V = Triangle,
  Q/E = L1/R1, 1/3 = L2/R2, Z/C = L3/R3, Tab = Select, S = Start
  F1 help  F2 run/pause  F3 step 1  F4 step 10  F5 record  F6 replay  F7 save recording  F8 load recording
  F9 reload  F12 screenshot  Ctrl+O open  Ctrl+C copy frame JSON  Ctrl+S save frame JSON  +/- speed
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import traceback

from ..model import Button, BUTTON_NAMES, Frame, PadState
from .config import Config, load_config
from .runtime import Controller, menu_hints, to_plain

VIEW_W, VIEW_H = 1280, 720
PANEL_W = 470
BAR_H = 26
TABS = ["Draws", "Boot", "Log", "Checks", "Help"]
C_BG, C_PANEL, C_TEXT, C_DIM, C_ACC, C_SEL, C_ERR = (12, 14, 18), (22, 25, 31), (220, 224, 230), (130, 138, 150), \
    (70, 230, 130), (60, 70, 95), (240, 80, 80)

HELP = __doc__.strip().splitlines()


# ---- worker ------------------------------------------------------------------------------------------------
class Worker(threading.Thread):
    """Runs the emulator and the rasteriser off the UI thread."""

    def __init__(self, config: Config):
        super().__init__(daemon=True)
        self.ctl = Controller(config)
        self.cfg = config
        self.cmds = queue.Queue()
        self.lock = threading.Lock()
        self.pad = Button.NONE                 # live input from UI
        self.running = True
        self.fps = config.fps
        self.frame: Frame = None
        self.image = None                      # (bytes, (w, h))
        self.frame_count = 0
        self.status = "no file loaded"
        self.logs = []
        self.recording = None                  # list of buttons per frame while recording
        self.replay = None                     # list being replayed
        self.replay_pos = 0
        self.mtime = None
        self.stop_flag = False
        self.busy = False
        from ..render.raster import Renderer
        self.renderer = Renderer(scale=1.0, supersample=config.supersample, background=config.background)

    def post(self, *cmd):
        self.cmds.put(cmd)

    def _load(self, path, game, fake):
        self.busy = True
        self.status = f"booting {os.path.basename(path or 'fake')} ..."
        try:
            self.ctl.load(path, game=game, fake=fake)
            self.status = self.ctl.error or f"loaded {os.path.basename(path) if path else 'fake session'}"
            self.mtime = self._mt(path)
            self.logs += [str(x) for x in (getattr(self.ctl.session, "log", []) or [])][-300:]
        except Exception as e:
            self.status = f"load failed: {e}"
            self.logs.append(traceback.format_exc())
        self.busy = False
        self._produce()

    @staticmethod
    def _mt(path):
        try:
            return os.path.getmtime(path) if path and os.path.exists(path) else None
        except OSError:
            return None

    def _produce(self, n=1):
        if not self.ctl.session:
            return
        for _ in range(n):
            if self.replay is not None:
                if self.replay_pos < len(self.replay):
                    b = Button(self.replay[self.replay_pos])
                    self.replay_pos += 1
                else:
                    self.replay, b = None, self.pad
                    self.status = "replay finished"
            else:
                b = self.pad
            f = self.ctl.step(1, b)
            if self.recording is not None:
                self.recording.append(int(b))
            if f.log:
                self.logs += [str(x) for x in f.log]
                self.logs = self.logs[-1000:]
            self.frame_count += 1
        img = self.renderer.render(f)
        with self.lock:
            self.frame = f
            self.image = (img.tobytes(), img.size)
        if f.error:
            self.running = False
            self.status = f"CPU fault - paused: {f.error}"

    def run(self):
        last_poll = 0
        while not self.stop_flag:
            try:
                cmd = self.cmds.get(timeout=0.001 if self.running else 0.05)
            except queue.Empty:
                cmd = None
            if cmd:
                name = cmd[0]
                if name == "load":
                    self._load(*cmd[1:])
                elif name == "reload" and self.ctl.session:
                    self.busy = True
                    self.status = "reloading ..."
                    self.ctl.reload(replay=True)
                    self.status = self.ctl.error or f"reloaded (replayed {len(self.ctl.history)} frames of input)"
                    self.mtime = self._mt(self.ctl.path)
                    self.busy = False
                    self._produce()
                elif name == "step":
                    self._produce(cmd[1])
                elif name == "quit":
                    break
                continue
            now = time.time()
            if now - last_poll > 1.0 and self.ctl.session and not self.ctl.fake:
                last_poll = now
                mt = self._mt(self.ctl.path)
                if mt and self.mtime and mt != self.mtime:
                    time.sleep(0.3)              # let the writer finish
                    self.post("reload")
                    self.mtime = mt
            if self.running and self.ctl.session:
                t0 = time.perf_counter()
                self._produce()
                dt = time.perf_counter() - t0
                target = 1.0 / max(1, self.fps)
                if dt < target:
                    time.sleep(target - dt)


# ---- UI ----------------------------------------------------------------------------------------------------
class App:
    def __init__(self, config: Config, headless=False):
        import pygame
        self.pg = pygame
        if headless:
            os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
            os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
        pygame.init()
        pygame.display.set_caption("GugaView")
        flags = pygame.RESIZABLE
        self.screen = pygame.display.set_mode((1280 + PANEL_W, 720 + BAR_H + 30), flags)
        from ..render.raster import FONT_DIR, FONT_FILES
        fp = os.path.join(FONT_DIR, FONT_FILES["condensed"])
        fm = os.path.join(FONT_DIR, FONT_FILES["mono"])
        self.font = pygame.font.Font(fp, 15)
        self.font_b = pygame.font.Font(os.path.join(FONT_DIR, FONT_FILES["condensed_bold"]), 15)
        self.mono = pygame.font.Font(fm, 12)
        self.cfg = config
        self.worker = Worker(config)
        self.worker.start()
        self.tab = 0
        self.scroll = 0
        self.selected = None
        self.show_help = False
        self.keys_down = set()
        self.joys = {}
        self.checks_cache = (0, [])
        self.view_rect = pygame.Rect(0, 0, 1280, 720)
        self.surface = None
        self.surface_id = None
        self.msg, self.msg_t = "", 0
        self.game = "bo2_119"
        km = {}
        for k, v in config.keymap.items():
            if v in BUTTON_NAMES:
                km[k.lower()] = BUTTON_NAMES[v]
        self.keymap = km
        try:
            pygame.joystick.init()
        except Exception:
            pass

    # -- helpers
    def flash(self, msg):
        self.msg, self.msg_t = msg, time.time()

    def open(self, path, fake=False):
        self.selected = None
        self.worker.post("load", path, self.game, fake)

    def ask_file(self):
        try:
            import tkinter
            from tkinter import filedialog
            root = tkinter.Tk()
            root.withdraw()
            p = filedialog.askopenfilename(title="Open SPRX / PRX / XEX", filetypes=[
                ("Menu plugins", "*.sprx *.prx *.xex *.elf *.self *.bin"), ("PS3 plugins", "*.sprx *.prx *.elf *.self *.bin"),
                ("Xbox 360 plugins", "*.xex"), ("All files", "*.*")])
            root.destroy()
            return p or None
        except Exception as e:
            self.flash(f"file dialog unavailable: {e}")
            return None

    def out_dir(self):
        d = os.path.join(os.path.dirname(os.path.abspath(self.worker.ctl.path)) if self.worker.ctl.path
                         else os.getcwd(), "gugaview_out")
        os.makedirs(d, exist_ok=True)
        return d

    def copy_text(self, text):
        try:
            import tkinter
            r = tkinter.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
            r.destroy()
            return True
        except Exception:
            return False

    def pad_from_inputs(self):
        b = Button.NONE
        mods = self.pg.key.get_mods()
        if not (mods & (self.pg.KMOD_CTRL | self.pg.KMOD_ALT)):
            for k in self.keys_down:
                b |= self.keymap.get(k, Button.NONE)
        for j in self.joys.values():
            b |= joystick_buttons(self.pg, j)
        return b

    # -- layout
    def layout(self):
        W, H = self.screen.get_size()
        vw, vh = max(320, W - PANEL_W), max(180, H - BAR_H)
        scale = min(vw / VIEW_W, vh / VIEW_H)
        rw, rh = int(VIEW_W * scale), int(VIEW_H * scale)
        self.view_rect = self.pg.Rect((vw - rw) // 2, (vh - rh) // 2, rw, rh)
        self.panel_rect = self.pg.Rect(vw, 0, W - vw, H - BAR_H)
        self.bar_rect = self.pg.Rect(0, H - BAR_H, W, BAR_H)
        self.vscale = scale

    def to_game(self, pos):
        return ((pos[0] - self.view_rect.x) / self.vscale, (pos[1] - self.view_rect.y) / self.vscale)

    # -- drawing
    def draw(self):
        pg = self.pg
        self.layout()
        self.screen.fill(C_BG)
        with self.worker.lock:
            img, frame = self.worker.image, self.worker.frame
        if img and id(img) != self.surface_id:
            self.surface = pg.image.frombuffer(img[0], img[1], "RGB")
            self.surface_id = id(img)
        if self.surface:
            s = pg.transform.smoothscale(self.surface, self.view_rect.size) if self.view_rect.size != self.surface.get_size() \
                else self.surface
            self.screen.blit(s, self.view_rect)
        else:
            t = self.font_b.render("Open a .sprx / .prx / .xex (Ctrl+O or drag and drop)", True, C_DIM)
            self.screen.blit(t, t.get_rect(center=self.view_rect.center))
        if frame is not None and self.selected is not None:
            self.draw_highlight(frame)
        self.draw_panel(frame)
        self.draw_bar(frame)
        if self.show_help:
            self.draw_help()
        pg.display.flip()

    def draw_highlight(self, frame):
        from ..render.raster import cmd_rect
        for d in frame.draws:
            if d.seq == self.selected:
                x, y, w, h = cmd_rect(d)
                try:
                    r = self.pg.Rect(self.view_rect.x + x * self.vscale - 2, self.view_rect.y + y * self.vscale - 2,
                                     max(4, w * self.vscale + 4), max(4, h * self.vscale + 4))
                    self.pg.draw.rect(self.screen, (255, 0, 255), r, 2)
                except (ValueError, OverflowError, TypeError):
                    pass
                break

    def text(self, s, x, y, col=C_TEXT, font=None, maxw=None):
        font = font or self.font
        s = str(s)
        if maxw:
            while s and font.size(s)[0] > maxw:
                s = s[:-2]
        surf = font.render(s, True, col)
        self.screen.blit(surf, (x, y))
        return surf.get_width()

    def draw_panel(self, frame):
        pg = self.pg
        p = self.panel_rect
        pg.draw.rect(self.screen, C_PANEL, p)
        x = p.x + 6
        self.tab_rects = []
        for i, name in enumerate(TABS):
            w = self.font_b.size(name)[0] + 16
            r = pg.Rect(x, p.y + 4, w, 24)
            pg.draw.rect(self.screen, C_SEL if i == self.tab else (32, 36, 44), r, border_radius=4)
            self.text(name, r.x + 8, r.y + 3, C_ACC if i == self.tab else C_TEXT, self.font_b)
            self.tab_rects.append(r)
            x += w + 4
        body = pg.Rect(p.x + 6, p.y + 34, p.w - 12, p.h - 40)
        self.body_rect = body
        name = TABS[self.tab]
        if name == "Draws":
            self.draw_draws(frame, body)
        else:
            lines = self.tab_lines(name, frame)
            lh = 15
            start = max(0, min(self.scroll, max(0, len(lines) - body.h // lh)))
            for i, ln in enumerate(lines[start:start + body.h // lh]):
                col = C_ERR if ln.startswith(("ERROR", "error")) else C_TEXT
                self.text(ln, body.x, body.y + i * lh, col, self.mono, body.w)

    def tab_lines(self, name, frame):
        ctl = self.worker.ctl
        if name == "Boot":
            data = {"file": ctl.path, "fake": ctl.fake, "status": self.worker.status, "menu": menu_hints(ctl.session)
                    if ctl.session else "", "boot": to_plain(ctl.boot_report),
                    "hooks": to_plain(getattr(ctl.session, "hooks", [])) if ctl.session else [],
                    "unhandled": to_plain(getattr(ctl.session, "unhandled", [])) if ctl.session else []}
            return json.dumps(data, indent=1, default=str).splitlines()
        if name == "Log":
            return self.worker.logs[-2000:] or ["(no log output)"]
        if name == "Checks":
            if frame is None:
                return ["(no frame)"]
            if time.time() - self.checks_cache[0] > 0.5:
                from ..render.checks import check_frame, check_sequence, check_session
                f = check_frame(frame) + check_sequence(list(ctl.frames_tail)) + check_session(ctl.session)
                self.checks_cache = (time.time(), [str(x) for x in f] or ["no findings"])
            return self.checks_cache[1]
        return HELP

    def draw_draws(self, frame, body):
        pg = self.pg
        self.row_hits = []
        if frame is None:
            self.text("(no frame)", body.x, body.y, C_DIM)
            return
        from ..render.raster import strip_codes
        detail_h = 150
        lst = pg.Rect(body.x, body.y, body.w, body.h - detail_h)
        lh = 17
        n = lst.h // lh
        draws = frame.draws
        self.scroll = max(0, min(self.scroll, max(0, len(draws) - n)))
        for i, d in enumerate(draws[self.scroll:self.scroll + n]):
            y = lst.y + i * lh
            r = pg.Rect(lst.x, y, lst.w, lh)
            if d.seq == self.selected:
                pg.draw.rect(self.screen, C_SEL, r)
            sw = pg.Rect(lst.x + 2, y + 3, 11, 11)
            col = tuple(max(0, min(255, int(c * 255))) for c in d.color[:3])
            pg.draw.rect(self.screen, col, sw)
            what = repr(strip_codes(d.text)) if d.kind == "text" else (d.material or "white")
            self.text(f"{d.seq:4} {d.kind[:4]:4} {d.x:6.0f},{d.y:4.0f} {d.w:5.0f}x{d.h:<4.0f} {what}",
                      lst.x + 18, y + 1, C_TEXT, self.mono, lst.w - 20)
            self.row_hits.append((r, d.seq))
        dy = lst.bottom + 4
        pg.draw.line(self.screen, (50, 55, 65), (body.x, dy - 2), (body.right, dy - 2))
        sel = next((d for d in draws if d.seq == self.selected), None)
        if sel is None:
            self.text(f"{len(draws)} draws - click a row or the view to select", body.x, dy, C_DIM, self.mono)
            return
        lines = [f"seq {sel.seq}  kind {sel.kind}  caller {sel.caller:#x} {sel.caller_sym or ''}",
                 f"x {sel.x:.2f}  y {sel.y:.2f}  w {sel.w:.2f}  h {sel.h:.2f}  rot {sel.rot:.1f}",
                 "rgba " + ", ".join(f"{c:.3f}" for c in sel.color)]
        if sel.kind == "text":
            lines += [f"text {sel.text!r}", f"font {sel.font} px {sel.font_px}  scale {sel.scale_x:.3f}x{sel.scale_y:.3f}"
                      f"  style {sel.style}  max {sel.max_chars}"]
        else:
            lines += [f"material {sel.material}  st {tuple(round(v, 3) for v in sel.st)}"]
        for i, ln in enumerate(lines):
            self.text(ln, body.x, dy + i * 15, C_TEXT, self.mono, body.w)

    def draw_bar(self, frame):
        pg = self.pg
        pg.draw.rect(self.screen, (8, 9, 12), self.bar_rect)
        w = self.worker
        b = self.pad_from_inputs() if w.replay is None else Button.NONE
        names = [n for n, v in BUTTON_NAMES.items() if b & v]
        bits = []
        if frame is not None:
            bits.append(f"frame {frame.index}  t {frame.time_ms / 1000:.2f}s  {frame.instructions / 1000:.0f}k instr  "
                        f"{frame.wall_ms:.0f} ms  {len(frame.draws)} draws")
        bits.append(("RUN" if w.running else "PAUSED") + f" {w.fps}fps")
        if w.recording is not None:
            bits.append(f"REC {len(w.recording)}")
        if w.replay is not None:
            bits.append(f"REPLAY {w.replay_pos}/{len(w.replay)}")
        if names:
            bits.append("pad: " + "+".join(names))
        hint = menu_hints(w.ctl.session) if w.ctl.session else ""
        if hint:
            bits.append(hint)
        msg = self.msg if time.time() - self.msg_t < 4 else w.status
        bits.append(msg)
        self.text("   |   ".join(bits), 8, self.bar_rect.y + 5, C_ERR if "fault" in msg.lower() else C_TEXT,
                  self.font, self.bar_rect.w - 16)

    def draw_help(self):
        pg = self.pg
        r = self.view_rect.inflate(-80, -80)
        s = pg.Surface(r.size, pg.SRCALPHA)
        s.fill((0, 0, 0, 215))
        self.screen.blit(s, r)
        for i, ln in enumerate(HELP):
            self.text(ln, r.x + 20, r.y + 20 + i * 20, C_TEXT, self.font)

    # -- events
    def handle(self, e):
        pg = self.pg
        w = self.worker
        if e.type == pg.QUIT:
            return False
        if e.type == pg.DROPFILE:
            self.open(e.file)
        elif e.type == pg.JOYDEVICEADDED:
            j = pg.joystick.Joystick(e.device_index)
            self.joys[j.get_instance_id()] = j
            self.flash(f"controller connected: {j.get_name()}")
        elif e.type == pg.JOYDEVICEREMOVED:
            self.joys.pop(e.instance_id, None)
        elif e.type == pg.KEYDOWN:
            mods = pg.key.get_mods()
            ctrl = mods & pg.KMOD_CTRL
            k = e.key
            if ctrl and k == pg.K_o:
                p = self.ask_file()
                if p:
                    self.open(p)
            elif ctrl and k == pg.K_c and w.frame is not None:
                txt = json.dumps(w.frame.to_json(), indent=1)
                self.flash("frame JSON copied" if self.copy_text(txt) else "clipboard unavailable - use Ctrl+S")
            elif ctrl and k == pg.K_s and w.frame is not None:
                p = os.path.join(self.out_dir(), f"frame_{w.frame.index:05d}.json")
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump(w.frame.to_json(), fh, indent=1)
                self.flash(f"saved {p}")
            elif k == pg.K_F1:
                self.show_help = not self.show_help
            elif k == pg.K_F2:
                w.running = not w.running
            elif k == pg.K_F3:
                w.running = False
                w.post("step", 1)
            elif k == pg.K_F4:
                w.running = False
                w.post("step", 10)
            elif k == pg.K_F5:
                if w.recording is None:
                    w.recording = []
                    self.flash("recording input")
                else:
                    self.flash(f"recorded {len(w.recording)} frames (F7 to save, F6 to replay)")
                    self.last_recording, w.recording = w.recording, None
            elif k == pg.K_F6:
                rec = getattr(self, "last_recording", None)
                if rec:
                    w.replay, w.replay_pos = list(rec), 0
                    self.flash("replaying")
            elif k == pg.K_F7:
                rec = getattr(self, "last_recording", None)
                if rec:
                    p = os.path.join(self.out_dir(), time.strftime("input_%Y%m%d_%H%M%S.gvinput.json"))
                    with open(p, "w") as fh:
                        json.dump({"frames": rec}, fh)
                    self.flash(f"saved {p}")
            elif k == pg.K_F8:
                p = self.ask_file()
                if p:
                    try:
                        self.last_recording = json.load(open(p))["frames"]
                        self.flash(f"loaded {len(self.last_recording)} frames of input (F6 to replay)")
                    except Exception as ex:
                        self.flash(f"bad input file: {ex}")
            elif k == pg.K_F9:
                w.post("reload")
            elif k == pg.K_F12:
                with w.lock:
                    img = w.image
                if img:
                    from PIL import Image
                    p = os.path.join(self.out_dir(), time.strftime("shot_%Y%m%d_%H%M%S.png"))
                    Image.frombytes("RGB", img[1], img[0]).save(p)
                    self.flash(f"screenshot {p}")
            elif k in (pg.K_PLUS, pg.K_EQUALS, pg.K_KP_PLUS):
                w.fps = min(240, w.fps + 10)
            elif k in (pg.K_MINUS, pg.K_KP_MINUS):
                w.fps = max(1, w.fps - 10)
            elif k == pg.K_PAGEDOWN:
                self.scroll += 20
            elif k == pg.K_PAGEUP:
                self.scroll = max(0, self.scroll - 20)
            else:
                self.keys_down.add(pg.key.name(k).lower())
        elif e.type == pg.KEYUP:
            self.keys_down.discard(pg.key.name(e.key).lower())
        elif e.type == pg.MOUSEWHEEL:
            self.scroll = max(0, self.scroll - e.y * 3)
        elif e.type == pg.MOUSEBUTTONDOWN and e.button == 1:
            for i, r in enumerate(getattr(self, "tab_rects", [])):
                if r.collidepoint(e.pos):
                    self.tab, self.scroll = i, 0
                    return True
            for r, seq in getattr(self, "row_hits", []):
                if r.collidepoint(e.pos):
                    self.selected = seq
                    return True
            if self.view_rect.collidepoint(e.pos) and w.frame is not None:
                self.selected = pick_draw(w.frame, *self.to_game(e.pos))
                if self.selected is not None:
                    self.tab = 0
                    idx = next((i for i, d in enumerate(w.frame.draws) if d.seq == self.selected), 0)
                    self.scroll = max(0, idx - 10)
        elif e.type == pg.VIDEORESIZE:
            pass
        return True

    def loop(self, max_ticks=None, screenshot=None):
        pg = self.pg
        clock = pg.time.Clock()
        ticks = 0
        ok = True
        while ok:
            for e in pg.event.get():
                ok = self.handle(e) and ok
            self.worker.pad = self.pad_from_inputs()
            self.draw()
            clock.tick(60)
            ticks += 1
            if max_ticks and ticks >= max_ticks:
                break
        if screenshot:
            pg.image.save(self.screen, screenshot)
        self.worker.stop_flag = True
        self.worker.post("quit")
        pg.quit()
        return 0


def pick_draw(frame, gx, gy):
    """Topmost draw under a game-space point; skips near-full-screen backdrops if something else is there."""
    from ..render.raster import cmd_rect
    hits = []
    for d in reversed(frame.draws):
        if d.color[3] <= 0.01:
            continue
        x, y, w, h = cmd_rect(d)
        if x <= gx <= x + w and y <= gy <= y + h:
            hits.append((w * h, d.seq))
    if not hits:
        return None
    small = [s for a, s in hits if a < 1280 * 720 * 0.5]
    return small[0] if small else hits[0][1]


DS_NAMES = ("ps3", "ps4", "ps5", "dualshock", "dualsense", "wireless controller", "sony")


def joystick_buttons(pg, j) -> Button:
    """Map a pygame joystick to PS3 buttons (DualShock layout by name, else XInput/Xbox layout)."""
    b = Button.NONE
    try:
        name = j.get_name().lower()
        nb = j.get_numbuttons()
        pressed = lambda i: i < nb and j.get_button(i)
        if any(n in name for n in DS_NAMES):
            order = [Button.CROSS, Button.CIRCLE, Button.SQUARE, Button.TRIANGLE, Button.SELECT, Button.NONE,
                     Button.START, Button.L3, Button.R3, Button.L1, Button.R1, Button.UP, Button.DOWN, Button.LEFT,
                     Button.RIGHT]
            trig = (4, 5)
        else:
            order = [Button.CROSS, Button.CIRCLE, Button.SQUARE, Button.TRIANGLE, Button.L1, Button.R1, Button.SELECT,
                     Button.START, Button.L3, Button.R3]
            trig = (2, 5)
        for i, btn in enumerate(order):
            if pressed(i):
                b |= btn
        if j.get_numhats():
            hx, hy = j.get_hat(0)
            b |= (Button.LEFT if hx < 0 else Button.RIGHT if hx > 0 else Button.NONE)
            b |= (Button.UP if hy > 0 else Button.DOWN if hy < 0 else Button.NONE)
        na = j.get_numaxes()
        if na > max(trig):
            if j.get_axis(trig[0]) > 0.3:
                b |= Button.L2
            if j.get_axis(trig[1]) > 0.3:
                b |= Button.R2
    except Exception:
        pass
    return b


def run_gui(path=None, game="bo2_119", fake=False, config: Config = None, headless=False, max_ticks=None,
            screenshot=None):
    config = config or load_config()
    app = App(config, headless=headless)
    app.game = game
    if path or fake:
        app.open(path, fake=fake)
    return app.loop(max_ticks=max_ticks, screenshot=screenshot)


def main():
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    return run_gui(args[0] if args else None, fake="--fake" in sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
