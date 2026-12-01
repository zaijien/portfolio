@echo off
rem ==== Jev shim in COMPACT mode (rewrite request before Laya) ====
rem Double-click to run. Closing this window stops the shim.
rem A/B: this one compacts; run_jev_shim.bat does NOT.

cd /d "%~dp0"

echo [bat] workdir  : %CD%
echo [bat] upstream : http://127.0.0.1:8095/v1/systemone
echo [bat] mode     : COMPACT (state -> message, drop playbook)
echo [bat] log file : %CD%\jev_shim_log.jsonl
echo.

python jev_shim.py --port 8770 --upstream http://127.0.0.1:8095/v1/systemone --compact

echo.
echo [bat] shim exited. If there are errors above, please send them.
pause
