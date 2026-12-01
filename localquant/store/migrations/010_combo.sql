-- =============================================================================
-- 010 多 Agent 协作 V1（MILESTONE-01）
--
-- 依据：docs/MILESTONE-01-实施计划.md v1.1
--
-- 核心约束（由触发器强制，不依赖开发者记得写日志）：
--   1. 原始 Claim 内容完全 append-only；只有映射相关的 5 列可更新
--   2. Run / Subtask 状态可迁移，但每次迁移必须留痕（含初始状态）
--   3. Relation 与各类事件表完全 append-only
--   4. 关系表 claim 引用有外键；predicate 存在性与 predicate 关系分离
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. 组合执行
-- ---------------------------------------------------------------------------
CREATE TABLE combo_run (
    run_id                  TEXT PRIMARY KEY,
    logical_task_id         TEXT NOT NULL,
    as_of                   TEXT NOT NULL,
    question                TEXT NOT NULL,
    subject_instrument_id   TEXT REFERENCES security(instrument_id),
    event_id                TEXT REFERENCES event(event_id),
    required_capabilities_json TEXT NOT NULL DEFAULT '[]',
    status                  TEXT NOT NULL CHECK (status IN
                              ('pending','running','completed','partial','failed')),
    contract_version        TEXT NOT NULL,
    params_json             TEXT NOT NULL DEFAULT '{}',
    notes_json              TEXT NOT NULL DEFAULT '{}',
    created_at              TEXT NOT NULL,
    finished_at             TEXT,
    CHECK (length(as_of) = 25 AND as_of GLOB '????-??-??T??:??:??+08:00'),
    CHECK (json_valid(params_json)),
    CHECK (json_valid(notes_json)),
    CHECK (json_valid(required_capabilities_json))
);
CREATE INDEX idx_combo_run_logical ON combo_run (logical_task_id, created_at);
CREATE INDEX idx_combo_run_status  ON combo_run (status);

CREATE TABLE combo_run_status_event (
    event_id    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES combo_run(run_id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    reason      TEXT,
    occurred_at TEXT NOT NULL
);
CREATE INDEX idx_combo_run_status_event ON combo_run_status_event (run_id, occurred_at);

CREATE TABLE combo_subtask (
    subtask_id     TEXT PRIMARY KEY,
    run_id         TEXT NOT NULL REFERENCES combo_run(run_id),
    agent_name     TEXT NOT NULL,
    agent_version  TEXT,
    capability     TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                     ('pending','running','completed','partial','failed')),
    outcome_kind   TEXT CHECK (outcome_kind IN
                     ('ok','failed_to_run','incomplete_output',
                      'contract_violation','quarantined_as_of')),
    as_of          TEXT NOT NULL,
    report_json    TEXT,
    error_message  TEXT,
    started_at     TEXT,
    finished_at    TEXT,
    UNIQUE (run_id, agent_name, capability),
    CHECK (status <> 'completed' OR outcome_kind = 'ok'),
    CHECK (report_json IS NULL OR json_valid(report_json))
);
CREATE INDEX idx_combo_subtask_run ON combo_subtask (run_id, status);

