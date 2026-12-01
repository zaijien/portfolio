@echo off
rem ==== Jev shim: forward the mod to Laya, log both directions ====
rem Double-click to run. Closing this window stops the shim.
rem Then set the mod Jev Base URL to http://127.0.0.1:8770

cd /d "%~dp0"

echo [bat] workdir  : %CD%
echo [bat] upstream : http://127.0.0.1:8095/v1/systemone
echo [bat] log file : %CD%\jev_shim_log.jsonl
echo.

python jev_shim.py --port 8770 --upstream http://127.0.0.1:8095/v1/systemone

echo.
echo [bat] shim exited. If there are errors above, please send them.
pause
