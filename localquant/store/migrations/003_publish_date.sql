-- =============================================================================
-- 003 分离 publish_date 与 publish_time
--
-- 触发原因（DATA-PROBE-001 首次运行发现）：
--   巨潮 20 条样本中有 12 条的 announcementTime 是 00:00:00——数据源只有日期。
--   在 002 的模型下，day 精度要求 publish_time 为 NULL，于是**日期也一并丢失**，
--   导致这些事件无法按日期关联行情，H3（可执行性）根本无法开展。
--
-- 修正：日期与时刻分离
--   publish_date —— 发布日期，永远已知，NOT NULL，用于按日关联与聚合
--   publish_time —— 精确时刻，可能未知，NULL 表示「不知道」，绝不补造
--
-- 与 ADR-001 决策 2 一致：宁可留空，不许用 00:00 冒充时刻。
-- =============================================================================

-- 空表断言：只允许在无历史数据时重建（本迁移执行时 DB 由 migrations 全新构建）
CREATE TEMP TABLE _guard_event3 (n INTEGER NOT NULL CHECK (n = 0));
INSERT INTO _guard_event3 (n) SELECT COUNT(*) FROM event;
DROP TABLE _guard_event3;

DROP TABLE event;

CREATE TABLE event (
    event_id                TEXT PRIMARY KEY,
    stock_code              TEXT NOT NULL
        CHECK (length(stock_code) = 6 AND stock_code NOT GLOB '*[^0-9]*'),
    event_type              TEXT NOT NULL
        CHECK (length(trim(event_type)) > 0),

    -- 发布日期：永远已知
    publish_date            TEXT NOT NULL
        CHECK (
            length(publish_date) = 10
            AND publish_date GLOB '????-??-??'
            AND replace(publish_date, '-', '') NOT GLOB '*[^0-9]*'
        ),

    -- 精确时刻：可能未知，绝不补造
    publish_time            TEXT
        CHECK (publish_time IS NULL OR (
            length(publish_time) = 25
            AND publish_time GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(publish_time, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        )),

    event_time              TEXT
        CHECK (event_time IS NULL OR (
            length(event_time) = 25
            AND event_time GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(event_time, 1, 19), '-', ''), ':', ''), 'T', '')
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

    source                  TEXT NOT NULL CHECK (length(trim(source)) > 0),
    source_url              TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    raw_path                TEXT NOT NULL CHECK (length(trim(raw_path)) > 0),
    raw_sha256              TEXT NOT NULL CHECK (length(raw_sha256) = 64),
    content_hash            TEXT NOT NULL,
    revision_no             INTEGER NOT NULL DEFAULT 0 CHECK (revision_no >= 0),
    supersedes_event_id     TEXT REFERENCES event(event_id),
    created_at              TEXT NOT NULL
        CHECK (
            length(created_at) = 25
            AND created_at GLOB '????-??-??T??:??:??+08:00'
            AND replace(replace(replace(substr(created_at, 1, 19), '-', ''), ':', ''), 'T', '')
                NOT GLOB '*[^0-9]*'
        ),

    -- 精度 / 时刻 / 置信度三者自洽（与 store/rules.py 等价）
    CHECK (
        (publish_time_precision = 'minute'
             AND publish_time IS NOT NULL
             AND timestamp_confidence <= 0.95)
        OR
        (publish_time_precision = 'day'
             AND publish_time IS NULL
             AND timestamp_confidence <= 0.50)
        OR
        (publish_time_precision = 'unknown'
             AND publish_time IS NULL
             AND timestamp_confidence = 0.0)
    ),

    -- 时刻必须落在发布日当天，防止日期与时刻来自不同记录
    CHECK (publish_time IS NULL OR substr(publish_time, 1, 10) = publish_date),
    CHECK (publish_time IS NULL OR ingest_time >= publish_time),
    CHECK (publish_date <= substr(ingest_time, 1, 10)),
    CHECK (event_time IS NULL OR publish_time IS NULL OR event_time <= publish_time),

    CHECK (
        (revision_no = 0 AND supersedes_event_id IS NULL)
        OR
        (revision_no > 0 AND supersedes_event_id IS NOT NULL)
    )
);

CREATE INDEX idx_event_stock_date ON event (stock_code, publish_date);
CREATE INDEX idx_event_publish_date ON event (publish_date);
CREATE INDEX idx_event_type ON event (event_type, publish_time_precision);
CREATE UNIQUE INDEX ux_event_raw_file ON event (source, source_url, raw_sha256);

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
