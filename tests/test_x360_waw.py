"""Xbox 360 World at War (TU7) profile with the Zhiva WAW menu. Run: python tests/test_x360_waw.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from gugaview.model import PadState                   # noqa: E402

UNPACKED = os.environ.get("GUGAVIEW_X360_UNPACKED") or os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                                                    "x360_games", "unpacked")
ZHIVA_WAW = os.path.join(UNPACKED, "WAW.xex")


def _texts(f):
    return [d.text for d in f.draws if d.kind == "text"]


def _highlight_y(f):
    """The Zhiva selection bar: the 300-wide dark theme rect inside the item list."""
    for d in f.draws:
        if d.kind == "rect" and d.w == 300.0 and d.h == 20.0 and d.color[0] < 0.5 and 94 <= d.y < 288:
            return d.y
    return None


def test_detect_waw():
    from gugaview.game.x360_games import detect_game, profiles
    assert detect_game(["WAW.xex", "waw.exe"]) == "waw_x360"
    assert detect_game(["Zhiva World at War.xex"]) == "waw_x360"
    assert "waw_x360" in profiles()
    from gugaview.game.waw_x360 import PROFILE
    assert PROFILE.title_id_num == 0x4156081C and PROFILE.update_name == "TU7"
    print("PASS test_detect_waw")


def test_zhiva_waw_menu():
    if not os.path.exists(ZHIVA_WAW):
        print("SKIP test_zhiva_waw_menu (unpacked Zhiva WAW.xex missing)")
        return
    from gugaview.session360 import Session360
    s = Session360(ZHIVA_WAW, config={})
    assert s.game == "waw_x360", s.game
    rep = s.boot(max_virtual_seconds=20)
    assert rep.ok and not rep.errors and not s.faults, rep.summary()
    assert any("Zhiva WAW is ready" in l for l in rep.log), rep.log[-20:]
    assert 0x82402A00 in s.detours                                        # render hook
    f = None
    for _ in range(3):
        f = s.frame()
    t = _texts(f)
    assert t[0] == "Zhiva" and t[1].endswith("To Open") and "Main" not in t, t   # closed: watermark + hint
    assert any(d.x > 1200 for d in f.draws if d.kind == "text")               # placed from vidConfig (1280 wide)
    script = {i: "left" for i in range(4, 7)}                              # D-pad Left opens (LT released)
    script.update({i: "down" for i in range(14, 17)})
    script.update({i: "down" for i in range(24, 27)})
    script.update({i: "a" for i in range(34, 37)})
    script.update({i: "rb" for i in range(44, 47)})
    seen = {}
    for i in range(3, 56):
        f = s.frame(PadState.parse(script[i]) if i in script else PadState())
        seen[i] = f
    t = _texts(seen[12])
    for want in ("Main", "Aimbot", "ESP", "Settings", "Players", "No Recoil", "No Sway", "No Flinch", "Field of View"):
        assert want in t, t
    assert _highlight_y(seen[12]) == 94.0 and _highlight_y(seen[20]) == 119.0 and _highlight_y(seen[30]) == 144.0
    assert any("No Flinch [^2ON^7]" in str(n) for n in s.notifications), s.notifications
    assert sum(d.kind == "pic_rot" for d in seen[41].draws) == 2                # No Flinch ticked: check mark
    t = _texts(seen[55])                                                    # RB: next tab
    assert "Aimbot Type" in t and "Target Type" in t, t
    assert not any(d.kind == "text" and (d.x != d.x or d.y != d.y) for d in f.draws)
    assert not s.unhandled_map or all(u["count"] < 10_000 for u in s.unhandled_map.values())
    print("PASS test_zhiva_waw_menu")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("X360 WAW OK")
