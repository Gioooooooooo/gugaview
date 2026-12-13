"""Zhiva COD4 (Xbox 360, COD4 MP TU4) on the stand-in engine. Run: python tests/test_x360_cod4.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from gugaview.model import PadState                   # noqa: E402

UNPACKED = os.environ.get("GUGAVIEW_X360_UNPACKED") or os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                                                    "x360_games", "unpacked")
ZHIVA_COD4 = os.path.join(UNPACKED, "COD4.xex")


def _texts(f):
    return [d.text for d in f.draws if d.kind == "text"]


def _highlight_y(f):
    """The Zhiva selection bar: the 300x20 rect in the item list (the footer bar at y 288 has another colour)."""
    for d in f.draws:
        if d.kind == "rect" and d.w == 300.0 and d.h == 20.0 and 94 <= d.y < 288:
            return d.y
    return None


def test_detect_cod4():
    from gugaview.game.x360_games import detect_game
    assert detect_game(["COD4.xex"]) == "cod4_x360"
    assert detect_game(["cod4.exe"]) == "cod4_x360"
    print("PASS test_detect_cod4")


def test_zhiva_cod4_menu():
    if not os.path.exists(ZHIVA_COD4):
        print("SKIP test_zhiva_cod4_menu (unpacked Zhiva COD4.xex missing)")
        return
    from gugaview.session360 import Session360
    s = Session360(ZHIVA_COD4, config={})
    assert s.profile.key == "cod4_x360", s.profile.key
    rep = s.boot(max_virtual_seconds=20)
    assert rep.ok and not rep.errors and not s.faults, rep.summary()
    assert any("Zhiva COD4 is ready" in l for l in rep.log), rep.log[-20:]
    assert len(rep.detours) == 11 and 0x8216CAA0 in s.detours, rep.detours     # render hook
    f = None
    for _ in range(3):
        f = s.frame()
    t = _texts(f)
    assert t[0] == "Zhiva" and t[1].endswith("To Open"), t                      # closed: watermark + hint
    script = {i: "left" for i in range(4, 7)}                                    # D-pad Left opens (LT released)
    script.update({i: "down" for i in range(14, 17)})
    script.update({i: "down" for i in range(24, 27)})
    script.update({i: "a" for i in range(34, 37)})
    seen = {}
    for i in range(3, 50):
        seen[i] = s.frame(PadState.parse(script[i]) if i in script else PadState())
    t = _texts(seen[12])
    for want in ("Main", "Aimbot", "ESP", "Settings", "Players", "No Recoil", "No Sway", "No Flinch",
                 "Field of View", "Toggle Visual Weapon Recoil"):
        assert want in t, t
    assert _highlight_y(seen[12]) == 94.0 and _highlight_y(seen[20]) == 119.0 and _highlight_y(seen[30]) == 144.0
    assert "Toggle Visual Flinch When Taking Damage" in _texts(seen[30])
    assert any(d.kind == "pic_rot" for d in seen[49].draws)                     # No Flinch ticked: check mark
    assert any("No Flinch [^2ON^7]" in str(n) for n in s.notifications), s.notifications
    assert not any(d.kind == "text" and (d.x != d.x or d.y != d.y) for d in seen[49].draws)
    assert not s.faults, s.faults
    print("PASS test_zhiva_cod4_menu")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("X360 COD4 OK")
