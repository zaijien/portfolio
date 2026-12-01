-- =============================================================================
-- 011 运行诊断（只追加）
--
-- 修正实施计划 v1.1 的一处内部矛盾：
--   计划要求把 degradation_reason / unknown_predicate_pair 写进 combo_run.notes_json，
--   但同一条规则又规定 combo_run 只允许更新 status / finished_at。
--   两者冲突，实现时必然二选一，而改字段会让历史无声消失。
--
-- 解决：诊断信息单独用只追加的 note 表，notes_json 保持创建后不可变。
-- =============================================================================

CREATE TABLE combo_run_note (
    note_id    TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL REFERENCES combo_run(run_id),
    kind       TEXT NOT NULL,          -- degradation / unknown_predicate_pair / synthesis_error / rejection / reconcile
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (json_valid(detail_json))
);

CREATE INDEX idx_combo_run_note_run ON combo_run_note (run_id, created_at);

CREATE TRIGGER trg_combo_run_note_no_update
BEFORE UPDATE ON combo_run_note
BEGIN SELECT RAISE(ABORT,'运行诊断只追加'); END;

CREATE TRIGGER trg_combo_run_note_no_delete
BEFORE DELETE ON combo_run_note
BEGIN SELECT RAISE(ABORT,'运行诊断不可删除'); END;
