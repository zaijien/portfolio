"""LocalQuant Agent 命令行入口。

阶段一/二只提供 `init-db`。所有子命令都不联网、不调用模型。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from store.db import (  # noqa: E402
    apply_migrations,
    connect,
    table_names,
    trigger_names,
)


def load_settings(path: Path | None = None) -> dict:
    settings_path = path or (ROOT / "config" / "settings.yaml")
    with settings_path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def db_file(settings: dict) -> Path:
    return ROOT / settings["database"]["path"]


def cmd_init_db(args: argparse.Namespace) -> int:
    settings = load_settings()
    path = db_file(settings) if args.db is None else Path(args.db)

    conn = connect(path)
    try:
        applied = apply_migrations(conn)
        tables = table_names(conn)
        triggers = trigger_names(conn)
    finally:
        conn.close()

    print(f"数据库: {path}")
    if applied:
        print(f"新应用迁移: {', '.join(applied)}")
    else:
        print("迁移: 已是最新，无变更")
    print(f"表 ({len(tables)}): {', '.join(tables)}")
    print(f"触发器 ({len(triggers)}): {', '.join(triggers)}")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    from data_layer.probe import run as run_probe

    return run_probe(select_only=args.select_only, reselect=args.reselect)


def _load_env() -> dict:
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(ROOT / "config" / ".env").items() if v}


def cmd_analyze(args: argparse.Namespace) -> int:
    from agents.analysis_report import render
    from agents.news_agent import analyze_event
    from models.deepseek import build_adapter, load_prompt
    from store import repo

    settings = load_settings()
    env = _load_env()
    prompt = load_prompt("event_analysis", args.prompt_version)
    adapter = build_adapter(settings, env)

    conn = connect(db_file(settings))
    try:
        if args.event_id:
            event_ids = [args.event_id]
        else:
            event_ids = [e["event_id"] for e in repo.list_events(conn, limit=args.limit)]

        # 已成功分析过的事件默认跳过：同一条公告重复调用等于重复付费，
        # 而且两次结果本就不同（思考模式忽略 temperature），多跑一次只会增加噪声。
        if not args.force:
            done = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT input_ref FROM run WHERE status = 'success'"
                )
            }
            skipped = [e for e in event_ids if e in done]
            event_ids = [e for e in event_ids if e not in done]
            if skipped:
                print(f"跳过已分析事件 {len(skipped)} 条（用 --force 可强制重跑）")

        if not event_ids:
            print("没有可分析的事件，请先运行 probe")
            return 1

        report_dir = ROOT / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        failed = 0

        for index, event_id in enumerate(event_ids, start=1):
            event = repo.get_event(conn, event_id)
            if event is None:
                print(f"[{index}/{len(event_ids)}] {event_id} 不存在，跳过")
                failed += 1
                continue
            raw_path = ROOT / event["raw_path"]
            print(f"[{index}/{len(event_ids)}] {event['stock_code']} {event_id}")
            try:
                outcome = analyze_event(
                    conn, adapter, event_id=event_id, raw_path=raw_path, prompt=prompt
                )
            except Exception as exc:
                failed += 1
                print(f"    失败: {type(exc).__name__}: {str(exc)[:200]}")
                continue
            path = report_dir / f"ANALYSIS-{event_id}.md"
            path.write_text(render(outcome), encoding="utf-8", newline="\n")
            a = outcome.analysis
            cost = "unknown" if outcome.response.cost_usd is None else f"${outcome.response.cost_usd:.6f}"
            if hasattr(a, "trading_action"):
                signal = f"{a.market_direction}/{a.trading_action}"
            else:
                signal = a.direction
            print(
                f"    {a.event_type:<18} {signal:<14} p_up={a.p_up:<5} "
                f"证据 {outcome.locatable_count}/{outcome.evidence_total} 定位 "
                f"尝试 {outcome.response.attempts} 次 成本 {cost} → {path.name}"
            )

        print(f"\n完成：成功 {len(event_ids) - failed}，失败 {failed}")
        return 0 if failed == 0 else 2
    finally:
        conn.close()


def cmd_sample(args: argparse.Namespace) -> int:
    from data_layer.http import PoliteClient
    from data_layer.sampler import run as run_sample
    from data_layer.sampler import supplement

    settings = load_settings()
    conn = connect(db_file(settings))
    try:
        with PoliteClient(min_interval=1.0, max_retries=3) as client:
            if args.supplement:
                targets = {"s1_earnings": 3, "s2_contract": 12}
                result = supplement(conn, client, targets)
                print(f"\n补采 {result['added']} 条，入库 {result['inserted']}，失败 {result['failed']}")
                if result.get("path"):
                    print(f"清单现有 {result.get('total')} 条: {result['path']}")
                else:
                    print("清单未变更")
                for note in result["notes"]:
                    print(f"  - {note}")
                return 0
            result = run_sample(conn, client)
    finally:
        conn.close()

    print(f"\n冻结样本 {result['chosen']} 条，入库 {result['inserted']}，失败 {result['failed']}")
    print(f"清单: {result['path']}")
    for note in result["notes"]:
        print(f"  - {note}")
    return 0 if result["inserted"] else 1


def _h3_previous_stats(conn) -> dict:
    """取 v1 的对照数字，用于版本化对比。v1 与 v2 语义不同，只作参照，不作差值。"""
    row = conn.execute("""
        SELECT COUNT(*) AS n, COUNT(DISTINCT event_id) AS ev
        FROM prediction WHERE analysis_version = 'v1'
    """).fetchone()
    n_pred = row["n"] if row else 0
    n_events = row["ev"] if row else 0
    n_buy = conn.execute("""
        SELECT COUNT(*) FROM prediction
        WHERE analysis_version = 'v1' AND direction = 'up'
    """).fetchone()[0]
    filled = conn.execute("""
        SELECT COUNT(*) FROM outcome o JOIN prediction p ON p.prediction_id = o.prediction_id
        WHERE p.analysis_version = 'v1' AND o.deferral_policy = 'none'
          AND o.slippage_scenario = 'base' AND o.status = 'filled'
    """).fetchone()[0]
    total = conn.execute("""
        SELECT COUNT(*) FROM outcome o JOIN prediction p ON p.prediction_id = o.prediction_id
        WHERE p.analysis_version = 'v1' AND o.deferral_policy = 'none'
          AND o.slippage_scenario = 'base'
    """).fetchone()[0]
    return {
        "n_predictions": n_pred,
        "n_events": n_events,
        "n_buy": n_buy,
        "exec_rate": f"{filled}/{total}（{filled / total * 100:.0f}%）" if total else "—",
    }


def cmd_h3(args: argparse.Namespace) -> int:
    from data_layer.http import PoliteClient
    from quant.h3 import run_h3
    from quant.h3_002_report import render as render_v2
    from quant.h3_report import render

    settings = load_settings()
    conn = connect(db_file(settings))
    try:
        with PoliteClient(min_interval=1.0, max_retries=3) as client:
            result = run_h3(conn, client, analysis_version=args.version)
        previous = _h3_previous_stats(conn) if args.version != "v1" else None
    finally:
        conn.close()

    if args.version == "v1":
        report = render(result)
        name = "H3-001.md"
    else:
        report = render_v2(result, previous=previous)
        name = f"H3-002-{args.version}.md"
    path = ROOT / "reports" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8", newline="\n")

    print(f"\n分析版本 {args.version}：事件 {len({p['event_id'] for p in result['signals'] + result['non_buy']})} 个，"
          f"买入信号 {result['n_signals']}，非买入 {result['n_non_buy']}")
    print(f"模拟结果 {result['n_outcomes']} 行，入库 {result['n_inserted']} 行")
    print(f"实验: {result['experiment_id']}（配置指纹 {result['config_hash']}）")
    print(f"报告: {path}")
    return 0


def cmd_agents(args: argparse.Namespace) -> int:
    from agents.contract import AgentTask
    from agents.orchestrator import list_agents, run_agent
    from store.timeutil import now

    if args.name is None:
        print("已注册 Agent：")
        for spec in list_agents():
            print(f"  {spec.name:<10} {spec.version:<4} {spec.description}")
        return 0

    params: dict = {}
    if args.event_id:
        params["event_id"] = args.event_id
    task = AgentTask(
        task_id=args.task_id or f"cli-{now().strftime('%Y%m%d%H%M%S')}",
        as_of=args.as_of or now().isoformat(timespec="seconds"),
        params=params,
    )
    report = run_agent(args.name, task)
    print(f"Agent: {report.agent_name} {report.agent_version} ({report.agent_kind})")
    print(f"as_of: {report.as_of}")
    print(f"结论: {report.conclusion}")
    print(f"发现 {len(report.findings)} 条，证据 {len(report.evidence)} 条，"
          f"预测 {len(report.predictions)} 条，指标 {len(report.metrics)} 个")
    for claim in report.predictions:
        print(f"  预测: {claim.subject} {claim.metric} h={claim.horizon_days} "
              f"dir={claim.direction} p_up={claim.p_up} 校准={claim.calibration}")
    if report.uncalibrated_predictions():
        print(f"  警告：{len(report.uncalibrated_predictions())} 条预测未校准，按契约不得进入决策")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from evaluation import builder, report, runner

    settings = load_settings()
    conn = connect(db_file(settings))
    try:
        if args.build:
            suite = builder.build_suite(conn, limit_per_split=args.limit)
            print(f"评估集已建: {suite['suite_id']}")
            print(f"  案例 {suite['n_cases']}，反例 {suite['n_counterexamples']}")
            print(f"  按能力 {suite['by_capability']}")
            print(f"  按切分 {suite['by_split']}")
        suite_id = args.suite or conn.execute(
            "SELECT suite_id FROM eval_suite ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
        run = runner.run_suite(conn, suite_id, level=args.level)
        summary = runner.summarize(run["results"])
        suite_row = dict(conn.execute(
            "SELECT * FROM eval_suite WHERE suite_id = ?", (suite_id,)
        ).fetchone())
        suite_meta = {
            "version": suite_row["version"],
            "n_cases": run["n"],
            "n_counterexamples": sum(r["is_counterexample"] for r in run["results"]),
            "by_capability": {},
            "by_split": {},
            "by_level": {},
        }
        for row in run["results"]:
            for key in ("capability", "split", "level"):
                bucket = suite_meta[f"by_{key}"]
                bucket[str(row[key])] = bucket.get(str(row[key]), 0) + 1
    finally:
        conn.close()

    text = report.render(summary, suite_meta, suite_id=suite_id)
    path = ROOT / "reports" / "EVAL-V1.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"\n整体通过率 {summary['overall_rate']:.0%}（{summary['n']} 个案例）")
    for cap, stats in sorted(summary["by_capability"].items()):
        print(f"  {cap:<22} {stats['pass_rate']:.0%} (n={stats['n']}, "
              f"反例 {stats['counterexample_n']})")
    print(f"报告: {path}")
    return 0


def cmd_combo(args: argparse.Namespace) -> int:
    from combo.models import ComboTask
    from combo.report import render
    from combo.runner import reconcile, run_combo
    from combo.calendar import load_calendar_optional
    from combo.synth import LlmSynthesizer, null_synthesizer
    from store.timeutil import now

    settings = load_settings()
    conn = connect(db_file(settings))
    try:
        if args.reconcile:
            count = reconcile(conn)
            print(f"已收尾 {count} 个卡住的 run")
            return 0

        agents = [a.strip() for a in (args.agents or "").split(",") if a.strip()]
        if not agents:
            print("必须用 --agents 指定至少一个 Agent")
            return 1
        task = ComboTask(
            logical_task_id=args.logical_id or f"lt-{now().strftime('%Y%m%d%H%M%S')}",
            as_of=args.as_of or now().isoformat(timespec="seconds"),
            question=args.question or "未指定研究问题",
            agents=agents,
            required_capabilities=[
                r.strip() for r in (args.required or args.agents or "").split(",") if r.strip()
            ],
            event_id=args.event_id,
            subject_instrument_id=args.subject,
        )
        synthesizer = null_synthesizer
        combo_params = {"news_run_id": args.news_run_id} if args.news_run_id else {}
        if args.llm:
            from models.deepseek import build_adapter
            synthesizer = LlmSynthesizer(build_adapter(settings, _load_env()))
        elif args.joint_forecast:
            from combo.joint_forecast import JointEventSynthesizer
            from models.deepseek import build_adapter

            synthesizer = JointEventSynthesizer.for_task(
                build_adapter(settings, _load_env()), conn, task, news_run_id=args.news_run_id,
            )
            combo_params["news_run_id"] = synthesizer.news_run_id
        calendar, calendar_version = load_calendar_optional(ROOT / "data" / "raw" / "market")
        if calendar is None:
            print("提示：未找到交易日历缓存，相对时间窗口将无法解析（记 window_unresolved）")
        result = run_combo(
            conn, task, synthesizer=synthesizer,
            calendar=calendar, calendar_version=calendar_version, params=combo_params,
        )
        row = dict(conn.execute("SELECT * FROM combo_run WHERE run_id=?", (result.run_id,)).fetchone())
    finally:
        conn.close()

    text = render(result, run_row=row)
    path = ROOT / "reports" / f"COMBO-{result.run_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"状态 {result.status}，claims {len(result.claims)}，关系 {len(result.relations)}")
    print(f"报告: {path}")
    if args.joint_forecast and not any(
        claim.produced_by == "orchestrator" and claim.kind == "inference" and claim.usable
        for claim in result.claims
    ):
        print("未生成合规的联合预测，请查看组合运行诊断。")
        return 1
    return 0


def cmd_combo_verify(args: argparse.Namespace) -> int:
    from combo.verify import render as render_verify
    from combo.verify import verify_run

    settings = load_settings()
    conn = connect(db_file(settings))
    try:
        run_id = args.run_id
        if run_id is None:
            row = conn.execute(
                "SELECT run_id FROM combo_run ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                print("没有可验证的 run")
                return 1
            run_id = row[0]
        result = verify_run(conn, run_id)
    finally:
        conn.close()

    text = render_verify(result)
    path = ROOT / "reports" / f"COMBO-VERIFY-{run_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")

    print(f"run {run_id}：{'通过' if result.ok else '不通过'}"
          f"（提议 {result.proposals}，Inference {result.inferences}，Unknown {result.unknowns}）")
    for check in result.checks:
        state = "n/a" if not check.applicable else ("PASS" if check.passed else "FAIL")
        print(f"  [{state}] {check.name}: {check.detail[:80]}")
    print(f"报告: {path}")
    return 0 if result.ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="localquant", description="LocalQuant Agent")
    sub = parser.add_subparsers(dest="command", required=True)

    init_db = sub.add_parser("init-db", help="应用数据库迁移（幂等）")
    init_db.add_argument("--db", default=None, help="数据库路径，默认取 config/settings.yaml")
    init_db.set_defaults(func=cmd_init_db)

    probe = sub.add_parser("probe", help="运行数据探针 DATA-PROBE-001")
    probe.add_argument("--select-only", action="store_true", help="只做样本选择并冻结，不抓取")
    probe.add_argument("--reselect", action="store_true", help="强制重新选择样本")
    probe.set_defaults(func=cmd_probe)

    analyze = sub.add_parser("analyze", help="单条公告端到端分析（阶段四）")
    analyze.add_argument("--event-id", default=None, help="只分析指定事件")
    analyze.add_argument("--limit", type=int, default=3, help="不指定 event-id 时分析前 N 条（默认 3）")
    analyze.add_argument("--prompt-version", default="timeaware", help="prompt 版本号")
    analyze.add_argument("--force", action="store_true", help="强制重跑已成功分析过的事件")
    analyze.set_defaults(func=cmd_analyze)

    h3 = sub.add_parser("h3", help="H3 交易可行性基线实验")
    h3.add_argument("--version", default="v1", choices=["v1", "v2"], help="分析版本")
    h3.set_defaults(func=cmd_h3)

    sample = sub.add_parser("sample", help="H3-002 分层扩样本采集")
    sample.add_argument("--supplement", action="store_true", help="补采缺口分层")
    sample.set_defaults(func=cmd_sample)

    agents_cmd = sub.add_parser("agents", help="列出或运行已注册的专业 Agent")
    agents_cmd.add_argument("--name", default=None, help="Agent 名称；省略则列出全部")
    agents_cmd.add_argument("--as-of", default=None, help="信息截止时刻（带时区）")
    agents_cmd.add_argument("--event-id", default=None, help="news agent 需要的事件 ID")
    agents_cmd.add_argument("--task-id", default=None, help="任务 ID")
    agents_cmd.set_defaults(func=cmd_agents)

    eval_cmd = sub.add_parser("eval", help="构建并运行统一评估集")
    eval_cmd.add_argument("--build", action="store_true", help="先构建新的评估集")
    eval_cmd.add_argument("--suite", default=None, help="指定 suite_id")
    eval_cmd.add_argument("--level", type=int, default=None, help="只跑某一层")
    eval_cmd.add_argument("--limit", type=int, default=15, help="每切分最多案例数")
    eval_cmd.set_defaults(func=cmd_eval)

    combo_cmd = sub.add_parser("combo", help="组合协作：多个 Agent 共同研究一个问题")
    combo_cmd.add_argument("--agents", default=None, help="逗号分隔，如 news,market")
    combo_cmd.add_argument("--event-id", default=None)
    combo_cmd.add_argument("--subject", default=None, help="instrument_id")
    combo_cmd.add_argument("--as-of", default=None)
    combo_cmd.add_argument("--question", default=None)
    combo_cmd.add_argument("--logical-id", default=None)
    combo_cmd.add_argument("--required", default=None,
                           help="必需能力清单（逗号分隔）；省略则等于 agents")
    synthesis = combo_cmd.add_mutually_exclusive_group()
    synthesis.add_argument("--llm", action="store_true", help="启用 LLM 合成 Inference")
    synthesis.add_argument("--joint-forecast", action="store_true", help="试跑公告与市场快照联合概率")
    combo_cmd.add_argument("--news-run-id", default=None, help="锁定公告分析的运行编号")
    combo_cmd.add_argument("--reconcile", action="store_true", help="收尾卡住的 run")
    combo_cmd.set_defaults(func=cmd_combo)

    verify_cmd = sub.add_parser("combo-verify", help="验证 LLM 合成接口的六项约束")
    verify_cmd.add_argument("--run-id", default=None)
    verify_cmd.set_defaults(func=cmd_combo_verify)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
