-- =============================================================================
-- 004 H3 实验：experiment / outcome
--
-- 设计要点（H3 实验设计确认）：
--   1. 每个预测可关联到「后续实际发生了什么」——没有这张表，永远无法回答判断准不准。
--   2. 每次实验绑定数据版本、模型版本、Prompt 哈希与完整实验配置（config_hash 可复算）。
--   3. 未成交、停牌、涨跌停、缺行情必须有明确状态，**不允许悄悄把失败信号从分母里删掉**。
--   4. 与 event/run/prediction 一致：只追加，更正走新行。
-- =============================================================================

CREATE TABLE experiment (
    experiment_id    TEXT PRIMARY KEY,
    experiment_type  TEXT NOT NULL
        CHECK (experiment_type IN ('h3_executability', 'h4_outcome', 'other')),
    data_version     TEXT NOT NULL CHECK (length(trim(data_version)) > 0),
    model_version    TEXT,                    -- H3 不以模型能力为对象，允许为空
    prompt_hash      TEXT,
    config_json      TEXT NOT NULL,           -- 窗口、持有期、费率、滑点等全部参数
    config_hash      TEXT NOT NULL,           -- 配置指纹，同一 hash = 同一实验条件
    sample_def_json  TEXT NOT NULL,           -- 样本定义（来自哪些预测、如何筛选）
    n_samples        INTEGER CHECK (n_samples IS NULL OR n_samples >= 0),
    n_effective      INTEGER CHECK (n_effective IS NULL OR n_effective >= 0),
    notes            TEXT,
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_experiment_type ON experiment (experiment_type, created_at);

CREATE TABLE outcome (
    outcome_id         TEXT PRIMARY KEY,
    prediction_id      TEXT NOT NULL REFERENCES prediction(prediction_id),
    experiment_id      TEXT NOT NULL REFERENCES experiment(experiment_id),
    entry_window       TEXT NOT NULL
        CHECK (entry_window IN ('T1_open', 'T1_close', 'T2_open', 'T3_open')),
    holding_days       INTEGER NOT NULL CHECK (holding_days IN (1, 3, 5)),
    slippage_scenario  TEXT NOT NULL
        CHECK (slippage_scenario IN ('low', 'base', 'high')),
    deferral_policy    TEXT NOT NULL
        CHECK (deferral_policy IN ('none', 'one_day')),

    -- filled        成交并按规则退出
    -- not_filled    目标时点无法成交（涨停/停牌/缺数据），保留在分母中
    -- exit_blocked  买到了但退出时点无法卖出（跌停/停牌）
    -- no_data       行情数据缺失
    status             TEXT NOT NULL
        CHECK (status IN ('filled', 'not_filled', 'exit_blocked', 'no_data')),
    status_reason      TEXT,                  -- limit_up_open / suspended / missing_bar ...

    entry_date         TEXT CHECK (entry_date IS NULL OR length(entry_date) = 10),
    entry_price        REAL CHECK (entry_price IS NULL OR entry_price > 0),
    exit_date          TEXT CHECK (exit_date IS NULL OR length(exit_date) = 10),
    exit_price         REAL CHECK (exit_price IS NULL OR exit_price > 0),
    shares             INTEGER CHECK (shares IS NULL OR shares >= 0),

    gross_return       REAL,                  -- 不含费用与滑点
    net_return         REAL,                  -- 含费用与滑点
    cost_total         REAL CHECK (cost_total IS NULL OR cost_total >= 0),
    benchmark_return   REAL,                  -- 同期基准收益（用于分离大盘涨跌）

    created_at         TEXT NOT NULL,
    CHECK (holding_days >= 1),
    -- 成交状态必须有价格与日期；未成交状态不得有价格
    CHECK (
        (status = 'filled' AND entry_date IS NOT NULL AND entry_price IS NOT NULL)
        OR (status <> 'filled' AND entry_price IS NULL)
    ),
    UNIQUE (prediction_id, experiment_id, entry_window, holding_days, slippage_scenario, deferral_policy)
);

CREATE INDEX idx_outcome_prediction ON outcome (prediction_id);
CREATE INDEX idx_outcome_experiment ON outcome (experiment_id, entry_window, holding_days);

CREATE TRIGGER trg_outcome_no_update
BEFORE UPDATE ON outcome
BEGIN
    SELECT RAISE(ABORT, 'outcome 表只追加：结果写入后不可修改，修订请写入新行');
END;

CREATE TRIGGER trg_outcome_no_delete
BEFORE DELETE ON outcome
BEGIN
    SELECT RAISE(ABORT, 'outcome 表只追加：不允许删除，未成交样本必须保留在分母中');
END;

CREATE TRIGGER trg_experiment_no_update
BEFORE UPDATE ON experiment
BEGIN
    SELECT RAISE(ABORT, 'experiment 表只追加：实验配置写入后不可修改');
END;

CREATE TRIGGER trg_experiment_no_delete
BEFORE DELETE ON experiment
BEGIN
    SELECT RAISE(ABORT, 'experiment 表只追加：不允许删除');
END;
