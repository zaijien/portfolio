-- =============================================================================
-- 005 信号语义拆分 + 分层样本标记
--
-- 背景（H3-001 暴露的问题）：
--   模型原来只输出 up/flat/down，这是「市场方向判断」；
--   但交易系统需要的是「买 / 不操作 / 回避」。
--   两者混为一个字段，导致 down 被错误地当成「一次失败的买入」。
--
-- 本迁移把两者拆成独立字段，并把分析版本显式记录，
-- 保证 v1 与 v2 的预测永远不会被混在一起统计。
--
-- 说明：v1 的历史行没有 market_direction / trading_action，
-- analysis_version 通过 DEFAULT 'v1' 回填，因此「NULL 即 v1」这条规则不需要额外解释。
-- =============================================================================

ALTER TABLE prediction ADD COLUMN market_direction TEXT;
ALTER TABLE prediction ADD COLUMN trading_action   TEXT;
ALTER TABLE prediction ADD COLUMN analysis_version TEXT NOT NULL DEFAULT 'v1';

ALTER TABLE event ADD COLUMN sample_tag TEXT;

CREATE INDEX idx_prediction_version ON prediction (analysis_version);
CREATE INDEX idx_event_sample_tag ON event (sample_tag);

-- 新增字段的取值校验。SQLite 对 ALTER 加列的 CHECK 支持有限，
-- 因此用触发器保证——效果等价，且能给出可读错误。
CREATE TRIGGER trg_prediction_signal_values
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN (NEW.market_direction IS NOT NULL
        AND NEW.market_direction NOT IN ('up', 'flat', 'down', 'unknown'))
  OR (NEW.trading_action IS NOT NULL
        AND NEW.trading_action NOT IN ('buy', 'watch', 'avoid', 'abstain'))
BEGIN
    SELECT RAISE(ABORT, 'market_direction 必须是 up/flat/down/unknown，trading_action 必须是 buy/watch/avoid/abstain');
END;

-- 语义硬约束：只有判断为 up 才允许给 buy。
-- 这不是审美问题——「方向不明却建议买入」会让后面的收益归因无法解释。
CREATE TRIGGER trg_prediction_buy_requires_up
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN NEW.trading_action = 'buy' AND NEW.market_direction IS NOT 'up'
BEGIN
    SELECT RAISE(ABORT, 'trading_action=buy 要求 market_direction=up（方向判断与交易动作不得矛盾）');
END;
