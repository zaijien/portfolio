"""综合推断的生成接口。

**职责边界**：这里只负责「把内容生产出来」，不负责判断它是否合规。
合规性由 combo/claim.py 与 combo/chain.py 在之后校验，LLM 无权决定自己是否违规。

默认合成器 `NullSynthesizer` 什么都不产出——这比用规则硬造一条 Inference 更诚实：
规则造出来的「综合判断」其实是 Python 在假装推理。
"""

from __future__ import annotations

from typing import Protocol

from combo.models import Claim

SYNTH_PROMPT_ID = "combo_synthesis"
SYNTH_PROMPT_VERSION = "v1"


class Synthesizer(Protocol):
    def __call__(self, *, claims: list[Claim], task, run_id: str, vocab_version: str) -> list[Claim]: ...


def null_synthesizer(*, claims, task, run_id: str, vocab_version: str) -> list[Claim]:
    """未启用 LLM 合成：不产生 Inference。"""
    return []


def make_unknown(
    *, run_id: str, subject_id: str, text: str, reason: str, agent_name: str = "orchestrator"
) -> Claim:
    """构造一条合法的 Unknown（C4 要求 reason 非空）。"""
    import uuid

    return Claim(
        claim_id=f"c-{uuid.uuid4().hex[:12]}",
        run_id=run_id,
        kind="unknown",
        produced_by=agent_name,
        agent_name=None,
        subject_id=subject_id,
        predicate="missing_information",
        text=text,
        reason=reason,
        mapping_status="mapped",
        conflict_eligible=False,
    )


class LlmSynthesizer:
    """用 LLM 生成 Inference / Unknown。

    输入只包含**可用 claims**（isolated=1 与来源被拒的已在 runner 中剔除），
    输出必须带 parents；不带 parents 的会被 C3 拒绝。
    """

    def __init__(self, adapter) -> None:
        self._adapter = adapter

    def __call__(self, *, claims, task, run_id: str, vocab_version: str) -> list[Claim]:
        import json

        from models.deepseek import load_prompt, parse_template, render_prompt

        usable = [c for c in claims if c.usable]
        if not usable:
            return []

        payload = [
            {
                "claim_id": c.claim_id,
                "kind": c.kind,
                "predicate": c.predicate,
                "text": c.text,
                "value": c.value,
                "polarity": c.polarity,
            }
            for c in usable
        ]
        prompt = load_prompt(SYNTH_PROMPT_ID, SYNTH_PROMPT_VERSION)
        parts = parse_template(prompt.template)
        user = render_prompt(parts.user, {
            "question": task.question,
            "as_of": task.as_of,
            "claims_json": json.dumps(payload, ensure_ascii=False, indent=2),
        })

        import httpx

        from models.base import ModelResponse  # noqa: F401

        # 复用适配器的 HTTP 通道，但这里只需要自由文本，因此直接走 _request
        raw = self._adapter._request([  # noqa: SLF001 - 合成器属于同一层
            {"role": "system", "content": parts.system},
            {"role": "user", "content": user},
        ])
        text = raw["choices"][0]["message"].get("content") or "{}"
        text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(text or "{}")

        out: list[Claim] = []
        import uuid

        for item in parsed.get("claims", []):
            kind = item.get("kind")
            if kind not in ("inference", "unknown"):
                continue
            parents = tuple(p for p in item.get("parents", []) if p in {c.claim_id for c in usable})
            out.append(
                Claim(
                    claim_id=f"c-{uuid.uuid4().hex[:12]}",
                    run_id=run_id,
                    kind=kind,
                    produced_by="orchestrator",
                    agent_name=None,
                    subject_id=item.get("subject_id") or usable[0].subject_id,
                    predicate=item.get("predicate") or "synthesis",
                    text=item.get("text") or "",
                    parents=parents if kind == "inference" else (),
                    reason=item.get("reason") if kind == "unknown" else None,
                    evidence=(),
                    evidence_linkage="none",
                    mapping_status="mapped",
                    conflict_eligible=False,
                )
            )
        return out
