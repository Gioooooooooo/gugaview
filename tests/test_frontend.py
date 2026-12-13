"""Frontend tests (fake session): raster, checks, CLI, GUI headless, MCP round trip, input scripts.
Run: python -m pytest tests/test_frontend.py  or  python tests/test_frontend.py
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
OUT = os.path.join(ROOT, "out")
os.makedirs(OUT, exist_ok=True)

from gugaview.model import Button, DrawCmd, Frame, PadState  # noqa: E402
from gugaview.app.fake_session import FakeSession  # noqa: E402
from gugaview.app.runtime import parse_script, pad_at, Controller  # noqa: E402
from gugaview.render.raster import render_frame, text_rect, parse_text, glyph_kind  # noqa: E402
from gugaview.render.checks import check_frame, check_sequence  # noqa: E402


def _frames(n=12, pad=None):
    s = FakeSession()
    s.boot()
    return [s.frame(pad or PadState()) for _ in range(n)]


def test_render_fake_menu():
    f = _frames()[-1]
    img = render_frame(f, os.path.join(OUT, "fake_menu.png"), caption="FakeSession replay")
    assert img.size == (1280, 720)
    # the menu area is not just background
    crop = img.crop((430, 200, 850, 520)).convert("L")
    assert len(set(crop.tobytes())) > 20
    assert "GUGA" in f.texts() and "gugahacks.xyz" in f.texts()


def test_render_scale_and_bg():
    f = _frames(3)[-1]
    assert render_frame(f, scale=0.5, background="checker").size == (640, 360)


def test_text_codes_and_glyphs():
    parts = parse_text("^1red ^BPS3ButtonX^ ^7white", (1, 1, 1))
    assert [p[0] for p in parts if p[1].strip()] == ["text", "glyph", "text"] and parts[1][1] == "cross"
    assert parts[-1][2] == (1.0, 1.0, 1.0) and parts[0][2][1] < 0.5
    assert glyph_kind("PS3ButtonCircle") == "circle" and glyph_kind("BUTTON_LUI_DPAD_D") == "down"
    x, y, w, h = text_rect(DrawCmd("text", 100, 200, text="Hello", font_px=24, scale_x=1, scale_y=1))
    assert 40 < w < 90 and y < 200 < y + h


def test_checks_find_problems():
    f = Frame(0, 0, draws=[
        DrawCmd("rect", 2000, 10, 10, 10, seq=0),
        DrawCmd("rect", float("nan"), 10, 10, 10, seq=1),
        DrawCmd("text", 100, 100, text="Overlap A", font_px=24, seq=2),
        DrawCmd("text", 102, 101, text="Overlap B", font_px=24, seq=3),
    ])
    codes = {x.code for x in check_frame(f)}
    assert {"offscreen", "nan", "text-overlap"} <= codes
    clean = _frames(30)
    assert not [x for x in check_frame(clean[-1]) if x.severity == "error"]
    assert not check_sequence(clean)


def test_flicker_detection():
    base = [DrawCmd("rect", 10, 10, 50, 50, seq=0)]
    frames = [Frame(i, 0, draws=list(base)) for i in range(30)]
    frames[25].draws = base + [DrawCmd("rect", 600, 300, 40, 40, seq=1)]
    assert any(x.code == "flicker" for x in check_sequence(frames))


def test_input_script():
    ev = parse_script("l1+r3@5,down@20-24,cross@30")
    assert pad_at(ev, 5).buttons == Button.L1 | Button.R3
    assert pad_at(ev, 8).buttons == Button.NONE
    assert pad_at(ev, 24).buttons == Button.DOWN and pad_at(ev, 25).buttons == Button.NONE
    assert pad_at(ev, 31).buttons == Button.CROSS


def test_fake_navigation():
    c = Controller()
    c.load(None, fake=True)
    c.step(5)
    sel0 = c.session.sel
    c.press("down")
    assert c.session.sel == sel0 + 1
    c.press("circle")
    assert not c.session.menu_open
    c.press("l1+r3")
    assert c.session.menu_open


def test_cli_end_to_end():
    out = os.path.join(OUT, "cli_test.png")
    r = subprocess.run([sys.executable, "-m", "gugaview", "render", "--fake", "--press", "down@10", "--frames", "30",
                        "--out", out], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    data = json.load(open(os.path.splitext(out)[0] + ".json"))
    assert data["frame"]["draws"] and os.path.getsize(out) > 10000
    r = subprocess.run([sys.executable, "-m", "gugaview", "check", "--fake", "--frames", "30"], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([sys.executable, "-m", "gugaview", "inspect", "--fake", "--frames", "3"], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0 and "hk_76BD90_Render" in r.stdout


def test_gui_headless():
    env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
    shot = os.path.join(OUT, "gui_headless.png")
    code = ("from gugaview.app.gui import run_gui; import sys;"
            f"sys.exit(run_gui(None, fake=True, headless=True, max_ticks=40, screenshot={shot!r}))")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert os.path.getsize(shot) > 10000


def test_mcp_round_trip():
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05",
                                                                       "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "load", "arguments": {"path": "x", "fake": True}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "press", "arguments": {"buttons": "down"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "render", "arguments": {"scale": 0.5}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "draws", "arguments": {"text": "GUGA"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "bogus", "arguments": {}}},
    ]
    r = subprocess.run([sys.executable, "-m", "gugaview", "mcp"], cwd=ROOT, input="\n".join(json.dumps(m) for m in msgs) + "\n",
                       capture_output=True, text=True, timeout=120)
    resp = {m["id"]: m for m in map(json.loads, r.stdout.splitlines())}
    assert resp[1]["result"]["serverInfo"]["name"] == "gugaview"
    assert {t["name"] for t in resp[2]["result"]["tools"]} >= {"load", "render", "press", "draws", "check"}
    assert not resp[3]["result"]["isError"]
    img = resp[5]["result"]["content"][0]
    assert img["type"] == "image" and img["mimeType"] == "image/png" and len(img["data"]) > 1000
    assert "GUGA" in resp[6]["result"]["content"][0]["text"]
    assert resp[7]["result"]["isError"]


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as e:
                fails += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if fails else 0)
