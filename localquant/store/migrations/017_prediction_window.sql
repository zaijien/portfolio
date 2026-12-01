-- =============================================================================
-- 017 prediction 落库预测窗口（原始窗口 + 日历版本）
--
-- 依据：docs/TIME-MODEL-多精度行情与交易日预测设计.md v3 §8.2
--
-- 为什么必须落库：
--   现在窗口只在内存里算出来用于评估，prediction 表只有 as_of + horizon_days。
--   一旦交易日历修订（calendar_version 变化），同一条预测的窗口就无法复现，
--   评估结果会随日历版本静默漂移。
--
-- 设计约束（F1）：
--   window_length 是**派生展示字段**，由 start/end 与交易日历推导，
--   不得参与窗口匹配、冲突判定或 metric_comparable。
--
-- 历史行：全部留 NULL（F2），读取时重建并标 reconstructed；
--   日历版本无法确认时标 legacy_window_unresolved，禁止用当前日历回填。
-- =============================================================================

ALTER TABLE prediction ADD COLUMN window_type TEXT
    CHECK (window_type IS NULL OR window_type IN ('forward', 'backward'));

ALTER TABLE prediction ADD COLUMN window_start TEXT
    CHECK (window_start IS NULL OR (
        length(window_start) = 10
        AND window_start GLOB '????-??-??'
        AND replace(window_start, '-', '') NOT GLOB '*[^0-9]*'
    ));

ALTER TABLE prediction ADD COLUMN window_end TEXT
    CHECK (window_end IS NULL OR (
        length(window_end) = 10
        AND window_end GLOB '????-??-??'
        AND replace(window_end, '-', '') NOT GLOB '*[^0-9]*'
    ));

ALTER TABLE prediction ADD COLUMN window_unit TEXT
    CHECK (window_unit IS NULL OR window_unit = 'trading_day');

ALTER TABLE prediction ADD COLUMN window_length INTEGER
    CHECK (window_length IS NULL OR window_length > 0);

ALTER TABLE prediction ADD COLUMN calendar_version TEXT
    CHECK (calendar_version IS NULL OR length(trim(calendar_version)) > 0);

ALTER TABLE prediction ADD COLUMN information_cutoff_at TEXT
    CHECK (information_cutoff_at IS NULL OR (
        length(information_cutoff_at) = 25
        AND information_cutoff_at GLOB '????-??-??T??:??:??+08:00'
    ));
