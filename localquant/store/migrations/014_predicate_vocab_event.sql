-- =============================================================================
-- 014 扩充 predicate 词表（事件类）
--
-- news_agent 现在能给出 event_type / market_direction。
-- 二者都是**分类/方向**判断，不是数值指标，因此 unit 固定为 none。
-- 只做加法：新增定义，不修改已有行。
-- =============================================================================

INSERT OR IGNORE INTO predicate_definition (predicate, description, vocab_version, is_active, created_at) VALUES
 ('event_type',      '公告事件类型',       'v3', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours')),
 ('market_direction','事件后市场方向判断', 'v3', 1, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'));
