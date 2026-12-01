"""Opt-in joint event probability, emitted as a traceable Combo inference."""

from __future__ import annotations

import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agents.contract import PredictionClaim
from agents.news_agent import build_context
from combo.models import Claim
from models.deepseek import load_prompt
from quant.calendar_source import load_calendar_source, market_of
from quant.windows import forward_window
from store import repo
from store.timeutil import parse_ts


class JointDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    market_before: str = Field(min_length=1)
    announcement_effect: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    market_direction: Literal["up", "flat", "down", "unknown"]
    p_up: float = Field(ge=0, le=1)
    p_flat: float = Field(ge=0, le=1)
    p_down: float = Field(ge=0, le=1)
    parents: list[str] = Field(min_length=2)
    uncertainty: list[str] = Field(min_length=1)
    invalidation_conditions: list[str] = Field(min_length=1)


def validate_draft(draft: JointDraft, sources: dict[str, str]) -> list[str]:
    parents = set(draft.parents)
    if len(parents) != len(draft.parents) or not parents <= sources.keys():
        return ["parents 存在重复或来源不在输入中"]
    if {sources[parent] for parent in parents} != {"news", "market"}:
        return ["必须同时引用 News 和 Market"]
    try:
        PredictionClaim(
            subject="event-stock", metric="window_absolute_return", horizon_days=5,
            direction=draft.market_direction, p_up=draft.p_up, p_flat=draft.p_flat, p_down=draft.p_down,
            calibration="uncalibrated", falsification=draft.invalidation_conditions,
        )
    except ValueError as error:
        return [str(error)]
    if not all(draft.uncertainty) or not all(draft.invalidation_conditions):
        return ["不确定性和推翻条件不可为空"]
    return []


class JointEventSynthesizer:
    def __init__(self, adapter, *, event: dict, news_run_id: str, cutoff: str, window,
                 announcement_evidence: list[dict]) -> None:
        self.adapter = adapter
        self.event = event
        self.news_run_id = news_run_id
        self.cutoff = cutoff
        self.window = window
        self.announcement_evidence = announcement_evidence
        self.prompt = load_prompt("combo_joint_forecast", "v1")

    @classmethod
    def for_task(cls, adapter, conn, task, *, news_run_id: str | None = None):
        if not task.event_id or not {"news", "market"} <= set(task.agents):
            raise ValueError("联合预测需要公告编号，并指定 news 和 market 两个 Agent")
        event = repo.get_event(conn, task.event_id)
        if not event:
            raise ValueError("公告不存在")
        run_id = news_run_id or repo.latest_prediction_run(conn, task.event_id, task.as_of)
        prediction = conn.execute(
            "SELECT information_cutoff_at, evidence_json FROM prediction WHERE event_id=? AND run_id=?",
            (task.event_id, run_id),
        ).fetchone()
        cutoff = prediction["information_cutoff_at"] if prediction else None
        if not cutoff or parse_ts(cutoff) > parse_ts(task.as_of):
            raise ValueError("联合预测需要有效且不晚于任务时间的公告信息截止")
        evidence = [
            {key: item.get(key) for key in ("quote", "locator", "source_url")}
            for item in json.loads(prediction["evidence_json"] or "[]")
            if item.get("quote_locatable") is True and item.get("quote") and item.get("locator")
        ]
        if not evidence:
            raise ValueError("联合预测需要已有可定位的公告原文证据")
        source = load_calendar_source(market_of(event["stock_code"]) or "<unknown>")
        if not source.verified or source.calendar is None:
            raise ValueError("联合预测需要已核验的交易日历")
        window = forward_window(event_date=event["publish_date"], horizon=5, calendar=source.calendar.dates,
                                calendar_version=source.version, coverage=source.coverage)
        if window.status != "valid":
            raise ValueError(f"联合预测窗口未核验：{window.reason}")
        return cls(adapter, event=event, news_run_id=run_id, cutoff=cutoff, window=window,
                   announcement_evidence=evidence)

    def __call__(self, *, claims, task, run_id: str, vocab_version: str) -> list[Claim]:
        usable = [
            claim for claim in claims if claim.usable and claim.kind in ("fact", "analysis")
            and (claim.produced_by == "market"
                 or (claim.produced_by == "news" and claim.predicate == "announcement_excerpt"))
        ]
        sources = {claim.claim_id: claim.produced_by for claim in usable}
        if set(sources.values()) != {"news", "market"}:
            raise ValueError("缺少公告判断或固定市场快照判断，未生成联合预测")
        subject = f"CN_STOCK_SSE_{self.event['stock_code']}"
        ctx = build_context(self.event, as_of=parse_ts(self.cutoff))
        payload = [{"claim_id": c.claim_id, "agent": c.produced_by, "subject": c.subject_id,
                    "text": c.text, "value": c.value, "unit": c.unit} for c in usable]
        draft, response = self.adapter.analyze(
            self.prompt, ctx, "", JointDraft,
            template_vars={"subject": subject, "information_cutoff": self.cutoff,
                           "window_start": self.window.start, "window_end": self.window.end,
                           "claims_json": json.dumps(payload, ensure_ascii=False),
                           "announcement_evidence": json.dumps(self.announcement_evidence, ensure_ascii=False)},
            post_validate=lambda result: validate_draft(result, sources),
        )
        problems = validate_draft(draft, sources)
        if problems:
            raise ValueError("；".join(problems))
        body = {**draft.model_dump(), "calibration": "uncalibrated",
                "window_start": self.window.start, "window_end": self.window.end,
                "calendar_version": self.window.calendar_version,
                "information_cutoff": self.cutoff, "news_run_id": self.news_run_id,
                "model_id": response.model_id, "prompt_hash": self.prompt.template_hash,
                "inputs": payload, "announcement_evidence": self.announcement_evidence}
        return [Claim(
            claim_id=f"c-{uuid4().hex[:12]}", run_id=run_id, kind="inference",
            produced_by="orchestrator", subject_id=subject, predicate="synthesis",
            text=f"联合预测（未校准）{self.window.start} 至 {self.window.end}："
                 f"涨 {draft.p_up:.0%}／平 {draft.p_flat:.0%}／跌 {draft.p_down:.0%}。{draft.rationale}",
            parents=tuple(draft.parents), conflict_eligible=False,
            notes=json.dumps({"joint_forecast": body}, ensure_ascii=False),
        )]