CREATE TABLE combo_subtask_status_event (
    event_id    TEXT PRIMARY KEY,
    subtask_id  TEXT NOT NULL REFERENCES combo_subtask(subtask_id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    reason      TEXT,
    occurred_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 2. 词表：predicate 注册表 与 predicate 关系表**分离**
-- ---------------------------------------------------------------------------
CREATE TABLE predicate_definition (
    predicate     TEXT PRIMARY KEY,
    description   TEXT NOT NULL,
    vocab_version TEXT NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at    TEXT NOT NULL
);

CREATE TABLE predicate_relation (
    predicate_a TEXT NOT NULL REFERENCES predicate_definition(predicate),
    predicate_b TEXT NOT NULL REFERENCES predicate_definition(predicate),
    relation    TEXT NOT NULL CHECK (relation IN ('unrelated','layered','same_dimension')),
    note        TEXT,
    PRIMARY KEY (predicate_a, predicate_b),
    -- 对称性：入库时按字典序规范化，杜绝「顺序不同结果不同」
    CHECK (predicate_a < predicate_b)
);

-- ---------------------------------------------------------------------------
-- 3. Claim
-- ---------------------------------------------------------------------------
CREATE TABLE combo_claim (
    claim_id        TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES combo_run(run_id),
    agent_name      TEXT,
    kind            TEXT NOT NULL CHECK (kind IN
                      ('fact','analysis','inference','unknown')),
    produced_by     TEXT NOT NULL,

    subject_id      TEXT NOT NULL,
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
    CHECK (mapping_status <> 'unmapped' OR conflict_eligible = 0)
);
CREATE INDEX idx_combo_claim_cmp ON combo_claim (run_id, subject_id, predicate);
CREATE INDEX idx_combo_claim_iso ON combo_claim (run_id, isolated);

CREATE TABLE claim_mapping_event (
    event_id       TEXT PRIMARY KEY,
    claim_id       TEXT NOT NULL REFERENCES combo_claim(claim_id),
    from_status    TEXT NOT NULL,
    to_status      TEXT NOT NULL,
    from_predicate TEXT,
    to_predicate   TEXT,
    vocab_version  TEXT,
    actor          TEXT NOT NULL,
    occurred_at    TEXT NOT NULL
);
CREATE INDEX idx_claim_mapping_claim ON claim_mapping_event (claim_id, occurred_at);

-- ---------------------------------------------------------------------------
-- 4. 关系
-- ---------------------------------------------------------------------------
CREATE TABLE combo_relation (
    relation_id TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES combo_run(run_id),
    kind        TEXT NOT NULL CHECK (kind IN
                  ('fact_conflict','metric_conflict','analysis_conflict',
                   'apparent_conflict','evidence_duplicate','as_of_mismatch',
                   'missing_information')),
    claim_a     TEXT REFERENCES combo_claim(claim_id),
    claim_b     TEXT REFERENCES combo_claim(claim_id),
    detail_json TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    CHECK (json_valid(detail_json)),
    CHECK (kind = 'missing_information' OR claim_a IS NOT NULL),
    CHECK (kind IN ('missing_information','as_of_mismatch') OR claim_b IS NOT NULL),
    CHECK (kind <> 'evidence_duplicate' OR detail_json LIKE '%"duplicate_type"%'),
    CHECK (claim_a IS NULL OR claim_b IS NULL OR claim_a <> claim_b)
);
CREATE INDEX idx_combo_relation_run ON combo_relation (run_id, kind);

-- =============================================================================
-- 5. 触发器
-- =============================================================================

-- (1) combo_run：只允许 status / finished_at 变化
CREATE TRIGGER trg_combo_run_status_only
BEFORE UPDATE ON combo_run
FOR EACH ROW
WHEN NEW.run_id IS NOT OLD.run_id
  OR NEW.logical_task_id IS NOT OLD.logical_task_id
  OR NEW.as_of IS NOT OLD.as_of
  OR NEW.question IS NOT OLD.question
  OR NEW.subject_instrument_id IS NOT OLD.subject_instrument_id
  OR NEW.event_id IS NOT OLD.event_id
  OR NEW.contract_version IS NOT OLD.contract_version
  OR NEW.required_capabilities_json IS NOT OLD.required_capabilities_json
  OR NEW.params_json IS NOT OLD.params_json
  OR NEW.notes_json IS NOT OLD.notes_json
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'combo_run 只允许更新 status / finished_at');
END;

-- (2) 初始状态留痕
CREATE TRIGGER trg_combo_run_status_init
AFTER INSERT ON combo_run
FOR EACH ROW
BEGIN
    INSERT INTO combo_run_status_event
        (event_id, run_id, from_status, to_status, reason, occurred_at)
    VALUES (lower(hex(randomblob(8))), NEW.run_id, NULL, NEW.status, 'created',
            strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
END;

-- (3) 状态迁移留痕
CREATE TRIGGER trg_combo_run_status_audit
AFTER UPDATE OF status ON combo_run
FOR EACH ROW
WHEN NEW.status IS NOT OLD.status
BEGIN
    INSERT INTO combo_run_status_event
        (event_id, run_id, from_status, to_status, reason, occurred_at)
    VALUES (lower(hex(randomblob(8))), NEW.run_id, OLD.status, NEW.status, NULL,
            strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
END;

-- (4) subtask：只允许更新部分列
CREATE TRIGGER trg_combo_subtask_partial_update
BEFORE UPDATE ON combo_subtask
FOR EACH ROW
WHEN NEW.subtask_id IS NOT OLD.subtask_id
  OR NEW.run_id IS NOT OLD.run_id
  OR NEW.agent_name IS NOT OLD.agent_name
  OR NEW.capability IS NOT OLD.capability
  OR NEW.as_of IS NOT OLD.as_of
  OR NEW.started_at IS NOT OLD.started_at
BEGIN
    SELECT RAISE(ABORT, 'combo_subtask 只允许更新 status / finished_at / outcome_kind / report_json / error_message');
END;

CREATE TRIGGER trg_combo_subtask_status_init
AFTER INSERT ON combo_subtask
FOR EACH ROW
BEGIN
    INSERT INTO combo_subtask_status_event
        (event_id, subtask_id, from_status, to_status, reason, occurred_at)
    VALUES (lower(hex(randomblob(8))), NEW.subtask_id, NULL, NEW.status, 'created',
            strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
END;

CREATE TRIGGER trg_combo_subtask_status_audit
AFTER UPDATE OF status ON combo_subtask
FOR EACH ROW
WHEN NEW.status IS NOT OLD.status
BEGIN
    INSERT INTO combo_subtask_status_event
        (event_id, subtask_id, from_status, to_status, reason, occurred_at)
    VALUES (lower(hex(randomblob(8))), NEW.subtask_id, OLD.status, NEW.status, NULL,
            strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
END;

-- (5) claim：原始内容不可改，只允许映射相关列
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

-- (6) 映射变更留痕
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

-- (7) 事件表与关系表：完全只追加
CREATE TRIGGER trg_combo_run_status_event_no_update
BEFORE UPDATE ON combo_run_status_event
BEGIN SELECT RAISE(ABORT,'状态历史只追加'); END;
CREATE TRIGGER trg_combo_run_status_event_no_delete
BEFORE DELETE ON combo_run_status_event
BEGIN SELECT RAISE(ABORT,'状态历史不可删除'); END;
CREATE TRIGGER trg_combo_subtask_status_event_no_update
BEFORE UPDATE ON combo_subtask_status_event
BEGIN SELECT RAISE(ABORT,'子任务状态历史只追加'); END;
CREATE TRIGGER trg_combo_subtask_status_event_no_delete
BEFORE DELETE ON combo_subtask_status_event
BEGIN SELECT RAISE(ABORT,'子任务状态历史不可删除'); END;
CREATE TRIGGER trg_claim_mapping_event_no_update
BEFORE UPDATE ON claim_mapping_event
BEGIN SELECT RAISE(ABORT,'映射历史只追加'); END;
CREATE TRIGGER trg_claim_mapping_event_no_delete
BEFORE DELETE ON claim_mapping_event
BEGIN SELECT RAISE(ABORT,'映射历史不可删除'); END;
CREATE TRIGGER trg_combo_relation_no_update
BEFORE UPDATE ON combo_relation
BEGIN SELECT RAISE(ABORT,'combo_relation 只追加'); END;
CREATE TRIGGER trg_combo_relation_no_delete
BEFORE DELETE ON combo_relation
BEGIN SELECT RAISE(ABORT,'combo_relation 不可删除'); END;
CREATE TRIGGER trg_combo_claim_no_delete
BEFORE DELETE ON combo_claim
BEGIN SELECT RAISE(ABORT,'combo_claim 不可删除'); END;

-- =============================================================================
-- 6. 词表种子
-- =============================================================================
INSERT OR IGNORE INTO predicate_definition (predicate, description, vocab_version, is_active, created_at) VALUES
 ('contract_amount',   '合同/订单金额',                 'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('revenue_share',     '占营业收入比例',                'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('revenue_impact',    '对营业收入的实质影响',          'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('price_return',      '区间价格收益',                  'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('volume_ratio',      '成交量相对倍数',                'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('market_regime',     '市场状态',                      'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('expectation_gap',   '预期差',                        'v1', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));

INSERT OR IGNORE INTO predicate_relation (predicate_a, predicate_b, relation, note) VALUES
 ('contract_amount', 'revenue_impact',  'layered',      '金额 vs 实质影响，层次不同'),
 ('contract_amount', 'revenue_share',   'layered',      '绝对金额 vs 相对占比'),
 ('market_regime',   'price_return',    'layered',      '市场状态 vs 个股收益'),
 ('expectation_gap', 'market_regime',   'layered',      '预期差 vs 市场状态'),
 ('price_return',    'volume_ratio',    'unrelated',    '收益与成交量无直接层次关系');
