-- =============================================================================
-- 006 判断收益表（judgment）
--
-- 背景（H3-002 审查发现的问题）：
--   报告 §5 给出了 watch/avoid/abstain 三组的「5 日超额收益中位数」，
--   但 outcome 表在 v2 实验里是 0 行——那些数字是 evaluate_judgments() 在内存里算的，
--   从未落库。结果是：报告里的结论**无法从数据库复现或审计**。
--
--   两张表回答的是两个不同问题，必须分开存、分开命名：
--     outcome  ——「这个信号能不能执行、执行后赚多少」（需要买入信号）
--     judgment ——「这个判断事后对不对」（对全部事件，不需要能成交）
--
--   把判断收益塞进 outcome 会让「0 行 outcome」变成「有收益记录」，
--   读者会误以为存在可执行的交易——这正是要避免的混淆。
-- =============================================================================

CREATE TABLE judgment (
    judgment_id       TEXT PRIMARY KEY,
    experiment_id     TEXT NOT NULL REFERENCES experiment(experiment_id),
    prediction_id     TEXT NOT NULL REFERENCES prediction(prediction_id),
    event_id          TEXT NOT NULL REFERENCES event(event_id),

    -- 快照当时的判断，避免以后 prediction 变更导致归因错位
    analysis_version  TEXT NOT NULL,
    action            TEXT NOT NULL
        CHECK (action IN ('buy', 'watch', 'avoid', 'abstain')),
    market_direction  TEXT NOT NULL
        CHECK (market_direction IN ('up', 'flat', 'down', 'unknown')),

    holding_days      INTEGER NOT NULL CHECK (holding_days IN (1, 3, 5)),
    entry_date        TEXT NOT NULL,
    exit_date         TEXT NOT NULL,
    -- 判断收益一律用毛收益（不加滑点、不扣费用）：
    -- 它评价的是「判断对不对」，不是「交易赚不赚」。
    stock_return      REAL NOT NULL,
    benchmark_return  REAL,
    excess_return     REAL,
    neutral_band      REAL NOT NULL,
    within_band       INTEGER CHECK (within_band IN (0, 1)),

    created_at        TEXT NOT NULL,
    CHECK (exit_date > entry_date),
    UNIQUE (prediction_id, experiment_id, holding_days)
);

CREATE INDEX idx_judgment_experiment ON judgment (experiment_id, action, holding_days);
CREATE INDEX idx_judgment_event ON judgment (event_id);

CREATE TRIGGER trg_judgment_no_update
BEFORE UPDATE ON judgment
BEGIN
    SELECT RAISE(ABORT, 'judgment 表只追加：判断评价写入后不可修改');
END;

CREATE TRIGGER trg_judgment_no_delete
BEFORE DELETE ON judgment
BEGIN
    SELECT RAISE(ABORT, 'judgment 表只追加：不允许删除，否则无法复现历史结论');
END;
