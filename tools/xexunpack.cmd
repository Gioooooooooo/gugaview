@echo off
rem Drop-in "xextool" for GugaView360: set xextool_path in gugaview.json to this file.
rem Usage: xexunpack.cmd -e u -c u -o out.xex in.xex   (see xexunpack.py --help)
setlocal
set "GV_PY=%~dp0..\..\GugaView\.venv\Scripts\python.exe"
if not exist "%GV_PY%" set "GV_PY=C:\Users\gio\Documents\gugabo2sprx\GugaView\.venv\Scripts\python.exe"
if not exist "%GV_PY%" set "GV_PY=python"
"%GV_PY%" "%~dp0xexunpack.py" %*
exit /b %ERRORLEVEL%
