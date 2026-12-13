# PyInstaller spec: builds dist/GugaView/ with GugaView.exe (window) and gugaview-cli.exe (console: CLI + MCP).
# Run from the repo root:  pyinstaller --noconfirm packaging/gugaview.spec
import os
import sys
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
datas = [
    (os.path.join(ROOT, "gugaview", "render", "fonts"), os.path.join("gugaview", "render", "fonts")),
    (os.path.join(ROOT, "gugaview", "app", "data"), os.path.join("gugaview", "app", "data")),
]
sys.path.insert(0, ROOT)
hidden = collect_submodules("gugaview") + ["tkinter", "tkinter.filedialog"]
excl = ["numpy", "scipy", "matplotlib", "pandas", "IPython", "pytest", "pkg_resources", "setuptools", "jaraco"]

gui_a = Analysis([os.path.join(ROOT, "packaging", "gui_entry.py")], pathex=[ROOT], datas=datas,
                 hiddenimports=hidden, excludes=excl)
cli_a = Analysis([os.path.join(ROOT, "packaging", "cli_entry.py")], pathex=[ROOT], datas=datas,
                 hiddenimports=hidden, excludes=excl)

gui_pyz = PYZ(gui_a.pure)
cli_pyz = PYZ(cli_a.pure)

gui_exe = EXE(gui_pyz, gui_a.scripts, [], exclude_binaries=True, name="GugaView", console=False,
              icon=os.path.join(ROOT, "packaging", "gugaview.ico") if os.path.exists(os.path.join(ROOT, "packaging", "gugaview.ico")) else None)
cli_exe = EXE(cli_pyz, cli_a.scripts, [], exclude_binaries=True, name="gugaview-cli", console=True)

coll = COLLECT(gui_exe, gui_a.binaries, gui_a.datas, cli_exe, cli_a.binaries, cli_a.datas, name="GugaView")
