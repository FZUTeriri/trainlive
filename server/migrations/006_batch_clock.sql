-- trainlive schema v1.5（追加式）：持久化客户端上报的**时钟校正信息**（批次级 provenance）。
--
-- 背景（Lead 裁决 + cp0-recon 实测）：CP0 是 k8s Pod、宿主机从未跑 NTP，节点时钟比 cpu75
-- **固定慢 7288 ms 且 90 秒零漂移**；容器内无法校时（无 CAP_SYS_TIME / 无 chrony）。
-- v1 的 UI 不应用该偏移（单节点只是整体平移），但**多节点场景必须能校正**，
-- 而校正的前提是"历史数据里留着当时的偏移量"——批次一旦被接受，信封就丢了，事后无法重建。
--
-- 说明：
-- * 行级时间戳已经同时存了 `ts_ms`（校正后）与 `raw_ts_ms`（原始），
--   因此"当时用了多少偏移"可以逐行反推（`ts_ms - raw_ts_ms`）；
-- * 但 `rtt_ms` / `skew_warn` / "报了什么 vs 用了什么" 只能靠批次级记录；
-- * `clock_offset_applied=false` 表示 |offset| 超过服务端采纳上限（600 s）被忽略，
--   但原始上报值仍然保留，便于事后判断是数据问题还是时钟问题。

ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS clock_offset_ms DOUBLE PRECISION;
ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS clock_rtt_ms DOUBLE PRECISION;
ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS clock_skew_warn BOOLEAN;
ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS clock_synced_at_ms BIGINT;
ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS clock_offset_applied BOOLEAN;

CREATE INDEX IF NOT EXISTS ingest_batches_clock_idx
    ON ingest_batches (run_id, received_at_ms DESC)
    WHERE clock_offset_ms IS NOT NULL;
