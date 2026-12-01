"""News Agent：单条公告 → 结构化分析 → 入库 → 可复盘报告。

这是 V1-A（数据管道）验收涉及的完整链路：
    公告 PDF → 文本 → LLM 结构化输出 → 引文定位校验 → run/prediction 落库 → Markdown 报告

刻意不做的事：
  - 不让模型填来源和时间（程序补）
  - 不因模型便宜就放松校验（quote 定位失败会打回重做）
  - 不在这一步做任何收益判断或回测
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from agents.schemas import (
    AnalysisContext,
    EventAnalysis,
    EventAnalysisDraft,
    EventAnalysisDraftV2,
    EventAnalysisV2,
)
from agents.taxonomy import ALLOWED_EVENT_TYPES
from data_layer.pdf_text import ExtractedText, extract
from agents.contract import AgentSpec, AgentTask, register
from models.base import ModelResponse, PromptVersion
from store import repo
from store.timeutil import PUBLICATION_DAY_END, iso_ts, now

ROOT = Path(__file__).resolve().parent.parent
PROMPT_ID = "event_analysis"
PROMPT_VERSION = "v1"

_WS = re.compile(r"\s+")


def _flat(text: str) -> str:
    """归一化：全角转半角 + 去掉所有空白。

    PDF 抽取会在句中插入换行，模型转写时也可能断行。
    只比较「去掉空白后的字符序列」，既能容忍断行，又不会放过真正不同的文字。
    """
    return _WS.sub("", unicodedata.normalize("NFKC", text or ""))


def quote_locatable(quote: str, document: str, *, min_len: int = 8) -> bool:
    fq = _flat(quote)
    if len(fq) < min_len:
        return False
    fd = _flat(document)
    if fq in fd:
        return True
    # 允许尾部少量差异（模型常把最后一个标点或数字截断）
    return fq[: max(min_len, len(fq) - 4)] in fd


@dataclass
class AnalysisOutcome:
    event: dict[str, Any]
    context: AnalysisContext
    extracted: ExtractedText
    analysis: EventAnalysis | EventAnalysisV2
    response: ModelResponse
    run_id: str
    prediction_id: str
    prompt: PromptVersion
    data_version: str
    locatable_count: int
    repaired: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def evidence_total(self) -> int:
        return len(self.analysis.evidence)


def build_context(event: dict[str, Any], *, as_of: datetime | None = None) -> AnalysisContext:
    publish_time = None
    if event.get("publish_time"):
        publish_time = datetime.fromisoformat(event["publish_time"])
    return AnalysisContext(
        event_id=event["event_id"],
        stock_code=event["stock_code"],
        event_time=datetime.fromisoformat(event["event_time"]) if event.get("event_time") else None,
        publish_date=event["publish_date"],
        publish_time=publish_time,
        publish_time_precision=event["publish_time_precision"],
        timestamp_confidence=float(event["timestamp_confidence"]),
        ingest_time=datetime.fromisoformat(event["ingest_time"]),
        as_of=as_of or now(),
        source=event["source"],
        source_url=event["source_url"],
    )


def elapsed_since(
    *,
    event_time: str | None,
    publish_time: str | None,
    publish_date: str | None,
    prediction_time: str,
) -> tuple[str, str, str]:
    """事件发生 → 预测执行经过的自然时间。

    返回 (event_time_iso, elapsed_text, precision)。
    时刻缺失时**不编造**：退到日期并标注精度。
    """
    from datetime import date, datetime

    candidate = event_time or publish_time
    if candidate:
        try:
            moment = datetime.fromisoformat(candidate)
            precision = "minute"
        except ValueError:
            moment = None
            precision = "unknown"
    else:
        moment = None
        precision = "unknown"

    if moment is None and publish_date:
        try:
            moment = datetime.fromisoformat(f"{publish_date}T00:00:00+08:00")
            precision = "day"
        except ValueError:
            moment = None

    if moment is None:
        return "未知", "未知（无法确定事件时刻）", "unknown"

    now = datetime.fromisoformat(prediction_time)
    delta = now - moment
    total_hours = delta.total_seconds() / 3600
    if total_hours < 1:
        text = f"约 {int(delta.total_seconds() // 60)} 分钟"
    elif total_hours < 48:
        text = f"约 {int(total_hours)} 小时"
    else:
        days = int(total_hours // 24)
        rest = int(total_hours % 24)
        text = f"约 {days} 天 {rest} 小时"
    return moment.isoformat(), text, precision


def _template_vars(ctx: AnalysisContext, event: dict[str, Any]) -> dict[str, str]:
    _time_vars = elapsed_since(
        event_time=event.get("event_time"),
        publish_time=event.get("publish_time"),
        publish_date=event.get("publish_date"),
        prediction_time=iso_ts(ctx.as_of),
    )
    if ctx.publish_time is not None:
        time_desc = ctx.publish_time.isoformat(timespec="minutes")
    else:
        time_desc = "未知（仅有日期，不得假设为某个具体时刻）"
    return {
        "stock_code": ctx.stock_code,
        "publish_date": ctx.publish_date,
        "publish_time_desc": time_desc,
        # 刻意用「发布日」而不是「运行时刻」作为信息截止：
        #   1. 语义正确——本次分析只允许使用该公告内的信息，与运行时刻无关；
        #   2. 让 prompt 文本稳定，缓存键才可能命中。用运行时刻会让每次都算新 prompt，
        #      结果是按 token 计费的重复调用，并且同样的输入永远得不到同样的缓存命中。
        "information_cutoff": information_cutoff(
            publish_date=ctx.publish_date,
            publish_time=event.get("publish_time"),
            prediction_time=iso_ts(ctx.as_of),
        ) or "未知",
        "prediction_time": iso_ts(ctx.as_of),
        "event_time": _time_vars[0],
        "elapsed_time": _time_vars[1],
        "event_time_precision": _time_vars[2],
        "event_type_hint": event.get("event_type") or "unknown",
        "allowed_types": ", ".join(sorted(ALLOWED_EVENT_TYPES)),
    }


def prediction_window(
    *,
    publish_date: str | None,
    horizon_days: int,
    as_of: str,
    calendar: list[str] | None,
    calendar_version: str,
    coverage=None,
) -> tuple[dict[str, Any], list[str]]:
    """算出要落库的预测窗口（统一入口：quant.windows）。

    窗口**严格晚于**事件日；终点超出日历末端时为 partial（end 留空）。
    任何不可靠情形都不回退到 as_of，也不写猜测日期。
    """
    from quant.windows import PARTIAL, forward_window

    if not publish_date:
        return {"window_status": "unavailable"}, ["window_anchor_missing"]
    # 事件晚于预测时刻 = 未来信息，直接拒绝（防泄漏）
    if str(publish_date)[:10] > str(as_of)[:10]:
        return {"window_status": "unavailable"}, ["event_after_as_of"]
    if not calendar:
        return {"window_status": "unavailable"}, ["calendar_coverage_unknown"]

    result = forward_window(
        event_date=str(publish_date),
        horizon=int(horizon_days),
        calendar=calendar,
        calendar_version=calendar_version,
        coverage=coverage,
    )
    if result.status == "unavailable":
        return {"window_status": "unavailable"}, [result.reason or "window_unresolved"]

    columns: dict[str, Any] = {
        "window_status": result.status,
        "window_type": "forward",
        "window_start": result.start,
        "window_end": result.end if result.status != PARTIAL else None,
        "window_unit": "trading_day",
        # 派生展示字段：声明长度，不代表实际可确定的天数（F1）
        "window_length": int(horizon_days),
        "calendar_version": result.calendar_version,
    }
    notes = [result.reason] if result.reason else []
    return columns, notes


def information_cutoff(
    *,
    publish_date: str | None,
    publish_time: str | None,
    prediction_time: str | None = None,
) -> str | None:
    """本次预测允许使用的最晚信息时刻 = min(预测时刻, 输入可得时刻)。

    既不「机械等于公告发布时间」（回补历史时预测时刻更早），
    也不「统一设为当天 23:59:59」（有精确时刻时不该放宽）。
    """
    from datetime import datetime

    if publish_time:
        available = publish_time
    elif publish_date:
        # 只知道日期：取当天结束，不假设上午可得
        available = f"{publish_date}T{PUBLICATION_DAY_END.isoformat()}+08:00"
    else:
        return None

    if not prediction_time:
        return available
    try:
        left = datetime.fromisoformat(available)
        right = datetime.fromisoformat(prediction_time)
    except ValueError:
        return available
    return available if left <= right else prediction_time


def analyze_event(
    conn: Any,
    adapter: Any,
    *,
    event_id: str,
    raw_path: Path,
    prompt: PromptVersion,
    max_pages: int = 20,
    max_chars: int = 60000,
) -> AnalysisOutcome:
    event = repo.get_event(conn, event_id)
    if event is None:
        raise ValueError(f"找不到事件: {event_id}")

    ctx = build_context(event)
    extracted = extract(raw_path, max_pages=max_pages, max_chars=max_chars)
    if not extracted.text.strip():
        raise ValueError(f"PDF 无可提取文本（疑似扫描件）: {raw_path}")

    is_v2 = prompt.version.startswith("v2")
    draft_cls = EventAnalysisDraftV2 if is_v2 else EventAnalysisDraft

    def post_validate(draft) -> list[str]:
        bad = [
            f"第 {i + 1} 条 evidence 的 quote 无法在原文中定位：{d.quote[:40]!r}"
            for i, d in enumerate(draft.evidence)
            if not quote_locatable(d.quote, extracted.text)
        ]
        return bad

    template_vars = _template_vars(ctx, event)
    data_version = repo.snapshot_version()
    cutoff_at = information_cutoff(
        publish_date=event.get("publish_date"),
        publish_time=event.get("publish_time"),
        prediction_time=iso_ts(ctx.as_of),
    )

    from quant.market_snapshot import prepare_snapshot, save_snapshot

    snapshot = None
    snapshot_note = {"status": "unavailable", "reason": "公告公开时间未核验"}
    if cutoff_at and event["publish_time_precision"] in ("day", "minute"):
        try:
            snapshot = prepare_snapshot(event, cutoff_at, kind="recorded_at_analysis")
            snapshot_note = {"status": "prepared", "last_eligible_session": snapshot["last_eligible_session"],
                             "used_in_prediction": False}
        except (OSError, ValueError, RuntimeError) as exc:
            snapshot_note["reason"] = str(exc)[:200]

    def record_failed(exc: Exception) -> None:
        """失败也要留痕。失败率与错误类型本身是研究信号，不能只在终端里闪一下就没。"""
        repo.insert_run(
            conn,
            agent="news_agent",
            model=getattr(adapter, "model_id", "unknown"),
            model_version=getattr(adapter, "model_version", None),
            prompt_id=prompt.prompt_id,
            prompt_hash=prompt.template_hash,
            data_version=data_version,
            as_of=iso_ts(ctx.as_of),
            input_ref=event_id,
            params={
                "prompt_version": prompt.version,
                "pages_used": extracted.pages_used,
                "pages_total": extracted.pages_total,
                "truncated": extracted.truncated,
                "market_snapshot": snapshot_note,
            },
            tokens_in=None,
            tokens_out=None,
            cost_usd=None,
            cache_hit=False,
            latency_ms=0,
            status="failed",
            error_message=f"{type(exc).__name__}: {str(exc)[:400]}",
        )
        conn.commit()

    try:
        draft, response = adapter.analyze(
            prompt,
            ctx,
            extracted.text,
            draft_cls,
            template_vars=template_vars,
            post_validate=post_validate,
        )
    except Exception as exc:
        record_failed(exc)
        raise

    locatable = [quote_locatable(e.quote, extracted.text) for e in draft.evidence]
    if not all(locatable):
        exc = ValueError(
            "仍有引文无法在原文定位，拒绝入库："
            + str([i + 1 for i, ok in enumerate(locatable) if not ok])
        )
        record_failed(exc)
        raise exc

    analysis = draft.to_analysis(ctx, locatable=locatable)

    # 保留每次尝试的原始输出：只存最终通过版本会低估模型原始错误率
    raw_dir = ROOT / "data" / "raw" / "llm_outputs"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_path = raw_dir / f"{event_id}.jsonl"
    with raw_path.open("w", encoding="utf-8", newline="\n") as handle:
        for index, text in enumerate(response.raw_attempts, start=1):
            handle.write(json.dumps(
                {"attempt": index, "text": text, "model": response.model_id},
                ensure_ascii=False,
            ) + "\n")

    from quant.calendar_source import load_calendar_source, market_of

    source = load_calendar_source(market_of(event["stock_code"]) or "<unknown>")
    window_columns, window_notes = prediction_window(
        publish_date=event.get("publish_date"),
        horizon_days=int(analysis.horizon_days),
        as_of=iso_ts(ctx.as_of),
        calendar=source.calendar.dates if source.verified else None,
        calendar_version=source.version or "unavailable",
        coverage=source.coverage,
    )

    data_version = repo.snapshot_version()
    run_id = repo.insert_run(
        conn,
        agent="news_agent",
        model=response.model_id,
        model_version=response.model_version,
        prompt_id=prompt.prompt_id,
        prompt_hash=prompt.template_hash,
        data_version=data_version,
        as_of=iso_ts(ctx.as_of),
        input_ref=event_id,
        params={
            "prompt_version": prompt.version,
            "temperature": 0.0,
            "max_pages": max_pages,
            "max_chars": max_chars,
            "pages_used": extracted.pages_used,
            "pages_total": extracted.pages_total,
            "truncated": extracted.truncated,
            "reasoning_tokens": response.reasoning_tokens,
            "attempts": response.attempts,
            "market_snapshot": snapshot_note,
            "window_status": "computed" if window_columns else "unavailable",
            "window_notes": window_notes,
            # 时间感知的审计痕迹：证明这四个量确实被算出来并交给了 prompt
            "time_context": {
                "event_time": template_vars["event_time"],
                "event_time_precision": template_vars["event_time_precision"],
                "prediction_time": template_vars["prediction_time"],
                "elapsed_time": template_vars["elapsed_time"],
                "information_cutoff": template_vars["information_cutoff"],
            },
        },
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
        cost_usd=response.cost_usd,
        cache_hit=response.cache_hit,
        latency_ms=response.latency_ms,
        status="success",
        raw_output_path=str(raw_path.relative_to(ROOT)).replace("\\", "/"),
    )

    prediction_id = repo.insert_prediction(
        conn,
        run_id=run_id,
        event_id=event_id,
        as_of=iso_ts(ctx.as_of),
        direction=(
            {"up": "up", "down": "down", "flat": "flat", "unknown": "flat"}[analysis.market_direction]
            if is_v2
            else analysis.direction
        ),
        horizon_days=analysis.horizon_days,
        p_up=analysis.p_up,
        confidence=analysis.confidence,
        evidence=[e.model_dump(mode="json") for e in analysis.evidence],
        uncertainty=analysis.uncertainty,
        data_version=data_version,
        market_direction=analysis.market_direction if is_v2 else None,
        trading_action=analysis.trading_action if is_v2 else None,
        analysis_version="v2" if is_v2 else "v1",
        information_cutoff_at=cutoff_at,
        **window_columns,
    )
    conn.commit()

    notes = []
    if snapshot is not None:
        try:
            save_snapshot({**snapshot, "run_key": f"news:{run_id}"})
        except OSError as exc:
            notes.append(f"公告前快照保存失败: {exc}")

    return AnalysisOutcome(
        event=event,
        context=ctx,
        extracted=extracted,
        analysis=analysis,
        response=response,
        run_id=run_id,
        prediction_id=prediction_id,
        prompt=prompt,
        data_version=data_version,
        locatable_count=sum(locatable),
        repaired=response.attempts > 1,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 契约适配：把已存储的分析结果表达成统一的 AgentReport
# ---------------------------------------------------------------------------


def to_report(conn: Any, event_id: str, *, as_of: str | None = None, run_id: str | None = None) -> Any:
    """从数据库读回某事件的最新预测，转成 AgentReport。

    刻意不重新调用模型：契约适配层只做「表达形式的统一」，
    不引入新的不确定性，也不产生新的成本。
    """
    from agents.contract import (
        AgentReport,
        AgentSpec,
        AgentTask,
        Evidence,
        Finding,
        PredictionClaim,
        register,
    )

    row = conn.execute(
        """
        SELECT p.*, e.event_type, e.stock_code, e.publish_date, e.source_url, e.publish_time
        FROM prediction p JOIN event e ON e.event_id = p.event_id
        WHERE p.event_id = ? AND (? IS NULL OR p.run_id = ?)
          AND (? IS NULL OR julianday(COALESCE(p.information_cutoff_at, p.as_of)) <= julianday(?))
          AND (? IS NULL OR julianday(p.created_at) <= julianday(?))
        ORDER BY p.created_at DESC, p.prediction_id DESC LIMIT 1
        """,
        (event_id, run_id, run_id, as_of, as_of, as_of, as_of),
    ).fetchone()
    if row is None:
        raise ValueError(f"事件 {event_id} 在任务截止时间前没有可用预测记录" if as_of
                         else f"事件 {event_id} 尚无预测记录")

    record = dict(row)
    evidence_json = json.loads(record["evidence_json"] or "[]")
    evidence = [
        Evidence(
            claim=item.get("claim", ""),
            locator=item.get("locator", "unknown"),
            quote=item.get("quote"),
            quote_locatable=bool(item.get("quote_locatable", False)),
            source_url=item.get("source_url") or record.get("source_url"),
            publish_date=item.get("publish_date") or record.get("publish_date"),
        )
        for item in evidence_json
    ]
    if not evidence:
        raise ValueError(f"事件 {event_id} 没有可用证据，无法生成报告")

    disclosure_findings = []
    document_kind = None
    for index, item in enumerate(evidence):
        if not item.quote or not item.quote_locatable:
            continue
        # Preserve what the document says, even when the old model's claim
        # adds an interpretation that the quotation does not itself support.
        quote = item.quote.strip()
        if not quote:
            continue
        title = _flat(quote).strip("《》")
        if ("问询函" in title and "回复公告" in title
                and ("标题" in item.locator or (title.startswith("关于") and title.endswith("回复公告")))):
            document_kind = "监管问询函回复公告"
        disclosure_findings.append(Finding(
            key=f"announcement_excerpt_{index + 1}",
            summary=f"公告原文（{item.locator}）：{quote}",
            structured={
                "subject_hint": str(record["stock_code"]),
                "predicate": "announcement_excerpt",
                "evidence_indexes": [index],
            },
        ))

    direction = record.get("market_direction") or record.get("direction") or "unknown"
    p_up = record.get("p_up")
    p_flat = record.get("p_flat")
    p_down = record.get("p_down")
    has_all = None not in (p_up, p_flat, p_down)

    claim = PredictionClaim(
        subject=record["stock_code"],
        metric=f"event_{record['event_type']}_direction",
        horizon_days=int(record["horizon_days"]),
        direction=direction if direction in ("up", "flat", "down") else "unknown",
        p_up=float(p_up) if has_all else None,
        p_flat=float(p_flat) if has_all else None,
        p_down=float(p_down) if has_all else None,
        calibration="uncalibrated",
        falsification=json.loads(record.get("uncertainty_json") or "[]")[:1]
        or ["若该事件后续未出现预期方向的价格反应，则判断被推翻"],
    )

    return AgentReport(
        task_id=f"news-{event_id}",
        agent_name="news",
        agent_version=f"prompt-{record.get('analysis_version') or 'v1'}",
        agent_kind="analyst",
        as_of=as_of or record["as_of"],
        data_versions=[record["data_version"]],
        findings=[
            Finding(
                key="event_type",
                summary=f"入库事件分类：{record['event_type']}",
                value=record["event_type"],
                structured={
                    "subject_hint": str(record["stock_code"]),
                    "predicate": "event_type",
                    "unit": "none",
                    "measurement_basis": "历史入库分类",
                    "evidence_indexes": [0],
                },
            ),
            Finding(
                key="market_direction",
                summary=f"该轮 News 的历史走势判断：{direction}（未校准）",
                value=direction,
                tags=(
                    ["positive"] if direction == "up"
                    else ["negative"] if direction == "down"
                    else []
                ),
                # 事件影响窗口从**公告发布日**起算，且向前（+Nd），
                # 不是「截至当日的过去 N 天」——后者会把判断指向事件之前。
                # 发布日缺失时**不填窗口**，让下游明确记 window_unresolved，
                # 而不是悄悄回退到 as_of。
                structured={
                    "subject_hint": str(record["stock_code"]),
                    "predicate": "market_direction",
                    "unit": "none",
                    "measurement_basis": "事件驱动方向判断",
                    "evidence_indexes": [0],
                    **(
                        {
                            "time_window": f"+{int(record['horizon_days'])}d",
                            "window_anchor": str(record["publish_date"]),
                        }
                        if record.get("publish_date")
                        else {}
                    ),
                },
            ),
            *disclosure_findings,
        ],
        evidence=evidence,
        uncertainty=json.loads(record.get("uncertainty_json") or "[]") or ["未记录不确定性"],
        missing_information=[],
        conclusion={
            "event_type": record["event_type"],
            "document_kind": document_kind,
            "market_direction": direction,
            "trading_action": record.get("trading_action"),
            "info_sufficiency": "unknown",
        },
        predictions=[claim],
        self_confidence=record.get("self_confidence"),
        # 证据数量是报告自身的质量指标，不是对研究对象的判断，
        # 因此放进 metrics 而不是 findings（避免污染 claim 集合）。
        metrics={"evidence_count": float(len(evidence))},
    )


def run_news(task: AgentTask) -> Any:  # noqa: F821 - 类型在运行时导入
    from store.db import connect

    event_id = task.params.get("event_id")
    if not event_id:
        raise ValueError("news agent 需要 task.params['event_id']")
    db_path = task.params.get("db_path") or (ROOT / "database" / "research.db")
    conn = connect(db_path)
    try:
        return to_report(conn, event_id, as_of=task.as_of, run_id=task.params.get("news_run_id"))
    finally:
        conn.close()


register(
    AgentSpec(
        name="news",
        version="v0",
        run=run_news,
        conclusion_schema=None,
        description="公告事件分析（读取已存储的 v1/v2 分析结果）",
    )
)
