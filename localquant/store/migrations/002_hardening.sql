-- =============================================================================
-- 002 数据写入前的硬约束（DB-001 的 F1 / F2 / F4 / F5 / F7）
--
-- 为什么用「重建表」而不是 ALTER：
--   SQLite 不支持给已有表追加 CHECK 约束。F1（时间格式）与 F5（股票代码格式）
--   都是 CHECK，只能靠 12 步重建流程实现。
--
-- 为什么可以安全重建：
--   执行前用 CHECK(n = 0) 的临时表断言 event / prediction / hypothesis / run
--   四张表都为空。任何一张有数据，迁移立即 ABORT，不会静默丢数据。
--   这是刻意的：宁可迁移失败，不可悄悄重建一张有数据的表。
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 步骤 0：空表断言（有数据即中止）
-- ---------------------------------------------------------------------------
CREATE TEMP TABLE _guard_event (n INTEGER NOT NULL CHECK (n = 0));
INSERT INTO _guard_event (n) SELECT COUNT(*) FROM event;
DROP TABLE _guard_event;

CREATE TEMP TABLE _guard_run (n INTEGER NOT NULL CHECK (n = 0));
INSERT INTO _guard_run (n) SELECT COUNT(*) FROM run;
DROP TABLE _guard_run;

CREATE TEMP TABLE _guard_hypothesis (n INTEGER NOT NULL CHECK (n = 0));
INSERT INTO _guard_hypothesis (n) SELECT COUNT(*) FROM hypothesis;
DROP TABLE _guard_hypothesis;

CREATE TEMP TABLE _guard_prediction (n INTEGER NOT NULL CHECK (n = 0));
INSERT INTO _guard_prediction (n) SELECT COUNT(*) FROM prediction;
DROP TABLE _guard_prediction;

-- ---------------------------------------------------------------------------
-- 步骤 1：拆除旧触发器与旧表（子表先于父表）
-- ---------------------------------------------------------------------------
DROP TRIGGER trg_event_no_update;
DROP TRIGGER trg_event_no_delete;
DROP TRIGGER trg_run_no_update;
DROP TRIGGER trg_run_no_delete;
DROP TRIGGER trg_prediction_no_update;
DROP TRIGGER trg_prediction_no_delete;
DROP TRIGGER trg_hypothesis_lock_core;
DROP TRIGGER trg_hypothesis_no_delete;

DROP TABLE prediction;
DROP TABLE hypothesis;
DROP TABLE event;
DROP TABLE run;

-- ---------------------------------------------------------------------------
-- 步骤 2：F5 股票主表（H3 需要按板块、按历史 ST 状态分组统计可执行率）
-- ---------------------------------------------------------------------------
CREATE TABLE instrument (
    stock_code  TEXT PRIMARY KEY
        CHECK (length(stock_code) = 6 AND stock_code NOT GLOB '*[^0-9]*'),
    name        TEXT,
    board       TEXT NOT NULL
        CHECK (board IN ('sse_main', 'szse_main', 'chinext', 'star', 'bse', 'unknown')),
    list_date   TEXT CHECK (list_date IS NULL OR (length(list_date) = 10 AND list_date GLOB '????-??-??')),
    delist_date TEXT CHECK (delist_date IS NULL OR (length(delist_date) = 10 AND delist_date GLOB '????-??-??')),
    created_at  TEXT NOT NULL,
    CHECK (delist_date IS NULL OR list_date IS NULL OR delist_date >= list_date)
);

