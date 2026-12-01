-- =============================================================================
-- 012 放宽 combo_relation 对 as_of_mismatch 的约束
--
-- 问题：010 的 CHECK 是 `kind = 'missing_information' OR claim_a IS NOT NULL`，
--       但 as_of_mismatch 是**子任务级**关系（某份报告时间不合规），
--       它不一定对应任何 claim。实现时 insertion 直接被 CHECK 拒绝。
--
-- 处理：重建 combo_relation，把豁免条件扩到 as_of_mismatch；
--       同时保留全部既有数据（只追加原则：不删行，只搬行）。
-- =============================================================================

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
    -- 子任务级关系允许没有 claim
    CHECK (kind IN ('missing_information','as_of_mismatch') OR claim_a IS NOT NULL),
    CHECK (kind IN ('missing_information','as_of_mismatch') OR claim_b IS NOT NULL),
    CHECK (kind <> 'evidence_duplicate' OR detail_json LIKE '%"duplicate_type"%'),
    CHECK (claim_a IS NULL OR claim_b IS NULL OR claim_a <> claim_b)
);

INSERT INTO combo_relation
    (relation_id, run_id, kind, claim_a, claim_b, detail_json, created_at)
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

