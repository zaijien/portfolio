-- =============================================================================
-- 009 五层正确性归因
--
-- 背景（用户提出的阶段划分）：
--   当前处于「系统能力建设期」，首要目标是信息真实与流程完整，而不是盈利。
--   因此评估不能只记「过/不过」，必须能定位失败发生在哪一层，否则所有问题
--   最后都会坍缩成一句「模型预测错了」。
--
-- 五层：
--   input_accuracy        输入正确性：信息真实、完整、时间正确
--   processing_accuracy   处理正确性：计算、引用、字段处理没有错
--   collaboration         协作正确性：Agent 调用、传递、消费是否正确
--   reasoning_quality     推理质量：结论有无依据、有无逻辑错误
--   prediction_performance 预测表现：与市场实际结果是否一致
--
-- 同时新增「门禁」标记：当前阶段 L1/L2 是硬门槛，L3 只记录不卡关。
-- =============================================================================

ALTER TABLE eval_case ADD COLUMN correctness_layer TEXT;

-- 回填：现有四条能力各自归属哪一层
UPDATE eval_case SET correctness_layer = CASE capability
    WHEN 'event_extraction'    THEN 'input_accuracy'
    WHEN 'market_state'        THEN 'processing_accuracy'
    WHEN 'metric_aggregation'  THEN 'processing_accuracy'
    WHEN 'direction_accuracy'  THEN 'prediction_performance'
    ELSE 'processing_accuracy'
END
WHERE correctness_layer IS NULL;

CREATE TRIGGER trg_eval_case_layer
BEFORE INSERT ON eval_case
FOR EACH ROW
WHEN NEW.correctness_layer IS NOT NULL
 AND NEW.correctness_layer NOT IN (
     'input_accuracy', 'processing_accuracy', 'collaboration',
     'reasoning_quality', 'prediction_performance')
BEGIN
    SELECT RAISE(ABORT, 'correctness_layer 必须是五层之一');
END;

-- 门禁标记：防止「L3 未通过」被当成 Agent 不合格，也防止「L3 通过」被当成有价值
ALTER TABLE eval_case ADD COLUMN is_gate INTEGER NOT NULL DEFAULT 1
    CHECK (is_gate IN (0, 1));

UPDATE eval_case SET is_gate = 0
WHERE correctness_layer = 'prediction_performance';
