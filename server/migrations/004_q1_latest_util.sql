-- 追加（append-only）：Q1 列表页需要"当前卡利用率"，取该 run 最新一次硬件采样。
-- 需要一个 (run_id, ts_ms DESC) 索引，否则 5000 run 的列表会退化成逐 run 全表扫描。
CREATE INDEX IF NOT EXISTS hw_samples_run_ts_idx ON hw_samples (run_id, ts_ms DESC);
