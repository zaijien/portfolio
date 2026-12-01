-- =============================================================================
-- 016 修正子表外键指向
--
-- 015 用 ALTER TABLE RENAME 重建 combo_claim 时，SQLite（3.25+）会自动把
-- 子表里指向 combo_claim 的外键改写成 combo_claim_old；随后旧表被 DROP，
-- 子表的外键就指向了一个不存在的表，任何插入都会报
--   no such table: main.combo_claim_old
--
-- 这里重建两个子表（combo_relation / claim_mapping_event），把外键指回 combo_claim。
-- 数据原样搬移，索引与触发器重建。
-- =============================================================================

DROP TRIGGER IF EXISTS trg_combo_relation_no_update;
DROP TRIGGER IF EXISTS trg_combo_relation_no_delete;

ALTER TABLE combo_relation RENAME TO combo_relation_old;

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
    CHECK (kind IN ('missing_information','as_of_mismatch') OR claim_a IS NOT NULL),
    CHECK (kind IN ('missing_information','as_of_mismatch') OR claim_b IS NOT NULL),
    CHECK (kind <> 'evidence_duplicate' OR detail_json LIKE '%"duplicate_type"%'),
    CHECK (claim_a IS NULL OR claim_b IS NULL OR claim_a <> claim_b)
);

INSERT INTO combo_relation (relation_id, run_id, kind, claim_a, claim_b, detail_json, created_at)
SELECT relation_id, run_id, kind, claim_a, claim_b, detail_json, created_at
FROM combo_relation_old;

DROP TABLE combo_relation_old;

CREATE INDEX idx_combo_relation_run ON combo_relation (run_id, kind);

CREATE TRIGGER trg_combo_relation_no_update
BEFORE UPDATE ON combo_relation
BEGIN SELECT RAISE(ABORT,'combo_relation 只追加'); END;

CREATE TRIGGER trg_combo_relation_no_delete
BEFORE DELETE ON combo_relation
BEGIN SELECT RAISE(ABORT,'combo_relation 不可删除'); END;


DROP TRIGGER IF EXISTS trg_claim_mapping_event_no_update;
DROP TRIGGER IF EXISTS trg_claim_mapping_event_no_delete;

ALTER TABLE claim_mapping_event RENAME TO claim_mapping_event_old;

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

INSERT INTO claim_mapping_event (event_id, claim_id, from_status, to_status,
                                 from_predicate, to_predicate, vocab_version, actor, occurred_at)
SELECT event_id, claim_id, from_status, to_status,
       from_predicate, to_predicate, vocab_version, actor, occurred_at
FROM claim_mapping_event_old;

DROP TABLE claim_mapping_event_old;

CREATE INDEX idx_claim_mapping_claim ON claim_mapping_event (claim_id, occurred_at);

CREATE TRIGGER trg_claim_mapping_event_no_update
BEFORE UPDATE ON claim_mapping_event
BEGIN SELECT RAISE(ABORT,'映射历史只追加'); END;

CREATE TRIGGER trg_claim_mapping_event_no_delete
BEFORE DELETE ON claim_mapping_event
BEGIN SELECT RAISE(ABORT,'映射历史不可删除'); END;
