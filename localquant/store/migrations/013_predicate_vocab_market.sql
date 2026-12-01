-- =============================================================================
-- 013 扩充 predicate 词表（市场指标）
--
-- market_agent 现在能给出 price_return / drawdown / volatility，
-- 其中后两个此前不在词表里，导致即使填了 structured 也是 unmapped。
-- 这里只做**加法**：新增定义，不修改已有行、不建关系（关系另行评估）。
-- =============================================================================

INSERT OR IGNORE INTO predicate_definition (predicate, description, vocab_version, is_active, created_at) VALUES
 ('volatility', '区间年化波动率', 'v2', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('drawdown',   '距区间高点的回撤', 'v2', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
