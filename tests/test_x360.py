"""Xbox 360 side: VMX128 decoding, XEX loading (incl. LZX), kernel HLE, hooks, frames. Run: python tests/test_x360.py"""
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from gugaview.core import vmx128                      # noqa: E402
from gugaview.core.cpu import CPU                     # noqa: E402
from gugaview.core.memory import Memory               # noqa: E402
from gugaview.model import PadState                   # noqa: E402
import x360_synth                                     # noqa: E402

ANTI_CRASH = os.path.join(os.path.dirname(HERE), "testdata", "x360", "other", "AntiCrashPlugin.xex")


def _cpu():
    m = Memory()
    m.map(0x10000, 0x10000, "code")
    m.map(0x20000, 0x10000, "data")
    c = CPU(m)
    vmx128.install(c)
    return c, m


def _run(c, m, words):
    for i, w in enumerate(words):
        m.w32(0x10000 + 4 * i, w)
    m.w32(0x10000 + 4 * len(words), 0x4E800020)
    c.invalidate_all()
    c.lr = 0xFFFFFF00
    c.run(0x10000, 0xFFFFFF00, 1000)


def vec(*f):
    return struct.pack(">4f", *f)


def test_vmx128_arith():
    c, m = _cpu()
    c.v[70], c.v[100] = vec(1, 2, 3, 4), vec(10, 20, 30, 40)
    S = x360_synth
    _run(c, m, [S.vx128_5(0b0000, 90, 70, 100),            # vaddfp128 v90 = v70 + v100
                S.vx128_5(0b0010, 91, 70, 100),            # vmulfp128
                S.vx128_5(0b0111, 92, 70, 100)])           # vmsum4fp128
    assert struct.unpack(">4f", c.v[90]) == (11, 22, 33, 44)
    assert struct.unpack(">4f", c.v[91]) == (10, 40, 90, 160)
    assert struct.unpack(">4f", c.v[92]) == (300, 300, 300, 300)
    print("PASS test_vmx128_arith")


def test_vmx128_permutes():
    c, m = _cpu()
    c.v[65] = bytes(range(16))
    c.v[66] = bytes(range(16, 32))
    # vpermwi128 v67, v65, perm 0b11100100 = (w, z, y, x): reverse the words. PERMl = low 5 bits, PERMh = high 3
    perm = 0b11100100
    w = (6 << 26) | (3 << 21) | ((perm & 31) << 16) | (1 << 11) | ((perm >> 5) << 6) | (0b01 << 9) | (0b01 << 4) \
        | ((67 >> 5) << 2) | (65 >> 5)
    # vrlimi128 v66, v65, imm=0b1010 (words 0 and 2), rotate 1
    w2 = (6 << 26) | (2 << 21) | (0b1010 << 16) | (1 << 11) | (0b111 << 8) | (1 << 6) | (0b01 << 4) \
        | ((66 >> 5) << 2) | (65 >> 5)
    _run(c, m, [w, w2])
    assert c.v[67] == bytes(range(12, 16)) + bytes(range(8, 12)) + bytes(range(4, 8)) + bytes(range(0, 4)), c.v[67]
    src = bytes(range(16))
    rot = src[4:] + src[:4]
    assert c.v[66] == rot[0:4] + bytes(range(20, 24)) + rot[8:12] + bytes(range(28, 32)), c.v[66]
    print("PASS test_vmx128_permutes")


def test_vmx128_loads_and_dcbz():
    c, m = _cpu()
    m.write(0x20000, bytes(range(64)))
    c.r[4] = 0x20000
    c.r[5], c.r[6] = 0x10, 0x40
    S = x360_synth
    _run(c, m, [S.vx128_ldst(0b0001100, 99, 4, 5),         # lvx128 v99, r4, r5
                S.vx128_ldst(0b0011100, 99, 4, 6),         # stvx128 v99, r4, r6
                S.vx128_ldst(0b1000000, 98, 4, 5) + 0])    # lvlx128 v98, r4, r5
    assert c.v[99] == bytes(range(16, 32)) and m.read(0x20040, 16) == bytes(range(16, 32))
    assert c.v[98] == bytes(range(16, 32))
    m.write(0x20100, b"\xff" * 256)
    c.r[3] = 0x20100
    _run(c, m, [(31 << 26) | (0 << 21) | (0 << 16) | (3 << 11) | (1014 << 1),      # dcbz 0, r3: 32 bytes
                ])
    assert m.read(0x20100, 32) == bytes(32) and m.read(0x20120, 1) == b"\xff"
    _run(c, m, [(31 << 26) | (1 << 21) | (0 << 16) | (3 << 11) | (1014 << 1)])    # dcbz128
    assert m.read(0x20100, 128) == bytes(128) and m.read(0x20180, 1) == b"\xff"
    print("PASS test_vmx128_loads_and_dcbz")


def _synth_file():
    data, _lab = x360_synth.build()
    p = os.path.join(tempfile.mkdtemp(prefix="gv360_"), "synth_bo2.xex")
    open(p, "wb").write(data)
    return p