-- 历史交易状态：ST 不是永久属性，涨跌幅限制随状态与日期变化（§4.4）
CREATE TABLE instrument_status (
    stock_code TEXT NOT NULL REFERENCES instrument(stock_code),
    status     TEXT NOT NULL
        CHECK (status IN ('normal', 'st', 'suspended', 'delisted')),
    valid_from TEXT NOT NULL CHECK (length(valid_from) = 10 AND valid_from GLOB '????-??-??'),
    valid_to   TEXT CHECK (valid_to IS NULL OR (length(valid_to) = 10 AND valid_to GLOB '????-??-??')),
    PRIMARY KEY (stock_code, status, valid_from),
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

-- ---------------------------------------------------------------------------
-- 步骤 3：event（F1 时间格式 + F5 代码格式 + F4 去重 + F7 event_time 可空）
-- ---------------------------------------------------------------------------
CREATE TABLE event (
    event_id                TEXT PRIMARY KEY,
    stock_code              TEXT NOT NULL
        CHECK (length(stock_code) = 6 AND stock_code NOT GLOB '*[^0-9]*'),
    event_type              TEXT NOT NULL
        CHECK (length(trim(event_type)) > 0),

    -- F7：允许为空。不知道就留空，不得用 publish_time 顶替。
    event_time              TEXT
        CHECK (event_time IS NULL OR (
            length(event_time) = 25
            AND event_time GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(event_time, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        )),

    publish_time            TEXT
        CHECK (publish_time IS NULL OR (
            length(publish_time) = 25
            AND publish_time GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(publish_time, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        )),

    publish_time_precision  TEXT NOT NULL
        CHECK (publish_time_precision IN ('minute', 'day', 'unknown')),
    timestamp_confidence    REAL NOT NULL
        CHECK (timestamp_confidence >= 0.0 AND timestamp_confidence <= 1.0),

    ingest_time             TEXT NOT NULL
        CHECK (
            length(ingest_time) = 25
            AND ingest_time GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(ingest_time, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),

    source                  TEXT NOT NULL
        CHECK (length(trim(source)) > 0),
    source_url              TEXT NOT NULL
        CHECK (length(trim(source_url)) > 0),
    raw_path                TEXT NOT NULL
        CHECK (length(trim(raw_path)) > 0),
    raw_sha256              TEXT NOT NULL
        CHECK (length(raw_sha256) = 64),
    content_hash            TEXT NOT NULL,
    revision_no             INTEGER NOT NULL DEFAULT 0
        CHECK (revision_no >= 0),
    supersedes_event_id     TEXT REFERENCES event(event_id),
    created_at              TEXT NOT NULL
        CHECK (
            length(created_at) = 25
            AND created_at GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(created_at, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),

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

    CHECK (publish_time IS NULL OR ingest_time >= publish_time),
    CHECK (event_time IS NULL OR publish_time IS NULL OR event_time <= publish_time),

    CHECK (
        (revision_no = 0 AND supersedes_event_id IS NULL)
        OR
        (revision_no > 0 AND supersedes_event_id IS NOT NULL)
    )
);

CREATE INDEX idx_event_stock_time ON event (stock_code, event_time);
CREATE INDEX idx_event_publish_time ON event (publish_time);
CREATE INDEX idx_event_type ON event (event_type, publish_time_precision);

-- F4：同一份原始文件不得重复入库。重复抓取是探针阶段的常态，必须靠约束兜住。
CREATE UNIQUE INDEX ux_event_raw_file ON event (source, source_url, raw_sha256);

-- ---------------------------------------------------------------------------
-- 步骤 4：hypothesis（时间格式 + 预注册锁定不变）
-- ---------------------------------------------------------------------------
CREATE TABLE hypothesis (
    hypothesis_id           TEXT PRIMARY KEY,
    statement               TEXT NOT NULL CHECK (length(trim(statement)) > 0),
    event_type              TEXT NOT NULL CHECK (length(trim(event_type)) > 0),
    universe                TEXT NOT NULL CHECK (length(trim(universe)) > 0),
    horizon_days            INTEGER NOT NULL CHECK (horizon_days > 0),
    observable              TEXT NOT NULL CHECK (length(trim(observable)) > 0),
    falsification_condition TEXT NOT NULL CHECK (length(trim(falsification_condition)) > 0),
    sample_start            TEXT NOT NULL
        CHECK (length(sample_start) = 10 AND sample_start GLOB '????-??-??'),
    sample_end              TEXT NOT NULL
        CHECK (length(sample_end) = 10 AND sample_end GLOB '????-??-??'),
    cost_assumptions_json   TEXT NOT NULL,
    preregistered_at        TEXT NOT NULL
        CHECK (
            length(preregistered_at) = 25
            AND preregistered_at GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(preregistered_at, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),
    status                  TEXT NOT NULL DEFAULT 'registered'
        CHECK (status IN ('registered', 'testing', 'rejected', 'supported', 'abandoned')),
    revision_of             TEXT REFERENCES hypothesis(hypothesis_id),
    closed_at               TEXT,

    CHECK (sample_end >= sample_start),
    CHECK (revision_of IS NULL OR revision_of <> hypothesis_id)
);

CREATE INDEX idx_hypothesis_status ON hypothesis (status);

-- ---------------------------------------------------------------------------
-- 步骤 5：run（时间格式 + 版本绑定不变）
-- ---------------------------------------------------------------------------
CREATE TABLE run (
    run_id              TEXT PRIMARY KEY,
    agent               TEXT NOT NULL CHECK (length(trim(agent)) > 0),
    model               TEXT NOT NULL CHECK (length(trim(model)) > 0),
    model_version       TEXT,
    prompt_id           TEXT NOT NULL CHECK (length(trim(prompt_id)) > 0),
    prompt_hash         TEXT NOT NULL CHECK (length(prompt_hash) = 64),
    data_version        TEXT NOT NULL CHECK (length(trim(data_version)) > 0),
    as_of               TEXT NOT NULL
        CHECK (
            length(as_of) = 25
            AND as_of GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(as_of, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),
    input_ref           TEXT NOT NULL CHECK (length(trim(input_ref)) > 0),
    params_json         TEXT NOT NULL DEFAULT '{}',
    raw_output_path     TEXT,
    tokens_in           INTEGER CHECK (tokens_in IS NULL OR tokens_in >= 0),
    tokens_out          INTEGER CHECK (tokens_out IS NULL OR tokens_out >= 0),
    cost_usd            REAL CHECK (cost_usd IS NULL OR cost_usd >= 0),
    cache_hit           INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0, 1)),
    latency_ms          INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    status              TEXT NOT NULL CHECK (status IN ('success', 'failed', 'partial')),
    error_message       TEXT,
    started_at          TEXT NOT NULL
        CHECK (
            length(started_at) = 25
            AND started_at GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(started_at, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),
    finished_at         TEXT CHECK (finished_at IS NULL OR (
        length(finished_at) = 25
        AND finished_at GLOB '????-??-??T??:??:??+08:00'
        AND replace(replace(replace(substr(finished_at, 1, 19), '-', ''), ':', ''), 'T', '')
            NOT GLOB '*[^0-9]*'
    )),

    CHECK (cache_hit = 0 OR (tokens_in IS NULL AND tokens_out IS NULL AND cost_usd IS NULL)),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX idx_run_as_of ON run (as_of);
CREATE INDEX idx_run_input ON run (input_ref);
CREATE INDEX idx_run_model ON run (model, model_version);

-- ---------------------------------------------------------------------------
-- 步骤 6：prediction（F2 数据版本一致性）
-- ---------------------------------------------------------------------------
CREATE TABLE prediction (
    prediction_id           TEXT PRIMARY KEY,
    run_id                  TEXT NOT NULL REFERENCES run(run_id),
    event_id                TEXT NOT NULL REFERENCES event(event_id),
    hypothesis_id           TEXT REFERENCES hypothesis(hypothesis_id),
    as_of                   TEXT NOT NULL
        CHECK (
            length(as_of) = 25
            AND as_of GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(as_of, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),
    direction               TEXT NOT NULL CHECK (direction IN ('up', 'down', 'flat')),
    horizon_days            INTEGER NOT NULL CHECK (horizon_days > 0),
    p_up                    REAL CHECK (p_up IS NULL OR (p_up >= 0.0 AND p_up <= 1.0)),
    confidence              REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    evidence_json           TEXT NOT NULL,
    counter_evidence_json   TEXT,
    uncertainty_json        TEXT NOT NULL,
    data_version            TEXT NOT NULL CHECK (length(trim(data_version)) > 0),
    created_at              TEXT NOT NULL
        CHECK (
            length(created_at) = 25
            AND created_at GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(created_at, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        )
);

CREATE INDEX idx_prediction_event ON prediction (event_id);
CREATE INDEX idx_prediction_as_of ON prediction (as_of);

-- ---------------------------------------------------------------------------
-- 步骤 7：触发器（原有 8 个 + F2 数据版本 1 个 = 9 个）
-- ---------------------------------------------------------------------------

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
    SELECT RAISE(ABORT, 'prediction 表只追加：预测写入后不可修改');
END;

CREATE TRIGGER trg_prediction_no_delete
BEFORE DELETE ON prediction
BEGIN
    SELECT RAISE(ABORT, 'prediction 表只追加：不允许删除');
END;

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

-- F2：预测的数据版本必须与其 run 一致，否则实验归因会错位。
-- 注意 WHEN 里先要求 run 存在：run 不存在属于外键的职责，让两者报告的错误不互相掩盖。
CREATE TRIGGER trg_prediction_data_version
BEFORE INSERT ON prediction
FOR EACH ROW
WHEN EXISTS (SELECT 1 FROM run r WHERE r.run_id = NEW.run_id)
 AND NEW.data_version IS NOT (SELECT r.data_version FROM run r WHERE r.run_id = NEW.run_id)
BEGIN
    SELECT RAISE(ABORT, 'prediction.data_version 必须与其 run 的 data_version 一致（DB-001 F2）');
END;
