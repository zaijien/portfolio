-- =============================================================================
-- 018 prediction.window_status
--
-- 依据：docs/WINDOW-STATUS-设计.md（D1/D2）
--
-- 四态：valid / partial / unavailable / unknown
--   valid       完整 N 个交易日，起止都可靠
--   partial     起点可靠、终点未知（日历不足 N 天），end 必须为 NULL
--   unavailable 起点都无法确定，窗口六字段全 NULL
--   unknown     历史记录默认值（不回填、不补成 valid）
--
-- 表级一致性用触发器保证：SQLite 的 ADD COLUMN 只能带列级 CHECK。
-- =============================================================================

ALTER TABLE prediction ADD COLUMN window_status TEXT NOT NULL DEFAULT 'unknown'
    CHECK (window_status IN ('valid', 'partial', 'unavailable', 'unknown'));

-- 历史行由 DEFAULT 自动落为 'unknown'，不写窗口、不推断
CREATE TRIGGER trg_prediction_window_status_consistency_insert
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN NOT (
       (NEW.window_status = 'valid'
            AND NEW.window_start IS NOT NULL AND NEW.window_end IS NOT NULL)
    OR (NEW.window_status = 'partial'
            AND NEW.window_start IS NOT NULL AND NEW.window_end IS NULL)
    OR (NEW.window_status = 'unavailable'
            AND NEW.window_start IS NULL AND NEW.window_end IS NULL)
    OR (NEW.window_status = 'unknown')
)
BEGIN
    SELECT RAISE(ABORT, 'window_status 与窗口字段不一致');
END;

-- 更新路径同样约束（虽然 trg_prediction_no_update 已封锁大部分更新）
CREATE TRIGGER trg_prediction_window_status_consistency_update
BEFORE UPDATE OF window_status, window_start, window_end ON prediction
FOR EACH ROW
WHEN NOT (
       (NEW.window_status = 'valid'
            AND NEW.window_start IS NOT NULL AND NEW.window_end IS NOT NULL)
    OR (NEW.window_status = 'partial'
            AND NEW.window_start IS NOT NULL AND NEW.window_end IS NULL)
    OR (NEW.window_status = 'unavailable'
            AND NEW.window_start IS NULL AND NEW.window_end IS NULL)
    OR (NEW.window_status = 'unknown')
)
BEGIN
    SELECT RAISE(ABORT, 'window_status 与窗口字段不一致');
END;

CREATE INDEX idx_prediction_window_status ON prediction (window_status);
