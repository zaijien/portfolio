-- =============================================================================
-- 001 核心表：event / hypothesis / run / prediction
--
-- 设计要点（对应 V1.1 §5、§7.1 与 ADR-001）：
--   1. 时间一律为带 +08:00 偏移的 ISO 8601 字符串，字典序即时间序。
--   2. publish_time 允许 NULL：宁可留空，不许为凑字段补 09:00 或 15:00（ADR-001 决策 2）。
--   3. 时间精度决定置信度上限，由 CHECK 强制；Python 侧同名规则见 store/rules.py。
--   4. event / run / prediction 只追加（trigger 拦截 UPDATE 与 DELETE）。
--   5. hypothesis 预注册后核心字段锁定，只能改状态；修改必须新建记录并 revision_of 指向原假设。
-- =============================================================================

-- ---------------------------------------------------------------------------
-- event：公告/新闻/事件。不可变，更正通过新记录 + supersedes_event_id 表达。
-- ---------------------------------------------------------------------------
CREATE TABLE event (
    event_id                TEXT PRIMARY KEY,
    stock_code              TEXT NOT NULL
        CHECK (length(trim(stock_code)) > 0),
    event_type              TEXT NOT NULL              -- 取自 agents/taxonomy.py
        CHECK (length(trim(event_type)) > 0),
    event_time              TEXT NOT NULL,
    publish_time            TEXT,                       -- NULL 合法：未知就留空
    publish_time_precision  TEXT NOT NULL
        CHECK (publish_time_precision IN ('minute', 'day', 'unknown')),
    timestamp_confidence    REAL NOT NULL
        CHECK (timestamp_confidence >= 0.0 AND timestamp_confidence <= 1.0),
    ingest_time             TEXT NOT NULL,
    source                  TEXT NOT NULL
        CHECK (length(trim(source)) > 0),
    source_url              TEXT NOT NULL
        CHECK (length(trim(source_url)) > 0),
    raw_path                TEXT NOT NULL              -- 原始文件落盘路径
        CHECK (length(trim(raw_path)) > 0),
    raw_sha256              TEXT NOT NULL,              -- 原始文件指纹
    content_hash            TEXT NOT NULL,              -- 规范化文本指纹
    revision_no             INTEGER NOT NULL DEFAULT 0
        CHECK (revision_no >= 0),
    supersedes_event_id     TEXT REFERENCES event(event_id),
    created_at              TEXT NOT NULL,

    -- 精度 / 发布时间 / 置信度三者自洽（与 store/rules.py 等价）
    CHECK (
        (publish_time_precision = 'minute'
             AND publish_time IS NOT NULL
             AND timestamp_confidence <= 0.95)
        OR
        (publish_time_precision = 'day'
             AND timestamp_confidence <= 0.50)
        OR
        (publish_time_precision = 'unknown'
             AND publish_time IS NULL
             AND timestamp_confidence = 0.0)
    ),

    -- 抓取不早于公开
    CHECK (publish_time IS NULL OR ingest_time >= publish_time),

    -- 版本关系：首版无前身，修订版必有前身
    CHECK (
        (revision_no = 0 AND supersedes_event_id IS NULL)
        OR
        (revision_no > 0 AND supersedes_event_id IS NOT NULL)
    )
);

CREATE INDEX idx_event_stock_time ON event (stock_code, event_time);
CREATE INDEX idx_event_publish_time ON event (publish_time);
CREATE INDEX idx_event_type ON event (event_type, publish_time_precision);

-- ---------------------------------------------------------------------------
-- hypothesis：预注册。查看数据前登记，之后核心字段不可改（§7.1）。
-- ---------------------------------------------------------------------------
CREATE TABLE hypothesis (
    hypothesis_id           TEXT PRIMARY KEY,
    statement               TEXT NOT NULL,              -- 按 §7.1 模板书写
    event_type              TEXT NOT NULL,
    universe                TEXT NOT NULL,
    horizon_days            INTEGER NOT NULL CHECK (horizon_days > 0),
    observable              TEXT NOT NULL,              -- CAR_N / 可执行率 / 波动率 ...
    falsification_condition TEXT NOT NULL,              -- 明确的证伪阈值
    sample_start            TEXT NOT NULL,
    sample_end              TEXT NOT NULL,
    cost_assumptions_json   TEXT NOT NULL,
    preregistered_at        TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'registered'
        CHECK (status IN ('registered', 'testing', 'rejected', 'supported', 'abandoned')),
    revision_of             TEXT REFERENCES hypothesis(hypothesis_id),
    closed_at               TEXT,

    CHECK (sample_end >= sample_start),
    -- 修订假设必须指向原假设，且不能指向自身
    CHECK (revision_of IS NULL OR revision_of <> hypothesis_id)
);

CREATE INDEX idx_hypothesis_status ON hypothesis (status);

