@echo off
rem ==== CASE B gap-fill: does --compact also work when there are REAL choices? ====
rem CASE B = 6 options, 4 playable cards, baseline picks save_and_quit at conf 0.0298
rem Also retests CASE A --compact once more as a control (expect end_turn 0.5022).

cd /d "%~dp0"

echo ===== CASE B : BASELINE (control, expect save_and_quit ~0.03) =====
python jev_shim.py --replay jev_shim_log.jsonl --replay-index 0 --upstream http://127.0.0.1:8095/v1/systemone
echo ===== CASE B : +compact  (the missing cell) =====
python jev_shim.py --replay jev_shim_log.jsonl --replay-index 0 --upstream http://127.0.0.1:8095/v1/systemone --compact
echo ===== CASE A : +compact  (control, expect end_turn 0.5022) =====
python jev_shim.py --replay jev_shim_log.A_5samples_1016_2255.jsonl --replay-index 3 --upstream http://127.0.0.1:8095/v1/systemone --compact

echo.
echo [bat] done. Tell the harness: B gap filled.
pause
