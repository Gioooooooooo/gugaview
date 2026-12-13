"""Boot every test menu, open it with its hint combo, and print one status line each.

usage: python tests/test_runtime_boot.py [files...]   (defaults to testdata/*.prx, *.sprx)
Needs testdata/EBOOT.elf (decrypted BO2 1.19). SPRX files need scetool (GUGAVIEW_SCETOOL or src/tools/scetool).
"""
import glob
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gugaview.game.bo2_119 import MENU_HINTS  # noqa: E402
from gugaview.model import PadState  # noqa: E402
from gugaview.session import Session  # noqa: E402

CFG = {"eboot_path": os.path.join(ROOT, "testdata", "EBOOT.elf"),
       "scetool_path": os.environ.get("GUGAVIEW_SCETOOL", os.path.join(ROOT, "src", "tools", "scetool", "scetool"))}


def check(path):
    t0 = time.perf_counter()
    try:
        s = Session(path, config=CFG)
        rep = s.boot()
    except Exception as e:  # noqa: BLE001
        return False, f"{os.path.basename(path)}: LOAD FAILED {type(e).__name__}: {e}"
    idle = s.run_frames(3)
    hint = MENU_HINTS.get(s.module.name, {})
    opened = None
    if hint.get("open"):
        for _ in range(hint.get("hold", 3)):
            s.frame(PadState.parse(hint["open"]))
        opened = s.run_frames(5)
    f = opened or idle
    on = sum(-50 <= d.x <= 1330 and -50 <= d.y <= 770 and d.w >= 0 and d.h >= 0 for d in f.draws)
    onscreen = on / max(1, len(f.draws))
    ok = bool(rep.detours) and not s.faults and len(f.draws) > 0 and onscreen >= 0.8
    if opened is not None:
        ok = ok and (len(opened.draws) > len(idle.draws) or opened.texts() != idle.texts())
    status = "PASS" if ok else ("INFO" if not hint.get("open") else "FAIL")
    line = (f"{status} {os.path.basename(path)} [{s.module.name}] boot {rep.virtual_ms / 1000:.0f}s virt, "
            f"{len(rep.detours)} detours; idle {len(idle.draws)} draws"
            + (f"; open({hint['open']}) {len(opened.draws)} draws, {sum(d.kind == 'text' for d in opened.draws)} texts"
               if opened is not None else "")
            + f"; {onscreen:.0%} on-screen; {f.wall_ms:.0f} ms/frame; {len(s.unhandled)} unhandled game fns; total {time.perf_counter() - t0:.1f}s"
            + (f"; note: {hint['notes']}" if hint.get("notes") else "")
            + (f"; faults: {s.faults[0]['msg']}" if s.faults else ""))
    return status != "FAIL", line


def main():
    files = sys.argv[1:] or sorted(glob.glob(os.path.join(ROOT, "testdata", "*.prx")) +
                                   glob.glob(os.path.join(ROOT, "testdata", "*.sprx")))
    good = True
    for p in files:
        ok, line = check(p)
        good &= ok
        print(line, flush=True)
    sys.exit(0 if good else 1)


if __name__ == "__main__":
    main()
