"""Isolated paired development test. This does not modify LocalQuant's runtime."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from agents.news_agent import build_context
from main import _load_env, load_settings
from models.deepseek import ModelCallError, build_adapter, load_prompt
from quant import market
from quant.calendar_source import load_calendar_source
from scripts.announcement_segments import load_segments
from scripts.replay_sse_2025 import local_bars
from scripts.run_h3_probability_pilot import ProbabilityDraftV4, audit_segment_ids, validate_cutoff
from scripts.score_h3_development import DEVELOPMENT_CUTOFF_POLICY, DIRECTIONS, H3_LABEL_POLICY, brier
from store import repo
from web.server import DEFAULT_DB, connect


def features(symbol: str, eligible: list[str]) -> dict:
    bars, conflicts = local_bars(symbol)
    prices = bars.set_index("date")
    result = {"last_eligible_session": eligible[-1], "returns_pct": {}}
    for length in (5, 20):
        days = eligible[-(length + 1):]
        if len(days) != length + 1 or set(days) & conflicts or not set(days) <= set(prices.index):
            continue
        result["returns_pct"][str(length)] = round(
            100 * (float(prices.at[days[-1], "close"]) / float(prices.at[days[0], "close"]) - 1), 4,
        )
    days = eligible[-20:]
    if len(days) == 20 and not set(days) & conflicts and set(days) <= set(prices.index):
        volume = prices.loc[days, "volume"]
        earlier = float(volume.iloc[:15].mean())
        if earlier > 0:
            result["volume_recent_5_over_prior_15"] = round(float(volume.iloc[-5:].mean()) / earlier, 4)
    return result


def market_context(sample: dict, calendar) -> dict:
    day = validate_cutoff(sample).date().isoformat()
    eligible = [
        session for session in calendar.calendar.dates
        if session < day and calendar.coverage.verified_version(session, day, calendar.version)
    ]
    if not eligible:
        raise ValueError("没有可核验的公告前交易日")
    return {
        "data_cutoff": eligible[-1],
        "sse_composite": features(market.INDEX_SECID, eligible),
        "stock": features(market.secid(sample["stock_code"]), eligible),
    }


def paired_prompts():
    base = load_prompt("event_probability", "v4")
    target = (
        "\n评分目标是个股绝对收益：从公告后第一个交易日开盘到五日持有期结束时收盘。"
        "超过 +1% 为涨，低于 -1% 为跌，其余为持平。\n"
    )
    template = base.template.replace("## USER", f"{target}\n## USER", 1)
    control = replace(base, version="v4-matched-control", template=template)
    context = (template
        .replace("只依据提供的公告片段", "只依据提供的公告片段及公告前市场背景", 1)
        .replace("不得使用外部事实、行情或事后结果。", "不得使用未提供的外部事实、其他行情或事后结果。", 1)
        .replace("是唯一事件资料", "是公告资料", 1))
    context += (
        "\n公告前市场背景如下。收益单位为百分比，缺字段表示不可用。"
        "市场和个股走势作为预测背景，证据编号仍只指向公告片段。\n\n{market_context}\n"
    )
    return control, replace(base, version="v4-matched-context", template=context)


def request(adapter, prompt, ctx, document, segments, variables):
    try:
        draft, response = adapter.analyze(
            prompt, ctx, document, ProbabilityDraftV4, template_vars=variables,
            post_validate=lambda output: audit_segment_ids(output, segments),
        )
    except ModelCallError as error:
        return {"status": "failed", "error": str(error)[:450]}
    raw = {key: getattr(draft, f"p_{key}") for key in DIRECTIONS}
    total = sum(raw.values())
    return {"status": "passed", "probabilities": {key: value / total for key, value in raw.items()},
            "raw_probabilities": raw, "direction": draft.market_direction,
            "evidence": [entry.model_dump() for entry in draft.evidence],
            "model_id": response.model_id, "tokens_in": response.tokens_in, "tokens_out": response.tokens_out}


def _averages(rows: list[dict]) -> dict:
    comparable = [row for row in rows if "delta_brier" in row]
    if not comparable:
        return {"paired": 0}
    n = len(comparable)
    a = sum(row["announcement_only"]["brier"] for row in comparable) / n
    b = sum(row["announcement_plus_market"]["brier"] for row in comparable) / n
    return {
        "paired": n, "dates": len({row["publish_date"] for row in comparable}),
        "announcement_only_brier": a, "announcement_plus_market_brier": b,
        "delta_brier": b - a,
        "improved": sum(row["delta_brier"] < -1e-12 for row in comparable),
        "worsened": sum(row["delta_brier"] > 1e-12 for row in comparable),
        "tied": sum(abs(row["delta_brier"]) <= 1e-12 for row in comparable),
        "argmax_hits": {arm: sum(max(row[arm]["probabilities"], key=row[arm]["probabilities"].get)
                                 == row["label"] for row in comparable)
                        for arm in ("announcement_only", "announcement_plus_market")},
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--live", action="store_true")
    args = cli.parse_args()
    manifest_path = Path("reports/H3-003-SSE-2025-PILOT-001.json")
    score_path = Path("reports/H3-003-DEVELOPMENT-SCORE-001.json")
    manifest_bytes = manifest_path.read_bytes()
    prior = json.loads(score_path.read_bytes())
    fingerprint = hashlib.sha256(manifest_bytes).hexdigest()
    if (prior["manifest_sha256"] != fingerprint or prior["split"] != "development"
            or prior.get("cutoff_policy", DEVELOPMENT_CUTOFF_POLICY) != DEVELOPMENT_CUTOFF_POLICY
            or prior.get("label_policy", H3_LABEL_POLICY) != H3_LABEL_POLICY):
        raise ValueError("冻结样本或评分记录不匹配")
    labels = {row["event_id"]: row for row in prior["rows"]}
    samples = [sample for sample in json.loads(manifest_bytes)["model_inputs"]
               if sample["split"] == "development" and sample["event_id"] in labels]
    if len(samples) != len(labels) or len(labels) != prior["scored"]:
        raise ValueError("评分记录含重复样本或非开发样本")
    calendar = load_calendar_source("SSE")
    if not calendar.verified:
        raise RuntimeError("上交所日历不可核验")
    contexts = {sample["event_id"]: market_context(sample, calendar) for sample in samples}
    if not all(context["sse_composite"]["returns_pct"] for context in contexts.values()):
        raise ValueError("部分可评分事件没有可用的指数背景")
    control, augmented = paired_prompts()
    report = {"manifest_sha256": fingerprint, "label_report_sha256": hashlib.sha256(score_path.read_bytes()).hexdigest(),
              "cutoff_policy": DEVELOPMENT_CUTOFF_POLICY, "label_policy": H3_LABEL_POLICY,
              "planned": len(samples), "control_prompt_hash": control.template_hash,
              "context_prompt_hash": augmented.template_hash, "contexts": contexts}
    if args.live:
        settings = load_settings()
        settings["llm"].update(cache_enabled=False, max_retries=0, timeout_seconds=45, thinking="disabled")
        adapter = build_adapter(settings, _load_env())
        report["model_id"] = adapter.model_id
        with connect(DEFAULT_DB) as conn:
            events = {sample["event_id"]: repo.get_event(conn, sample["event_id"]) for sample in samples}

        def pair(item):
            index, sample = item
            event_id = sample["event_id"]
            ctx = build_context(events[event_id], as_of=validate_cutoff(sample))
            chunks, document, meta = load_segments(sample)
            segments = {chunk.id: chunk for chunk in chunks}
            arms = [
                ("announcement_only", control, {}),
                ("announcement_plus_market", augmented,
                 {"market_context": json.dumps(contexts[event_id], separators=(",", ":"))}),
            ]
            # Alternate which arm goes first. Neither request receives the other's output.
            outputs = {name: request(adapter, prompt, ctx, document, segments, variables)
                       for name, prompt, variables in (arms if index % 2 == 0 else reversed(arms))}
            label = labels[event_id]["label"]
            row = {"event_id": event_id, "publish_date": sample["publish_date"], "label": label, **meta, **outputs}
            if all(output["status"] == "passed" for output in outputs.values()):
                for output in outputs.values():
                    output["brier"] = brier(output["probabilities"], label)
                row["delta_brier"] = outputs["announcement_plus_market"]["brier"] - outputs["announcement_only"]["brier"]
            return row

        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(pair, enumerate(samples)))
        report.update(rows=rows, summary=_averages(rows), failures=dict(Counter(
            arm for row in rows for arm in ("announcement_only", "announcement_plus_market")
            if row[arm]["status"] != "passed"
        )))
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
