"""Validate first-pass probability outputs on the frozen H3-003 development split."""

from __future__ import annotations

import argparse
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agents.news_agent import _flat, build_context
from agents.taxonomy import ALLOWED_EVENT_TYPES
from data_layer.pdf_text import extract
from main import _load_env, load_settings
from models.deepseek import ModelCallError, ModelOutputError, build_adapter, load_prompt, strip_fences
from scripts.announcement_segments import Segment, load_segments
from scripts.prepare_h3_samples import _announcement_path, cutoff_for_event, load_announcement_input
from store import repo
from store.timeutil import parse_ts
from web.server import DEFAULT_DB, connect


class Quotation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    claim: str = Field(min_length=1)
    quote: str = Field(min_length=8)
    locator: str = Field(min_length=1)


class ProbabilityDraftV3(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    event_type: str = Field(min_length=1)
    market_direction: Literal["up", "flat", "down", "unknown"]
    p_up: float = Field(ge=0, le=1)
    p_flat: float = Field(ge=0, le=1)
    p_down: float = Field(ge=0, le=1)
    self_confidence: float | None = Field(default=None, ge=0, le=1)
    horizon_days: Literal[5]
    magnitude: Literal["negligible", "small", "medium", "large"]
    evidence: list[Quotation]
    uncertainty: list[str] = Field(min_length=1)
    invalidation_conditions: list[str] = Field(min_length=1)
    info_sufficiency: Literal["sufficient", "insufficient"]
    needs_more_info: list[str]

    @model_validator(mode="after")
    def validate_consistency(self):
        if self.event_type not in ALLOWED_EVENT_TYPES:
            raise ValueError("公告类型不在分类表中")
        probabilities = {"up": self.p_up, "flat": self.p_flat, "down": self.p_down}
        if abs(sum(probabilities.values()) - 1) > 0.0200000001:
            raise ValueError("三类概率之和必须在 1 ± 0.02 内")
        if self.market_direction == "unknown":
            if max(self.p_up, self.p_down) > 0.35:
                raise ValueError("unknown 的 p_up 或 p_down 不能超过 0.35")
        elif max(probabilities.values()) - probabilities[self.market_direction] > 0.0200000001:
            raise ValueError("方向与最高概率不一致")
        if self.info_sufficiency == "insufficient" and not any(self.needs_more_info):
            raise ValueError("信息不足时必须说明缺少什么")
        if not any(len(text) >= 8 for text in self.invalidation_conditions) or not any(self.uncertainty):
            raise ValueError("必须提供具体的推翻条件与不确定性")
        if self.info_sufficiency == "sufficient" and not self.evidence:
            raise ValueError("信息充分的判断必须提供原文证据")
        return self


class SegmentCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    claim: str = Field(min_length=1)
    segment_id: str = Field(pattern=r"^p\d+-(?:x\d+|t\d+-r\d+)$")


class ProbabilityDraftV4(ProbabilityDraftV3):
    evidence: list[SegmentCitation] = Field(max_length=5)


def audit_segment_ids(draft: ProbabilityDraftV4, segments: dict[str, Segment]) -> list[str]:
    ids = [citation.segment_id for citation in draft.evidence]
    errors = [f"不存在的原文片段: {ref}" for ref in ids if ref not in segments]
    if len(ids) != len(set(ids)):
        errors.append("原文片段编号重复")
    return errors


def resolve_segment_citations(draft: ProbabilityDraftV4, segments: dict[str, Segment]) -> list[dict]:
    return [{
        "claim": citation.claim, "segment_id": citation.segment_id,
        "quote": segments[citation.segment_id].text, "locator": segments[citation.segment_id].locator,
    } for citation in draft.evidence]


def audit_quotes(draft: ProbabilityDraftV3, document: str) -> list[str]:
    normalized = _flat(document)
    return [f"第 {index} 条引文无法在输入原文定位"
            for index, evidence in enumerate(draft.evidence, 1)
            if len(quote := _flat(evidence.quote)) < 8 or quote not in normalized]


def diagnose_rejected_quotes(raw_text: str, document: str, full_text: str) -> list[dict]:
    try:
        payload = json.loads(strip_fences(raw_text))
    except ValueError:
        return []
    evidence = payload.get("evidence") if isinstance(payload, dict) else None
    if not isinstance(evidence, list):
        return []
    provided, complete = _flat(document), _flat(full_text)
    findings = []
    for index, entry in enumerate(evidence, 1):
        quote = entry.get("quote") if isinstance(entry, dict) else None
        if not isinstance(quote, str):
            continue
        normalized = _flat(quote)
        if len(normalized) < 8:
            status = "too_short"
        elif normalized in provided:
            status = "in_model_input"
        elif normalized in complete:
            status = "only_in_full_extracted_text"
        else:
            status = "not_in_extracted_text"
        findings.append({"index": index, "quote": quote, "status": status})
    return findings


def validate_cutoff(sample: dict):
    cutoff = parse_ts(sample["information_cutoff_at"])
    if cutoff.date().isoformat() != sample["publish_date"] or cutoff.date().isoformat() >= sample["window_start"]:
        raise ValueError(f"样本信息截止与窗口不一致: {sample['event_id']}")
    return cutoff


def evaluate_one(adapter, prompt, sample: dict, event: dict, *, diagnose: bool = False, segmented: bool = False) -> dict:
    cutoff = validate_cutoff(sample)
    if cutoff_for_event(event) != sample["information_cutoff_at"]:
        raise ValueError(f"公告时间与样本清单不一致: {sample['event_id']}")
    ctx = build_context(event, as_of=cutoff)
    metadata = {key: sample[key] for key in ("event_id", "information_cutoff_at", "text_sha256", "text_truncated")}
    if segmented:
        extracted, document, stats = load_segments(sample)
        segments = {segment.id: segment for segment in extracted}
        metadata.update(stats)
        schema = ProbabilityDraftV4
        check = lambda output: audit_segment_ids(output, segments)
    else:
        document = load_announcement_input(sample)
        schema = ProbabilityDraftV3
        check = lambda output: audit_quotes(output, document)
    try:
        draft, response = adapter.analyze(
            prompt, ctx, document, schema, post_validate=check,
        )
    except ModelOutputError as exc:
        rejected = {**metadata, "status": "output_rejected", "error": str(exc)[:500],
                    "raw_attempts": exc.raw_attempts}
        if diagnose:
            path = _announcement_path(sample["raw_path"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != sample["pdf_sha256"]:
                raise ValueError("诊断时公告 PDF 指纹不符")
            full = extract(path, max_pages=sample["pages_total"], max_chars=2_000_000)
            if hashlib.sha256(path.read_bytes()).hexdigest() != sample["pdf_sha256"]:
                raise ValueError("诊断期间公告 PDF 已变更")
            rejected["full_extraction_truncated"] = full.truncated
            rejected["quote_diagnosis"] = diagnose_rejected_quotes(exc.raw_attempts[-1], document, full.text)
        return rejected
    except ModelCallError as exc:
        return {**metadata, "status": "provider_failed", "error": str(exc)[:500]}
    output = draft.model_dump()
    if segmented:
        output["evidence"] = resolve_segment_citations(draft, segments)
    return {
        **metadata, "status": "passed", "output": output,
        "quote_count": len(draft.evidence), "tokens_in": response.tokens_in,
        "tokens_out": response.tokens_out, "cost_usd_estimate": response.cost_usd,
        "model_version": response.model_version,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--recheck-rejected", type=Path, help="只复跑已拒绝的开发样本并定位引文差异")
    parser.add_argument("--segment-evidence", action="store_true", help="用编号片段替代自由摘引")
    args = parser.parse_args()
    if args.recheck_rejected and args.segment_evidence:
        parser.error("失败复现必须使用原有证据口径")
    manifest_bytes = args.manifest.read_bytes()
    manifest = json.loads(manifest_bytes)
    samples = [row for row in manifest["model_inputs"] if row["split"] == "development"]
    if not samples or len({row["event_id"] for row in samples}) != len(samples):
        raise ValueError("开发集为空或事件重复")
    prompt = load_prompt("event_probability", "v4" if args.segment_evidence else "v3")
    fingerprint = hashlib.sha256(manifest_bytes).hexdigest()
    if args.recheck_rejected:
        prior = json.loads(args.recheck_rejected.read_bytes())
        if prior["manifest_sha256"] != fingerprint or prior["prompt_hash"] != prompt.template_hash:
            raise ValueError("样本清单或提示词已变更，无法按相同条件复现")
        rejected_ids = {row["event_id"] for row in prior["rows"] if row["status"] == "output_rejected"}
        samples = [row for row in samples if row["event_id"] in rejected_ids]
        if not samples or len(samples) != len(rejected_ids):
            raise ValueError("原报告的拒绝项不全属于开发集")
    report = {"manifest_sha256": fingerprint,
              "prompt_hash": prompt.template_hash,
              "schema": (ProbabilityDraftV4 if args.segment_evidence else ProbabilityDraftV3).__name__,
              "split": "development", "planned": len(samples), "rows": []}
    for sample in samples:
        validate_cutoff(sample)
    if args.live:
        with connect(DEFAULT_DB) as conn:
            events = {sample["event_id"]: repo.get_event(conn, sample["event_id"]) for sample in samples}
        if any(event is None for event in events.values()):
            raise ValueError("样本公告缺失")
        settings = load_settings()
        settings["llm"].update(cache_enabled=False, max_retries=0, timeout_seconds=45, thinking="disabled")
        adapter = build_adapter(settings, _load_env())
        if args.recheck_rejected and prior.get("model_id") != adapter.model_id:
            raise ValueError("模型配置已变更，无法按相同条件复现")
        report["model_id"] = adapter.model_id
        def run(sample: dict) -> dict:
            return evaluate_one(adapter, prompt, sample, events[sample["event_id"]],
                                diagnose=bool(args.recheck_rejected), segmented=args.segment_evidence)

        first = run(samples[0])
        report["rows"].append(first)
        if first["status"] != "provider_failed":
            with ThreadPoolExecutor(max_workers=3) as pool:
                report["rows"].extend(pool.map(run, samples[1:]))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
