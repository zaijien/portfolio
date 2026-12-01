@echo off
rem ==== RECOMMENDED: compact state + drop save_and_quit ====
rem Why: compact raised Laya's confidence (0.018 -> 0.502 on the same request);
rem      save_and_quit kept winning (0.40) and quitting the run -> deny it in code.
rem Threshold: keep 0.15 in the mod UI.

cd /d "%~dp0"

echo [bat] workdir : %CD%
echo [bat] mode    : COMPACT + NO-QUIT
echo [bat] log     : %CD%\jev_shim_log.jsonl
echo.

python jev_shim.py --port 8770 --upstream http://127.0.0.1:8095/v1/systemone --compact --noquit

echo.
echo [bat] shim exited.
pause
