-- =============================================================================
-- 008 标的身份 + 评估集
--
-- 两部分，都是 ADR-007 的直接产物。
--
-- 一、标的身份（security）
--   裸代码不能唯一标识标的：上证指数与平安银行都是 000001。
--   从此系统内只用 instrument_id（CN_INDEX_SSE_000001），
--   交易所、类型、ticker、供应商符号分开存。
--
-- 二、评估集（eval_suite / eval_case / eval_result）
--   回答「加一个 Agent 到底有没有用」需要：(1) 固定案例；(2) as_of 截止；
--   (3) dev/holdout 切分；(4) 反例覆盖；(5) 结果只追加。
-- =============================================================================

CREATE TABLE security (
    instrument_id     TEXT PRIMARY KEY
        CHECK (instrument_id NOT GLOB '*[^A-Z0-9_]*'),
    instrument_type   TEXT NOT NULL
        CHECK (instrument_type IN ('stock', 'index', 'fund', 'other')),
    exchange          TEXT NOT NULL
        CHECK (exchange IN ('SSE', 'SZSE', 'BSE', 'OTHER')),
    ticker            TEXT NOT NULL,
    name              TEXT,
    provider_symbols  TEXT NOT NULL DEFAULT '{}',   -- {"eastmoney": "1.000001"}
    created_at        TEXT NOT NULL,
    UNIQUE (exchange, instrument_type, ticker)
);

CREATE INDEX idx_security_ticker ON security (ticker);

-- ---------------------------------------------------------------------------
-- 回填：现有 instrument 表中的个股
-- ---------------------------------------------------------------------------
INSERT OR IGNORE INTO security (instrument_id, instrument_type, exchange, ticker, name,
                                provider_symbols, created_at)
SELECT
    'CN_STOCK_' ||
        CASE WHEN i.board IN ('sse_main', 'star') THEN 'SSE' ELSE 'SZSE' END || '_' || i.stock_code,
    'stock',
    CASE WHEN i.board IN ('sse_main', 'star') THEN 'SSE' ELSE 'SZSE' END,
    i.stock_code,
    i.name,
    json_object('eastmoney',
        CASE WHEN i.board IN ('sse_main', 'star') THEN '1.' ELSE '0.' END || i.stock_code),
    strftime('%Y-%m-%dT%H:%M:%S+08:00', 'now', '+8 hours')
FROM instrument i
WHERE i.board IN ('sse_main', 'szse_main', 'chinext', 'star');

-- 上证指数：必须单独登记，否则永远会被当成平安银行
INSERT OR IGNORE INTO security (instrument_id, instrument_type, exchange, ticker, name,
                                provider_symbols, created_at)
VALUES ('CN_INDEX_SSE_000001', 'index', 'SSE', '000001', '上证指数',
        json_object('eastmoney', '1.000001'),
        strftime('%Y-%m-%dT%H:%M:%S+08:00', 'now', '+8 hours'));

-- ---------------------------------------------------------------------------
-- 评估集
-- ---------------------------------------------------------------------------
CREATE TABLE eval_suite (
    suite_id    TEXT PRIMARY KEY,
    version     TEXT NOT NULL,
    description TEXT NOT NULL,
    spec_json   TEXT NOT NULL,     -- 层级、能力、切分规则、通过标准
    created_at  TEXT NOT NULL
);

CREATE TABLE eval_case (
    case_id       TEXT PRIMARY KEY,
    suite_id      TEXT NOT NULL REFERENCES eval_suite(suite_id),
    level         INTEGER NOT NULL CHECK (level IN (1, 2, 3)),
    capability    TEXT NOT NULL,
    agent_name    TEXT,            -- Level 1 指定目标 Agent；Level 2/3 可为空
    as_of         TEXT NOT NULL,
    instrument_id TEXT REFERENCES security(instrument_id),
    split         TEXT NOT NULL CHECK (split IN ('dev', 'holdout')),
    category      TEXT NOT NULL,   -- normal / positive_surprise / negative / counterexample ...
    is_counterexample INTEGER NOT NULL DEFAULT 0
        CHECK (is_counterexample IN (0, 1)),
    setup_json    TEXT NOT NULL,   -- 案例输入（event_id、参数等）
    expected_json TEXT NOT NULL,   -- 期望值或考核标准
    notes         TEXT,
    created_at    TEXT NOT NULL,
    -- 反例必须显式标注，否则「反例覆盖」只是口头承诺
    CHECK (is_counterexample = 0 OR category NOT IN ('', 'normal'))
);

CREATE INDEX idx_eval_case_suite ON eval_case (suite_id, level, capability, split);

CREATE TABLE eval_result (
    result_id        TEXT PRIMARY KEY,
    case_id          TEXT NOT NULL REFERENCES eval_case(case_id),
    agent_name       TEXT NOT NULL,
    agent_version    TEXT NOT NULL,
    contract_version TEXT NOT NULL,
    passed           INTEGER NOT NULL CHECK (passed IN (0, 1)),
    metrics_json     TEXT NOT NULL,
    detail_json      TEXT,
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_eval_result_agent ON eval_result (agent_name, created_at);

CREATE TRIGGER trg_eval_result_no_update
BEFORE UPDATE ON eval_result
BEGIN
    SELECT RAISE(ABORT, 'eval_result 只追加：评估结果不可修改');
END;

CREATE TRIGGER trg_eval_result_no_delete
BEFORE DELETE ON eval_result
BEGIN
    SELECT RAISE(ABORT, 'eval_result 只追加：不允许删除，否则历史评估无法复现');
END;

CREATE TRIGGER trg_eval_case_no_delete
BEFORE DELETE ON eval_case
BEGIN
    SELECT RAISE(ABORT, 'eval_case 只追加：案例不可删除，修订请新建 suite 版本');
END;