def test_synth_plugin():
    from gugaview.session360 import Session360
    s = Session360(_synth_file(), config={})
    assert s.game == "bo2_tu18", s.game
    rep = s.boot(max_virtual_seconds=10)
    assert rep.ok and not rep.errors, rep.summary()
    assert [(a, t) for a, t, _n in rep.detours] == [(x360_synth.HOOK, s.module.base + 0x10B8)], rep.detours
    f = s.frame()
    kinds = [(d.kind, d.text) for d in f.draws]
    assert kinds == [("rect", None), ("text", "GugaView 360")], kinds
    assert f.draws[1].x == 156.0 and f.draws[0].color == (1.0, 1.0, 1.0, 1.0)      # VMX128 maths, white
    f = s.frame(PadState.parse("a"))
    assert f.draws[0].color == (1.0, 0.0, 0.0, 1.0)                                  # A held -> red
    assert f.platform == "x360"
    assert s.render_hooks == {x360_synth.HOOK: 4}
    print("PASS test_synth_plugin")


def test_cli_render():
    from gugaview.app.cli import main
    out = os.path.join(tempfile.mkdtemp(prefix="gv360_"), "shot.png")
    rc = main(["render", _synth_file(), "--frames", "8", "--press", "a@2-5", "--out", out])
    assert rc == 0 and os.path.getsize(out) > 0
    print("PASS test_cli_render")


def test_real_plugin_anti_crash():
    if not os.path.exists(ANTI_CRASH):
        print("SKIP test_real_plugin_anti_crash (testdata missing)")
        return
    from gugaview.loader.xex import load_xex
    from gugaview.session360 import Session360
    x = load_xex(ANTI_CRASH)                                   # unencrypted + LZX
    assert x.data[:2] == b"MZ" and x.compression == 2 and len(x.imports) == 106
    s = Session360(ANTI_CRASH, game="bo2_tu18", config={})
    rep = s.boot(max_virtual_seconds=40)
    tty = [l for l in rep.log if l.startswith("tty:")]
    assert any("Game is supported" in l for l in tty), tty
    assert len(rep.detours) == 2 and len(rep.patches) == 13, (rep.detours, len(rep.patches))
    assert not rep.errors and not s.faults
    print("PASS test_real_plugin_anti_crash")


UNPACKED = os.environ.get("GUGAVIEW_X360_UNPACKED") or os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                                                    "x360_games", "unpacked")
ZHIVA_BO2 = os.path.join(UNPACKED, "BO2.xex")
DISC_BO2 = os.path.join(UNPACKED, "bo2_default_mp.xex")


def _texts(f):
    return [d.text for d in f.draws if d.kind == "text"]


def _highlight_y(f):
    """The Zhiva selection bar: the 300-wide theme-coloured rect inside the item list."""
    for d in f.draws:
        if d.kind == "rect" and d.w == 300.0 and d.h == 20.0 and d.color[0] > 0.5 and 94 <= d.y < 400:
            return d.y
    return None


def test_zhiva_bo2_menu():
    if not os.path.exists(ZHIVA_BO2):
        print("SKIP test_zhiva_bo2_menu (unpacked Zhiva BO2.xex missing)")
        return
    from gugaview.session360 import Session360
    s = Session360(ZHIVA_BO2, game="bo2_tu18", config={})
    rep = s.boot(max_virtual_seconds=20)
    assert rep.ok and not rep.errors and not s.faults, rep.summary()
    assert any("Zhiva BO2 is ready" in l for l in rep.log), rep.log[-20:]
    assert 0x828B9F58 in s.detours and 0x8293D884 in s.detours           # render hook, game XInputGetState
    f = None
    for _ in range(3):
        f = s.frame()
    assert _texts(f) == ["Zhiva"], _texts(f)                              # closed: watermark only
    script = {i: "left" for i in range(4, 7)}                              # D-pad Left opens (LT released)
    script.update({i: "down" for i in range(14, 17)})
    script.update({i: "down" for i in range(24, 27)})
    script.update({i: "a" for i in range(34, 37)})
    seen = {}
    for i in range(3, 50):
        f = s.frame(PadState.parse(script[i]) if i in script else PadState())
        seen[i] = f
    t = _texts(seen[12])
    for want in ("Main", "Aimbot", "ESP", "Settings", "Players", "No Recoil", "No Sway", "Field of View"):
        assert want in t, t
    assert _highlight_y(seen[12]) == 94.0 and _highlight_y(seen[20]) == 119.0 and _highlight_y(seen[30]) == 144.0
    assert any(d.kind == "pic_rot" for d in seen[49].draws)                   # No Flinch ticked: check mark
    assert any("No Flinch [^2ON^7]" in str(n) for n in s.notifications), s.notifications
    assert not any(d.kind == "text" and (d.x != d.x or d.y != d.y) for d in f.draws)
    print("PASS test_zhiva_bo2_menu")


def test_disc_exe_falls_back_to_stand_in():
    if not (os.path.exists(ZHIVA_BO2) and os.path.exists(DISC_BO2)):
        print("SKIP test_disc_exe_falls_back_to_stand_in (unpacked files missing)")
        return
    from gugaview.session360 import Session360
    s = Session360(ZHIVA_BO2, game="bo2_tu18", config={"game_exe_paths": {"bo2_tu18": DISC_BO2}})
    assert not s.exe.real and any("targets TU18" in w for w in s.warnings), s.warnings
    rep = s.boot(max_virtual_seconds=20)
    assert rep.ok and not rep.errors, rep.summary()
    print("PASS test_disc_exe_falls_back_to_stand_in")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("X360 OK")
