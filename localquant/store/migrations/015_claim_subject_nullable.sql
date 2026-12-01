-- =============================================================================
-- 015 combo_claim.subject_id 允许 NULL
--
-- 与设计冲突：
--   设计 §2.3 规定「主体无法解析时留空（NULL），不参与主体级比较」，
--   但 010 建表时写的是 `subject_id TEXT NOT NULL`。
--   实现时 claim 抽不到主体就写不进去，只能被迫编一个假主体
--   （例如 event:<id>），而这恰恰是设计明令禁止的默认行为。
--
-- 处理：重建 combo_claim，把 subject_id 改为可空；数据原样搬移，
--       索引与触发器全部重建。apply_migrations 已在迁移期关闭外键。
-- =============================================================================

DROP TRIGGER IF EXISTS trg_combo_claim_only_mapping;
DROP TRIGGER IF EXISTS trg_combo_claim_mapping_audit;
DROP TRIGGER IF EXISTS trg_combo_claim_no_delete;

ALTER TABLE combo_claim RENAME TO combo_claim_old;

CREATE TABLE combo_claim (
    claim_id        TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES combo_run(run_id),
    agent_name      TEXT,
    kind            TEXT NOT NULL CHECK (kind IN
                      ('fact','analysis','inference','unknown')),
    produced_by     TEXT NOT NULL,

    -- 主体可空：解析不到就留空，不编造
    subject_id      TEXT,
    predicate       TEXT NOT NULL,
    predicate_original TEXT,
    value_json      TEXT,
    unit            TEXT,
    measurement_basis TEXT,
    time_window     TEXT,

    text            TEXT NOT NULL,
    polarity        TEXT CHECK (polarity IN ('positive','negative','neutral','na')),
    parents_json    TEXT NOT NULL DEFAULT '[]',
    evidence_json   TEXT NOT NULL DEFAULT '[]',
    evidence_linkage TEXT NOT NULL DEFAULT 'none'
                     CHECK (evidence_linkage IN ('exact','report_level','none')),
    reason          TEXT,
    isolated        INTEGER NOT NULL DEFAULT 0 CHECK (isolated IN (0,1)),

    mapping_status    TEXT NOT NULL DEFAULT 'mapped'
                      CHECK (mapping_status IN ('mapped','unmapped')),
    mapped_vocab_version TEXT,
    conflict_eligible INTEGER NOT NULL DEFAULT 1 CHECK (conflict_eligible IN (0,1)),
    notes           TEXT,
    created_at      TEXT NOT NULL,

    CHECK (kind <> 'fact' OR produced_by <> 'orchestrator'),
    CHECK (kind <> 'unknown' OR (reason IS NOT NULL AND length(trim(reason)) > 0)),
    CHECK (kind <> 'inference' OR parents_json <> '[]'),
    CHECK (json_valid(parents_json)),
    CHECK (json_valid(evidence_json)),
    CHECK (value_json IS NULL OR json_valid(value_json)),
    CHECK (mapping_status <> 'unmapped' OR conflict_eligible = 0),
    -- 主体未知时不得声称可参与主体级比较
    CHECK (subject_id IS NOT NULL OR conflict_eligible = 0)
);

INSERT INTO combo_claim (
    claim_id, run_id, agent_name, kind, produced_by, subject_id, predicate,
    predicate_original, value_json, unit, measurement_basis, time_window,
    text, polarity, parents_json, evidence_json, evidence_linkage, reason,
    isolated, mapping_status, mapped_vocab_version, conflict_eligible, notes, created_at
)
SELECT
    claim_id, run_id, agent_name, kind, produced_by, subject_id, predicate,
    predicate_original, value_json, unit, measurement_basis, time_window,
    text, polarity, parents_json, evidence_json, evidence_linkage, reason,
    isolated, mapping_status, mapped_vocab_version,
    -- 历史数据里若主体存在旧式 event:/agent: 占位，不在此处改写（append-only 精神）；
    -- 只保证新数据不再产生这种占位。
    conflict_eligible, notes, created_at
FROM combo_claim_old;

DROP TABLE combo_claim_old;

CREATE INDEX idx_combo_claim_cmp ON combo_claim (run_id, subject_id, predicate);
CREATE INDEX idx_combo_claim_iso ON combo_claim (run_id, isolated);

CREATE TRIGGER trg_combo_claim_only_mapping
BEFORE UPDATE ON combo_claim
FOR EACH ROW
WHEN NEW.claim_id IS NOT OLD.claim_id
  OR NEW.run_id IS NOT OLD.run_id
  OR NEW.kind IS NOT OLD.kind
  OR NEW.produced_by IS NOT OLD.produced_by
  OR NEW.agent_name IS NOT OLD.agent_name
  OR NEW.subject_id IS NOT OLD.subject_id
  OR NEW.predicate_original IS NOT OLD.predicate_original
  OR NEW.text IS NOT OLD.text
  OR NEW.parents_json IS NOT OLD.parents_json
  OR NEW.evidence_json IS NOT OLD.evidence_json
  OR NEW.reason IS NOT OLD.reason
  OR NEW.value_json IS NOT OLD.value_json
  OR NEW.isolated IS NOT OLD.isolated
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'combo_claim 只允许更新映射相关列');
END;

CREATE TRIGGER trg_combo_claim_mapping_audit
AFTER UPDATE OF mapping_status ON combo_claim
FOR EACH ROW
WHEN NEW.mapping_status IS NOT OLD.mapping_status
BEGIN
    INSERT INTO claim_mapping_event
        (event_id, claim_id, from_status, to_status, from_predicate, to_predicate,
         vocab_version, actor, occurred_at)
    VALUES (lower(hex(randomblob(8))), NEW.claim_id, OLD.mapping_status, NEW.mapping_status,
            OLD.predicate, NEW.predicate, NEW.mapped_vocab_version, 'system',
            strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
END;

CREATE TRIGGER trg_combo_claim_no_delete
BEFORE DELETE ON combo_claim
BEGIN SELECT RAISE(ABORT,'combo_claim 不可删除'); END;
