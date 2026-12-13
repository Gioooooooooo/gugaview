@echo off
rem Builds dist\GugaView\GugaView.exe (window) and dist\GugaView\gugaview-cli.exe (CLI + MCP server).
rem Run from anywhere; needs Python 3.10+ on PATH.
setlocal
cd /d "%~dp0\.."
if not exist .venv (
  python -m venv .venv || goto :err
)
call .venv\Scripts\activate.bat || goto :err
python -m pip install --upgrade pip >nul
python -m pip install pillow pygame capstone pyinstaller || goto :err
python -m PyInstaller --noconfirm --clean packaging\gugaview.spec || goto :err
if not exist dist\GugaView\gugaview.json (
  echo {"background": "dark", "scetool_path": "", "scetool_wsl": false, "eboot_paths": {}} > dist\GugaView\gugaview.json
)
echo.
echo Built: %CD%\dist\GugaView\GugaView.exe
echo        %CD%\dist\GugaView\gugaview-cli.exe
exit /b 0
:err
echo BUILD FAILED
exit /b 1
