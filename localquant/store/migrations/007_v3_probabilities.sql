-- =============================================================================
-- 007 v3 概率契约
--
-- H3-003 §4：LLM 只输出概率与证据，不再输出交易动作。
--
-- 新增字段：
--   p_flat / p_down   —— 三概率齐全才能做可靠性曲线与 Brier 分解；
--                        只有 p_up 时无法判断「0.7」是真有把握还是随手给的。
--   self_confidence   —— 模型自评把握，**仅作诊断，永不参与决策**。
--                        单列一个字段就是为了让它无法被误用成统计置信度。
--   invalidation_json —— 推翻条件。没有它，判断无法被证伪，也无法复盘。
--
-- v3 的 prediction 行必须满足：trading_action IS NULL（动作由信号层产生）。
-- 这条用触发器强制，避免以后有人图省事又让模型直接给买卖。
-- =============================================================================

ALTER TABLE prediction ADD COLUMN p_flat REAL;
ALTER TABLE prediction ADD COLUMN p_down REAL;
ALTER TABLE prediction ADD COLUMN self_confidence REAL;
ALTER TABLE prediction ADD COLUMN invalidation_json TEXT;

CREATE TRIGGER trg_prediction_v3_probabilities
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN NEW.analysis_version = 'v3'
 AND (
      NEW.p_flat IS NULL OR NEW.p_down IS NULL
   OR NEW.p_flat < 0 OR NEW.p_flat > 1
   OR NEW.p_down < 0 OR NEW.p_down > 1
   OR ABS(COALESCE(NEW.p_up, 0) + NEW.p_flat + NEW.p_down - 1.0) > 0.02
 )
BEGIN
    SELECT RAISE(ABORT, 'v3 预测必须给出 p_up/p_flat/p_down 且三者之和为 1（容差 0.02）');
END;

CREATE TRIGGER trg_prediction_v3_no_action
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN NEW.analysis_version = 'v3' AND NEW.trading_action IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'v3 的买卖动作由信号层产生，模型不得直接给 trading_action');
END;

CREATE TRIGGER trg_prediction_v3_invalidation
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN NEW.analysis_version = 'v3'
 AND (NEW.invalidation_json IS NULL OR length(trim(NEW.invalidation_json)) <= 2)
BEGIN
    SELECT RAISE(ABORT, 'v3 预测必须给出推翻条件 invalidation_json');
END;
