"""Task Scheduler bootstrap for the project's existing Windows virtual environment."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / ".venv" / "Lib" / "site-packages")]

from scripts.run_sentiment_forward import main

if __name__ == "__main__":
    raise SystemExit(main())
