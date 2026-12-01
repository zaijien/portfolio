"""run_combo()：并发调用专业 Agent → 隔离 → 抽取 → 校验 → 关系 → 聚合 → 持久化。

状态机与审计：
  - 每次 status 变化由触发器写入事件表（同一事务，天然原子）；
  - 终态（completed/partial/failed）不再打开，重跑必须新建 run_id。
"""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any, Callable

from agents.contract import AgentReport, AgentTask
from agents.orchestrator import run_agent
from combo.chain import validate_chains
from combo.claim import extract_claims, validate_claim
from combo.models import Claim, ComboResult, ComboTask, Relation, SubtaskResult
from combo.predicates import Vocabulary
from combo.relations import detect_conflicts, detect_evidence_duplicates
from combo.subject import DbSubjectResolver
from combo.synth import Synthesizer, null_synthesizer
from store.timeutil import iso_ts, now

CONTRACT_VERSION = "v0"
_TERMINAL = ("completed", "partial", "failed")


# ---------------------------------------------------------------------------
# 状态聚合（真值表）
# ---------------------------------------------------------------------------


def aggregate_status(
    subtasks: list[SubtaskResult],
    *,
    required_capabilities: list[str],
    usable_claims: int,
) -> tuple[str, list[str], list[str]]:
    """返回 (status, missing_capabilities, quarantined_capabilities)。"""
    if any(s.status in ("pending", "running") for s in subtasks):
        return "running", [], []

    ok_caps = {s.capability for s in subtasks if s.status == "completed" and s.outcome_kind == "ok"}
    quarantined = [s.capability for s in subtasks if s.outcome_kind == "quarantined_as_of"]
    missing = [cap for cap in required_capabilities if cap not in ok_caps]

    if usable_claims == 0:
        return "failed", missing, quarantined
    if not missing and not quarantined and all(
        s.status == "completed" and s.outcome_kind == "ok" for s in subtasks
    ):
        return "completed", [], []
    return "partial", missing, quarantined


