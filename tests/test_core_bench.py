"""Benchmark: steady-state instructions/second of the real Guga Menu_Build loop on gugaview.core
(decode cache warm, the harness's Python hooks included in the time).
usage: python tests/test_core_bench.py [frames]
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_core_kebab as tk  # noqa: E402


def main():
    frames = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    ei = tk.ei
    ei.Sim = tk.OurSim
    w = ei.World()
    for _label, _calls in tk.scenario(w, quick=True):      # boot + open the menu, warms the decode cache
        pass
    w.wb(ei.G_MENU_OPEN, 1)
    w.wi(ei.G_SUBMENU, 0)
    w.wi(0x698E8, 0)
    for _ in range(5):
        w.call(ei.F["Menu_Build"][0])
    cpu = w.sim.cpu
    total = 0
    t0 = time.perf_counter()
    for _ in range(frames):
        w.call(ei.F["Menu_Build"][0])
        total += cpu.steps
    dt = time.perf_counter() - t0
    print(f"{frames} Menu_Build frames: {total} instructions in {dt:.2f} s -> {total / dt / 1e6:.2f} M instr/s, "
          f"{dt / frames * 1000:.1f} ms/frame ({frames / dt:.0f} fps), {total // frames} instr/frame")


if __name__ == "__main__":
    main()
