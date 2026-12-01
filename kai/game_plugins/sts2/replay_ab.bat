@echo off
rem ==== Deterministic replay A/B: same real requests, only the feed shape changes ====
rem No gameplay needed. Each run ~20-45s. Results append to jev_shim_log.jsonl
rem CASE A (2 options, energy 0, answer is obviously end_turn; baseline picks save_and_quit 0.5098)
rem CASE B (6 options, 4 playable cards; baseline picks save_and_quit 0.1915, conf 0.0298)

cd /d "%~dp0"

echo ===== CASE A 1/4 : BASELINE =====
python jev_shim.py --replay jev_shim_log.A_5samples_1016_2255.jsonl --replay-index 3 --upstream http://127.0.0.1:8095/v1/systemone
echo ===== CASE A 2/4 : +enrich =====
python jev_shim.py --replay jev_shim_log.A_5samples_1016_2255.jsonl --replay-index 3 --upstream http://127.0.0.1:8095/v1/systemone --enrich
echo ===== CASE A 3/4 : +compact =====
python jev_shim.py --replay jev_shim_log.A_5samples_1016_2255.jsonl --replay-index 3 --upstream http://127.0.0.1:8095/v1/systemone --compact
echo ===== CASE A 4/4 : +compact +enrich =====
python jev_shim.py --replay jev_shim_log.A_5samples_1016_2255.jsonl --replay-index 3 --upstream http://127.0.0.1:8095/v1/systemone --compact --enrich

echo ===== CASE B 1/2 : BASELINE =====
python jev_shim.py --replay jev_shim_log.jsonl --replay-index 0 --upstream http://127.0.0.1:8095/v1/systemone
echo ===== CASE B 2/2 : +enrich =====
python jev_shim.py --replay jev_shim_log.jsonl --replay-index 0 --upstream http://127.0.0.1:8095/v1/systemone --enrich

echo.
echo [bat] six replays done. Tell the harness: replay finished.
pause
