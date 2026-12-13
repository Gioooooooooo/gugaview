"""The user's Kebab/Guga integration harness (src/tools/emu_integration.py) on our CPU + Memory, compared draw call
by draw call against the reference interpreter (ppcsim) for the same scenario, plus a speed measurement.

Needs a project copy with Guga_BO2_visual.bin, function_list.txt and tools/entries.txt of the same build
(default /home/claude/gv/work_core, override with GUGA_PROJECT=<dir>), and keystone (patch_visuals imports it).
usage: python tests/test_core_kebab.py [--quick]
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
PROJECT = os.environ.get("GUGA_PROJECT", os.path.join(HERE, "..", "work_core"))
sys.path.insert(0, os.path.join(PROJECT, "tools"))

import emu_integration as ei  # noqa: E402
import ppcsim  # noqa: E402

from gugaview.core.cpu import CPU  # noqa: E402
from gugaview.core.memory import Memory  # noqa: E402

M64 = (1 << 64) - 1


class _MemView:
    """Enough of a bytearray for the harness hooks (strlen uses mem.index(0, a))."""

    def __init__(self, memory):
        self.m = memory

    def index(self, val, start):
        assert val == 0
        return start + len(self.m.cstr(start, 1 << 20).encode("latin-1"))


class OurSim:
    """ppcsim.Sim interface on top of gugaview.core."""

    def __init__(self, mem_size=0x100000):
        self.memory = Memory()
        self.memory.map(0, mem_size, "flat")
        self.cpu = CPU(self.memory)
        self.mem = _MemView(self.memory)
        self._syscall = None

    # registers
    @property
    def r(self):
        return self.cpu.r

    @property
    def f(self):
        return self.cpu.f

    @property
    def lr(self):
        return self.cpu.lr

    @lr.setter
    def lr(self, v):
        self.cpu.lr = v & M64

    @property
    def steps(self):
        return self.cpu.steps

    @steps.setter
    def steps(self, v):
        self.cpu.steps = v

    def _norm(self):
        r = self.cpu.r
        for i in range(32):
            r[i] &= M64

    # memory
    def rd(self, a, n):
        return self.memory.read(a, n)

    def wr(self, a, b):
        self.memory.write(a, bytes(b))

    def u32(self, a):
        return self.memory.u32(a)

    def u64(self, a):
        return self.memory.u64(a)

    # hooks / syscalls
    @property
    def hooks(self):
        return self.cpu.hooks

    @hooks.setter
    def hooks(self, d):
        def wrap(h):
            def g(cpu):
                h(self)
                self._norm()
            return g
        self.cpu.hooks = {a: wrap(h) for a, h in d.items()}

    @property
    def syscall(self):
        return self._syscall

    @syscall.setter
    def syscall(self, fn):
        self._syscall = fn

        def g(cpu):
            fn(self)
            self._norm()
        self.cpu.syscall = g

    def run(self, pc, stop, max_steps=2_000_000):
        self._norm()
        return self.cpu.run(pc, stop, max_steps)


def norm_calls(calls):
    out = []
    for c in calls:
        out.append(tuple((x & M64) if isinstance(x, int) else x for x in c))
    return out


def scenario(w, quick=False):
    """The emu_integration main() sequence; yields (label, calls) after every guest call."""
    pv, F = ei.pv, ei.F
    yield "decrypt", w.call(F["Strings_DecryptAll"][0])
    yield "init", w.call(F["Init_DefaultsAndAssets"][0])
    w.wf(pv.G_XOPEN, 430.0)
    w.wf(0x6999C, 430.0)
    w.wf(pv.G_X, -500.0)
    w.wb(ei.G_MENU_OPEN, 1)
    w.wb(0x698E0, 1)
    w.wi(ei.G_SUBMENU, 0)
    w.wi(0x698E8, 0)
    w.wi(pv.G_SEL, 1)
    for i in range(10 if quick else 40):
        yield f"open frame {i}", w.call(F["Menu_Build"][0])
    subs = ((5, "Settings"), (0x11, "Theme Menu")) if quick else \
        ((5, "Settings"), (0x11, "Theme Menu"), (9, "Configs"), (2, "ESP"), (pv.VISUALS_ID, "Visuals"))
    for sub, name in subs:
        w.wi(ei.G_SUBMENU, sub)
        w.wi(0x698E8, sub)
        w.wi(pv.G_SEL, 18 if sub == 0x11 else 0)
        for k in range(3):
            yield f"{name} {k}", w.call(F["Menu_Build"][0])
    w.wb(ei.G_MENU_OPEN, 0)
    w.wb(ei.G_PS3INFO, 1)
    w.wb(ei.G_SERVERINFO, 1)
    base = ei.SCRATCH + 0x1000
    import struct
    for i, msg in enumerate((b"Aimbot: ^2ON", b"config: ^2Loaded")):
        e = base + i * 0x7C
        w.sim.wr(e + 4, struct.pack(">i", w.ms - 200 - i * 2000))
        w.sim.wr(e + 8, msg + b"\0")
        w.sim.wr(e + 0x78, struct.pack(">f", 1.0))
    w.wi(ei.G_NOTIFY_BEGIN, base)
    w.wi(ei.G_NOTIFY_END, base + 2 * 0x7C)
    yield "panels", w.call(F["Menu_Build"][0])


def main():
    quick = "--quick" in sys.argv
    results = {}
    timing = {}
    for name, cls in (("ppcsim", ppcsim.Sim), ("gugaview", OurSim)):
        ei.Sim = cls
        w = ei.World()
        t0 = time.perf_counter()
        steps = 0
        frames = []
        for label, calls in scenario(w, quick):
            frames.append((label, norm_calls(calls)))
            steps += w.sim.steps
        timing[name] = (time.perf_counter() - t0, steps)
        results[name] = frames
    ref, ours = results["ppcsim"], results["gugaview"]
    bad = 0
    total_draws = 0
    for (label, a), (_l, b) in zip(ref, ours):
        total_draws += len(b)
        if a != b:
            bad += 1
            if bad <= 5:
                print(f"MISMATCH in {label}: ref {len(a)} calls, ours {len(b)}")
                for i, (x, y) in enumerate(zip(a, b)):
                    if x != y:
                        print(f"   first difference at call {i}:\n     ref  {x}\n     ours {y}")
                        break
    print(f"{len(ours)} guest calls, {total_draws} draw calls compared, {bad} mismatching calls")
    for name, (secs, steps) in timing.items():
        print(f"{name:9} {secs:7.2f} s  {steps:>10} instructions  {steps / secs / 1e6:5.2f} M instr/s")
    if timing["gugaview"][0]:
        print(f"speedup x{timing['ppcsim'][0] / timing['gugaview'][0]:.1f}")
    print("KEBAB OK" if not bad else "KEBAB MISMATCH")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