-- ---------------------------------------------------------------------------
-- run：每一次模型/Agent 调用。只追加。
-- 版本绑定：model_version + prompt_hash + data_version 三者缺一不可（ADR-001 约束 2）。
-- ---------------------------------------------------------------------------
CREATE TABLE run (
    run_id              TEXT PRIMARY KEY,
    agent               TEXT NOT NULL,
    model               TEXT NOT NULL,
    model_version       TEXT,
    prompt_id           TEXT NOT NULL,
    prompt_hash         TEXT NOT NULL,
    data_version        TEXT NOT NULL,
    as_of               TEXT NOT NULL,
    input_ref           TEXT NOT NULL,                  -- event_id 或样本集 ID
    params_json         TEXT NOT NULL DEFAULT '{}',
    raw_output_path     TEXT,
    tokens_in           INTEGER CHECK (tokens_in IS NULL OR tokens_in >= 0),
    tokens_out          INTEGER CHECK (tokens_out IS NULL OR tokens_out >= 0),
    cost_usd            REAL CHECK (cost_usd IS NULL OR cost_usd >= 0),
    cache_hit           INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0, 1)),
    latency_ms          INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    status              TEXT NOT NULL
        CHECK (status IN ('success', 'failed', 'partial')),
    error_message       TEXT,
    started_at          TEXT NOT NULL,
    finished_at         TEXT,

    -- 命中的缓存不可能产生新的 token 花费
    CHECK (cache_hit = 0 OR (tokens_in IS NULL AND tokens_out IS NULL AND cost_usd IS NULL)),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX idx_run_as_of ON run (as_of);
CREATE INDEX idx_run_input ON run (input_ref);
CREATE INDEX idx_run_model ON run (model, model_version);

-- ---------------------------------------------------------------------------
-- prediction：结构化预测。只追加；结果写入后不得回头修改预测。
-- ---------------------------------------------------------------------------
CREATE TABLE prediction (
    prediction_id           TEXT PRIMARY KEY,
    run_id                  TEXT NOT NULL REFERENCES run(run_id),
    event_id                TEXT NOT NULL REFERENCES event(event_id),
    hypothesis_id           TEXT REFERENCES hypothesis(hypothesis_id),
    as_of                   TEXT NOT NULL,
    direction               TEXT NOT NULL
        CHECK (direction IN ('up', 'down', 'flat')),
    horizon_days            INTEGER NOT NULL CHECK (horizon_days > 0),
    p_up                    REAL CHECK (p_up IS NULL OR (p_up >= 0.0 AND p_up <= 1.0)),
    confidence              REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    evidence_json           TEXT NOT NULL,              -- 证据数组，每条须能在原文定位
    counter_evidence_json   TEXT,                       -- Critic 检索到的反向证据
    uncertainty_json        TEXT NOT NULL,              -- 不确定性来源，不得为空
    data_version            TEXT NOT NULL,
    created_at              TEXT NOT NULL
);

CREATE INDEX idx_prediction_event ON prediction (event_id);
CREATE INDEX idx_prediction_as_of ON prediction (as_of);

-- =============================================================================
-- 不可变性触发器
-- =============================================================================

CREATE TRIGGER trg_event_no_update
BEFORE UPDATE ON event
BEGIN
    SELECT RAISE(ABORT, 'event 表只追加：更正公告请写入新记录并用 revision_no / supersedes_event_id 关联（ADR-001 约束 3）');
END;

CREATE TRIGGER trg_event_no_delete
BEFORE DELETE ON event
BEGIN
    SELECT RAISE(ABORT, 'event 表只追加：不允许删除（ADR-001 约束 3）');
END;

CREATE TRIGGER trg_run_no_update
BEFORE UPDATE ON run
BEGIN
    SELECT RAISE(ABORT, 'run 表只追加：调用记录不可修改（ADR-001 约束 3）');
END;

CREATE TRIGGER trg_run_no_delete
BEFORE DELETE ON run
BEGIN
    SELECT RAISE(ABORT, 'run 表只追加：不允许删除（ADR-001 约束 3）');
END;

CREATE TRIGGER trg_prediction_no_update
BEFORE UPDATE ON prediction
BEGIN
    SELECT RAISE(ABORT, 'prediction 表只追加：预测写入后不可修改，否则等于事后调整判断');
END;

CREATE TRIGGER trg_prediction_no_delete
BEFORE DELETE ON prediction
BEGIN
    SELECT RAISE(ABORT, 'prediction 表只追加：不允许删除');
END;

-- 预注册锁：核心字段一经登记不可修改，只允许状态流转（§7.1）
CREATE TRIGGER trg_hypothesis_lock_core
BEFORE UPDATE ON hypothesis
WHEN NEW.statement               IS NOT OLD.statement
  OR NEW.event_type              IS NOT OLD.event_type
  OR NEW.universe                IS NOT OLD.universe
  OR NEW.horizon_days            IS NOT OLD.horizon_days
  OR NEW.observable              IS NOT OLD.observable
  OR NEW.falsification_condition IS NOT OLD.falsification_condition
  OR NEW.sample_start            IS NOT OLD.sample_start
  OR NEW.sample_end              IS NOT OLD.sample_end
  OR NEW.cost_assumptions_json   IS NOT OLD.cost_assumptions_json
  OR NEW.preregistered_at        IS NOT OLD.preregistered_at
  OR NEW.revision_of             IS NOT OLD.revision_of
BEGIN
    SELECT RAISE(ABORT, '假设已预注册：核心字段不可修改。请新建 hypothesis 记录并用 revision_of 指向原假设（§7.1）');
END;

CREATE TRIGGER trg_hypothesis_no_delete
BEFORE DELETE ON hypothesis
BEGIN
    SELECT RAISE(ABORT, '假设不可删除：作废请把 status 置为 abandoned 或 rejected');
END;
