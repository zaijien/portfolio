"""Read the current supplier imports for an EXP-001 workbench preflight."""

from hashlib import file_digest
import json
from pathlib import Path

from strategies.exp001 import MATRIX, MIN_SESSIONS, WARMUP


ROOT = Path(__file__).resolve().parents[1]
START = "2025-06-23"
END = "2025-11-17"


def _intake(root, folder, receipt):
    directory = root / ".cache" / "all-a-formal-start" / folder
    data = json.loads((directory / receipt).read_bytes())
    name = Path(data["file"])
    if name.name != str(name):
        raise ValueError("数据回执文件名无效")
    with (directory / name).open("rb") as handle:
        actual = file_digest(handle, "sha256").hexdigest()
    if actual != data["sha256"]:
        raise ValueError("数据原件与验收指纹不符")
    return set(data["daily_unique_counts"]), actual


def inspect(root=ROOT):
    calendar = json.loads((root / "data/coverage/all_a/2025.json").read_bytes())
    sessions = calendar["SSE"]["sessions"]
    if any(calendar[market]["sessions"] != sessions for market in ("SZSE", "BSE")):
        raise ValueError("三市预检日历不一致")
    prefix = [day for day in sessions if day < START][-WARMUP:]
    period = [day for day in sessions if START <= day <= END]
    quotes, quote_sha = _intake(root, "supplier-20250324-20250930", "daily-quotes-intake.json")
    roster, roster_sha = _intake(root, "supplier-roster-20250623-20250930", "roster-intake.json")
    return {
        "status": "data_blocked", "scope": "diagnostic_window", "start": START, "end": END,
        "required_warmup": WARMUP, "minimum_evaluation_sessions": MIN_SESSIONS,
        "matrix": {key: list(value) for key, value in MATRIX.items()},
        "missing_prior_year_calendar_sessions": max(0, WARMUP - len(prefix)),
        "missing_warmup_quotes": sorted(set(prefix) - quotes),
        "missing_evaluation_quotes": sorted(set(period) - quotes),
        "missing_evaluation_roster": sorted(set(period) - roster),
        "pending": ["历史股票池与同口径指数尚未冻结", "历史行情和状态的可得时间、开盘与交易规则、公司行为和退市证据尚待核验",
                    "共同起始资金、最低成交率与独立留出尚未冻结"],
        "input_sha256": {"quotes": quote_sha, "roster": roster_sha},
        "strategy_runs_started": 0,
    }
