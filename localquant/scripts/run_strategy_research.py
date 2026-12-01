"""Run a weekly strategy research experiment from the project directory."""

import argparse
from pathlib import Path

from agents.strategy_research import render_research_reply, research, save_report
from main import _load_env, db_file, load_settings
from models.deepseek import ModelCallError, build_adapter
from strategies.research_data import load_research_data
from strategies.research_qualification import require_signal_qualification


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="周度策略研究与行情、公告、情绪对照回测")
    parser.add_argument("--stocks", nargs="+", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--goal", default="检验公告和情绪能否改善周度行情策略。")
    parser.add_argument("--sentiment-csv", type=Path)
    parser.add_argument("--comparison", choices=("standard", "sentiment_only", "market_only"), default="standard")
    parser.add_argument("--replay-announcements", action="store_true", help="用 News Agent 重建历史公告信号")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ai", action="store_true", help="用项目配置的模型制定和解读实验")
    parser.add_argument("--validation-mode", choices=("strict", "exploratory"), default="exploratory")
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("报告已存在，请提供新的输出文件名")
    if args.comparison != "standard" and args.replay_announcements:
        parser.error("所选对照不使用公告重放")
    if args.validation_mode == "strict" and args.replay_announcements:
        parser.error("事后重建公告只可用于探索性回测")
    if args.comparison == "market_only" and (args.ai or args.sentiment_csv):
        parser.error("纯行情使用固定规则，仅加载行情")
    settings = load_settings()
    try:
        data, evidence = load_research_data(db_file(settings), args.stocks, args.start, args.end, args.sentiment_csv,
                                            include_announcements=args.comparison == "standard")
        adapter = build_adapter(settings, _load_env()) if args.ai or args.replay_announcements else None
        if args.replay_announcements:
            from strategies.announcement_replay import with_announcement_replay
            data, evidence = with_announcement_replay(
                db_file(settings), data, evidence, start=args.start, end=args.end, adapter=adapter,
            )
        evidence["signal_qualification"] = require_signal_qualification(
            data, evidence, args.comparison, args.validation_mode)
        result = research(data, evidence, start=args.start, end=args.end, goal=args.goal,
                          initial_cash=args.initial_cash, adapter=adapter if args.ai else None,
                          comparison=args.comparison, single_stock_trend=args.comparison == "market_only" and len(args.stocks) == 1)
        save_report(args.output, result)
    except (ValueError, OSError, ModelCallError) as exc:
        parser.exit(1, f"研究失败：{exc}\n")
    print(render_research_reply(result))
    print(f"研究报告：{args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