# ---------------------------------------------------------------------------
# 子任务执行
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def run_combo(
    conn: Any,
    task: ComboTask,
    *,
    synthesizer: Synthesizer = null_synthesizer,
    agent_runner: Callable[[str, AgentTask], AgentReport] = run_agent,
    max_workers: int = 4,
    params: dict[str, Any] | None = None,
    calendar: list[str] | None = None,
    calendar_version: str = "unavailable",
    subject_resolver: Any = None,
) -> ComboResult:
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    vocab = Vocabulary.load(conn)
    if subject_resolver is None:
        subject_resolver = DbSubjectResolver(conn)
    from quant.calendar_source import market_of
    from quant.coverage import bind_coverage, find_manifest
    from quant.market import MarketRequestScope
    from store.repo import latest_prediction_run

    event = conn.execute("SELECT stock_code FROM event WHERE event_id=?", (task.event_id,)).fetchone()
    if (event and market_of(event["stock_code"]) != "SSE") or (
        task.subject_instrument_id and task.subject_instrument_id.startswith(("CN_STOCK_SZSE_", "CN_STOCK_BSE_"))
    ):
        calendar, calendar_version = None, "unavailable"
    coverage = bind_coverage(
        find_manifest("SSE"), calendar or [], calendar_version,
        calendar_id="SSE", source_secid="1.000001",
    )
    market_scope = MarketRequestScope()
    news_run_id = (
        (params or {}).get("news_run_id") or latest_prediction_run(conn, task.event_id, task.as_of)
        if task.event_id else None
    )
    params = {
        "contract_version": CONTRACT_VERSION,
        "parser_version": "combo-1",
        "defaults_applied": {"evidence_type": "text", "computation": None},
        "calendar_version": calendar_version,
        "eps_abs": 1e-9,
        "eps_rel": 1e-9,
        **(params or {}),
    }
    if news_run_id:
        params["news_run_id"] = news_run_id

    conn.execute(
        """
        INSERT INTO combo_run (run_id, logical_task_id, as_of, question,
                               subject_instrument_id, event_id, required_capabilities_json,
                               status, contract_version, params_json, notes_json, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            run_id, task.logical_task_id, task.as_of, task.question,
            task.subject_instrument_id, task.event_id,
            json.dumps(task.required_capabilities, ensure_ascii=False),
            "pending", CONTRACT_VERSION,
            json.dumps(params, ensure_ascii=False), json.dumps({}, ensure_ascii=False),
            iso_ts(now()),
        ),
    )

    subtasks: list[SubtaskResult] = []
    for agent_name in task.agents:
        subtask = SubtaskResult(
            subtask_id=f"st-{uuid.uuid4().hex[:12]}",
            agent_name=agent_name,
            capability=agent_name,
            status="pending",
            outcome_kind=None,
            as_of=task.as_of,
        )
        conn.execute(
            """
            INSERT INTO combo_subtask (subtask_id, run_id, agent_name, agent_version, capability,
                                       status, outcome_kind, as_of, started_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (subtask.subtask_id, run_id, agent_name, None, subtask.capability,
             "pending", None, subtask.as_of, iso_ts(now())),
        )
        subtasks.append(subtask)
    conn.commit()

    _set_status(conn, run_id, "running")

    # 4) 并发调用
    def invoke(agent_name: str) -> tuple[str, Any]:
        try:
            params: dict[str, Any] = {}
            if task.event_id:
                params["event_id"] = task.event_id
                if news_run_id:
                    params["news_run_id"] = news_run_id
            if task.subject_instrument_id:
                # 仅作为**输入**告诉 Agent 分析哪个标的；
                # claim 的主体仍必须由 Agent 自己给出 subject_hint 再经解析器确定。
                params["subject_instrument_id"] = task.subject_instrument_id
            with market_scope.activate(task.as_of):
                report = agent_runner(
                    agent_name,
                    AgentTask(task_id=f"{task.logical_task_id}:{agent_name}",
                              as_of=task.as_of, params=params),
                )
            return agent_name, report
        except Exception as exc:  # noqa: BLE001
            return agent_name, exc

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = dict(pool.map(invoke, task.agents))
    if market_scope.shared_requests:
        _add_note(conn, run_id, "market_request_reuse", {"shared_requests": market_scope.shared_requests})

    # 5) 判定 outcome + T1
    for subtask in subtasks:
        outcome = results.get(subtask.agent_name)
        if isinstance(outcome, Exception):
            subtask.status, subtask.outcome_kind = "failed", "failed_to_run"
            subtask.error = f"{type(outcome).__name__}: {str(outcome)[:200]}"
        elif not isinstance(outcome, AgentReport):
            subtask.status, subtask.outcome_kind = "failed", "failed_to_run"
            subtask.error = f"返回类型不是 AgentReport: {type(outcome).__name__}"
        else:
            subtask.report = outcome
            subtask.status, subtask.outcome_kind = "completed", "ok"
            if outcome.as_of != task.as_of:
                subtask.status, subtask.outcome_kind = "partial", "quarantined_as_of"
                subtask.error = f"as_of 不一致: {outcome.as_of} != {task.as_of}"

        conn.execute(
            "UPDATE combo_subtask SET status=?, outcome_kind=?, report_json=?, error_message=?, "
            "finished_at=? WHERE subtask_id=?",
            (
                subtask.status, subtask.outcome_kind,
                outcome.model_dump_json() if isinstance(outcome, AgentReport) else None,
                subtask.error, iso_ts(now()), subtask.subtask_id,
            ),
        )
    conn.commit()

    # 6) 抽取 claims（隔离报告的 claim 标 isolated=1）
    all_claims: list[Claim] = []
    for subtask in subtasks:
        if not isinstance(subtask.report, AgentReport):
            continue
        claims = extract_claims(
            subtask.report, run_id=run_id, task=task, vocab=vocab,
            subtask_id=subtask.subtask_id,
            calendar=calendar, calendar_version=calendar_version,
            subject_resolver=subject_resolver,
            coverage=coverage,
        )
        if subtask.outcome_kind == "quarantined_as_of":
            claims = [_with_isolated(c) for c in claims]
        all_claims.extend(claims)

    # 7) 合成（只喂可用 claim）
    synth_input = [c for c in all_claims if c.usable]
    try:
        synthetic = synthesizer(
            claims=synth_input, task=task, run_id=run_id, vocab_version=vocab.version
        )
    except Exception as exc:  # noqa: BLE001 - 合成失败不阻断，但要记录
        synthetic = []
        _add_note(conn, run_id, "synthesis_error",
                  {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})

    # 8) 校验（C1–C4 / C10 / C11）
    known = {c.claim_id for c in all_claims} | {c.claim_id for c in synthetic}
    rejected: list[tuple[Claim, list[str]]] = []
    accepted: list[Claim] = []
    for claim in all_claims + synthetic:
        problems = validate_claim(claim, run_id=run_id, known_claim_ids=known)
        if claim in synthetic:
            # 记录模型提议的原文与校验结论：被拒的也要留，
            # 否则「是否尝试过违规」无法验证。
            _add_note(conn, run_id, "synthesis_proposal", {
                "claim_id": claim.claim_id, "kind": claim.kind,
                "parents": list(claim.parents), "text": claim.text[:200],
                "accepted": not problems, "problems": problems,
            })
        if problems:
            rejected.append((claim, problems))
        else:
            accepted.append(claim)

    # 9) 引用链（C5/C6/C12）
    chain = validate_chains(
        accepted,
        subtask_by_agent={s.agent_name: s for s in subtasks},
    )
    blocked = chain.blocked()
    final_claims = [c for c in accepted if c.claim_id not in blocked]
    for claim_id in sorted(blocked):
        _add_note(conn, run_id, "chain_block", {
            "claim_id": claim_id, "problems": chain.problems.get(claim_id, []),
        })

    # 10) 关系
    relations = detect_conflicts(final_claims, vocab=vocab)
    relations.extend(detect_evidence_duplicates(final_claims))
    for subtask in subtasks:
        if subtask.outcome_kind == "quarantined_as_of":
            relations.append(Relation(
                kind="as_of_mismatch", claim_a=None, claim_b=None,
                detail={"agent": subtask.agent_name, "expected": task.as_of,
                        "actual": subtask.report.as_of if subtask.report else None},
            ))

    usable = [c for c in final_claims if c.usable]
    status, missing, quarantined = aggregate_status(
        subtasks, required_capabilities=task.required_capabilities, usable_claims=len(usable)
    )
    for capability in missing:
        relations.append(Relation(
            kind="missing_information", claim_a=None, claim_b=None,
            detail={"capability": capability},
        ))

    # 12) 持久化
    for claim in final_claims:
        conn.execute(
            """
            INSERT INTO combo_claim (
                claim_id, run_id, agent_name, kind, produced_by, subject_id, predicate,
                predicate_original, value_json, unit, measurement_basis, time_window,
                text, polarity, parents_json, evidence_json, evidence_linkage, reason,
                isolated, mapping_status, mapped_vocab_version, conflict_eligible, notes, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                claim.claim_id, run_id, claim.agent_name, claim.kind, claim.produced_by,
                claim.subject_id, claim.predicate, claim.predicate_original,
                json.dumps({"value": claim.value}, ensure_ascii=False) if claim.value is not None else None,
                claim.unit, claim.measurement_basis, claim.time_window,
                claim.text, claim.polarity,
                json.dumps(list(claim.parents), ensure_ascii=False),
                json.dumps([_evidence_dict(ref) for ref in claim.evidence], ensure_ascii=False),
                claim.evidence_linkage, claim.reason, 1 if claim.isolated else 0,
                claim.mapping_status, claim.mapped_vocab_version,
                1 if claim.conflict_eligible else 0, _claim_notes(claim), iso_ts(now()),
            ),
        )
    for relation in relations:
        conn.execute(
            """
            INSERT INTO combo_relation (relation_id, run_id, kind, claim_a, claim_b,
                                        detail_json, created_at)
            VALUES (?,?,?,?,?,?,?)
            """,
            (f"r-{uuid.uuid4().hex[:12]}", run_id, relation.kind, relation.claim_a,
             relation.claim_b, json.dumps(relation.detail, ensure_ascii=False), iso_ts(now())),
        )

    degradation = None
    if status == "partial":
        reasons = []
        if missing:
            reasons.append(f"缺失能力 {missing}")
        if quarantined:
            reasons.append(f"as_of 隔离 {quarantined}")
        if rejected:
            reasons.append(f"{len(rejected)} 条 claim 未通过校验")
        degradation = "；".join(reasons) or "结果不完整"
    elif status == "failed":
        degradation = "无可用 claim"

    conn.execute(
        "UPDATE combo_run SET status=?, finished_at=? WHERE run_id=?",
        (status, iso_ts(now()), run_id),
    )
    if degradation:
        _add_note(conn, run_id, "degradation", {"reason": degradation})
    conn.commit()

    # 13) 一致性自检：事件表终态 == combo_run.status
    row = conn.execute(
        "SELECT to_status FROM combo_run_status_event WHERE run_id=? "
        "ORDER BY occurred_at DESC, rowid DESC LIMIT 1", (run_id,)
    ).fetchone()
    current = conn.execute("SELECT status FROM combo_run WHERE run_id=?", (run_id,)).fetchone()
    if row is None or current is None or row["to_status"] != current["status"]:
        raise RuntimeError(
            f"状态审计不一致：事件表={row['to_status'] if row else None}, "
            f"combo_run={current['status'] if current else None}"
        )

    for claim, problems in rejected:
        _add_note(conn, run_id, "rejection",
                  {"claim_id": claim.claim_id, "problems": problems})
    conn.commit()

    return ComboResult(
        run_id=run_id,
        logical_task_id=task.logical_task_id,
        status=status,
        claims=final_claims,
        relations=relations,
        subtasks=subtasks,
        missing_capabilities=missing,
        quarantined_capabilities=quarantined,
        rejected_claims=len(rejected),
        degradation_reason=degradation,
    )


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _with_isolated(claim: Claim) -> Claim:
    from dataclasses import replace

    return replace(claim, isolated=True)


def _claim_notes(claim: Claim) -> str | None:
    """把结构化解析结果并入 notes（combo_claim 暂无这些列，避免信息丢失）。"""
    payload: dict[str, Any] = {}
    if claim.notes:
        try:
            loaded = json.loads(claim.notes)
            if isinstance(loaded, dict):
                payload.update(loaded)
        except (ValueError, TypeError):
            payload["raw_notes"] = claim.notes
    if claim.structure_check != "absent":
        payload["structure_check"] = claim.structure_check
    if claim.comparison:
        payload["comparison"] = claim.comparison
    if claim.resolved_window:
        payload["resolved_window"] = claim.resolved_window
    if claim.measurement_basis_source:
        payload["basis_source"] = claim.measurement_basis_source
    if claim.value_unit_suspicious:
        payload["value_unit_suspicious"] = True
    if claim.evidence_ids:
        payload["evidence_ids"] = list(claim.evidence_ids)
    if claim.subject_status != "resolved":
        payload["subject_status"] = claim.subject_status
    if claim.subject_hint:
        payload["subject_hint"] = claim.subject_hint
    if claim.subject_reason:
        payload["subject_reason"] = claim.subject_reason
    return json.dumps(payload, ensure_ascii=False) if payload else None


def _evidence_dict(ref) -> dict[str, Any]:
    data = asdict(ref)
    if data.get("computation"):
        data["computation"] = asdict(ref.computation)
    return data


def _add_note(conn: Any, run_id: str, kind: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO combo_run_note (note_id, run_id, kind, detail_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (f"n-{uuid.uuid4().hex[:12]}", run_id, kind,
         json.dumps(detail, ensure_ascii=False), iso_ts(now())),
    )


def _set_status(conn: Any, run_id: str, status: str) -> None:
    conn.execute("UPDATE combo_run SET status=? WHERE run_id=?", (status, run_id))
    conn.commit()


def reconcile(conn: Any, *, older_than_minutes: int = 30) -> int:
    """把卡在 running 的 run 标为 failed（进程崩溃后的收尾）。"""
    rows = conn.execute(
        "SELECT run_id FROM combo_run WHERE status='running' "
        "AND created_at <= strftime('%Y-%m-%dT%H:%M:%S+08:00', 'now', '+8 hours', ?)",
        (f"-{older_than_minutes} minutes",),
    ).fetchall()
    count = 0
    for row in rows:
        conn.execute(
            "UPDATE combo_run SET status='failed', finished_at=? WHERE run_id=?",
            (iso_ts(now()), row["run_id"]),
        )
        _add_note(conn, row["run_id"], "reconcile", {"reason": "进程中断，状态收尾为 failed"})
        count += 1
    conn.commit()
    return count
