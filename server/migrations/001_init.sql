-- trainlive schema v1  (docs/02 §2.9 + docs/03 §2 F1–F12 修正)
-- 目标库：PostgreSQL 16；仅使用 PG 专属特性（JSONB / ON CONFLICT / 部分索引）
-- 幂等：全部 IF NOT EXISTS，可重复执行（migrate.py 用 pg_advisory_lock 串行化）

-- ---------------------------------------------------------------------------
-- 全局服务端单调序号：Q9 增量游标的基础
-- ---------------------------------------------------------------------------
CREATE SEQUENCE IF NOT EXISTS record_seq;

CREATE TABLE IF NOT EXISTS schema_migrations (
  version       TEXT PRIMARY KEY,
  applied_at_ms BIGINT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 节点登记（F1：node_id 显式配置；dmi_serial 用于身份冲突告警；token 只存 sha256）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS nodes (
  node_id          TEXT PRIMARY KEY,
  hostname         TEXT,
  pod_ip           TEXT,
  dmi_serial       TEXT,                       -- F1：/sys/class/dmi/id/product_serial
  boot_id          TEXT,                       -- F1：运行实例 ID
  token_sha256     TEXT NOT NULL,              -- 明文 token 仅创建时返回一次
  token_rotated_ms BIGINT NOT NULL,
  created_at_ms    BIGINT NOT NULL,
  last_seen_ms     BIGINT,
  enabled          BOOLEAN NOT NULL DEFAULT TRUE,
  tags             JSONB NOT NULL DEFAULT '{}'::jsonb,
  sys_snapshot     JSONB
);
CREATE INDEX IF NOT EXISTS nodes_dmi_idx ON nodes (dmi_serial);

-- ---------------------------------------------------------------------------
-- run 主表
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS runs (
  run_id            TEXT PRIMARY KEY,
  client_run_id     TEXT NOT NULL,
  project           TEXT NOT NULL,
  run_name          TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'running',   -- running|finished|failed|aborted
  provisional       BOOLEAN NOT NULL DEFAULT FALSE,
  node_id           TEXT,                              -- 主节点（Q1 过滤用）；全量见 nodes
  nodes             JSONB NOT NULL DEFAULT '[]'::jsonb,
  started_at_ms     BIGINT NOT NULL,
  finished_at_ms    BIGINT,
  last_heartbeat_ms BIGINT,
  duration_s        DOUBLE PRECISION,
  last_step         INTEGER,
  total_steps       INTEGER,
  launcher          JSONB,
  framework         JSONB,
  config            JSONB,
  expected          JSONB,
  final             JSONB,
  summary           JSONB,
  tags              JSONB NOT NULL DEFAULT '{}'::jsonb,
  counters          JSONB NOT NULL DEFAULT '{}'::jsonb,
  finish_count      INTEGER NOT NULL DEFAULT 0,
  -- 反规范化（Q1 在 5000 run 下的响应时间要求；ingest 时维护）
  last_loss         DOUBLE PRECISION,
  best_val_loss     DOUBLE PRECISION,
  created_at_ms     BIGINT NOT NULL,
  UNIQUE (project, client_run_id)
);
CREATE INDEX IF NOT EXISTS runs_started_idx  ON runs (started_at_ms DESC);
CREATE INDEX IF NOT EXISTS runs_project_idx  ON runs (project, started_at_ms DESC);
CREATE INDEX IF NOT EXISTS runs_status_idx   ON runs (status, started_at_ms DESC);
CREATE INDEX IF NOT EXISTS runs_node_idx     ON runs (node_id, started_at_ms DESC);

-- ---------------------------------------------------------------------------
-- 指标点：主键即去重键；seq 做 LWW（后到的更大 seq 覆盖）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS metric_points (
  run_id    TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  stream    TEXT NOT NULL,                     -- train|val|aux
  step      INTEGER NOT NULL,
  metric    TEXT NOT NULL,
  value     DOUBLE PRECISION NOT NULL,
  seq       BIGINT NOT NULL,
  ts_ms     BIGINT NOT NULL,                   -- 校正后（ts_unix_ms + clock.offset_ms）
  raw_ts_ms BIGINT,                            -- 客户端原始时间戳（审计）
  srv_seq   BIGINT NOT NULL,                   -- Q9 增量游标
  PRIMARY KEY (run_id, stream, step, metric)
);
CREATE INDEX IF NOT EXISTS metric_points_series_idx ON metric_points (run_id, stream, metric, step);
CREATE INDEX IF NOT EXISTS metric_points_srv_idx    ON metric_points (run_id, srv_seq);

-- ---------------------------------------------------------------------------
-- 事件时间线
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
  run_id    TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  event_id  TEXT NOT NULL,
  kind      TEXT NOT NULL,
  severity  TEXT NOT NULL DEFAULT 'info',
  step      INTEGER,
  ts_ms     BIGINT NOT NULL,
  raw_ts_ms BIGINT,
  seq       BIGINT NOT NULL,
  message   TEXT,
  payload   JSONB NOT NULL DEFAULT '{}'::jsonb,
  srv_seq   BIGINT NOT NULL,
  PRIMARY KEY (run_id, event_id)
);
CREATE INDEX IF NOT EXISTS events_timeline_idx ON events (run_id, ts_ms);
CREATE INDEX IF NOT EXISTS events_srv_idx      ON events (run_id, srv_seq);
CREATE INDEX IF NOT EXISTS events_kind_idx     ON events (kind, ts_ms DESC);

-- ---------------------------------------------------------------------------
-- 硬件采样（F2：cards 变长，禁止硬编码 8；F3：partial 表示轮转抽卡）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS hw_samples (
  run_id     TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id    TEXT NOT NULL,
  sample_seq BIGINT NOT NULL,
  ts_ms      BIGINT NOT NULL,
  raw_ts_ms  BIGINT,
  interval_s REAL NOT NULL DEFAULT 15,
  partial    BOOLEAN NOT NULL DEFAULT FALSE,
  sample_duration_ms REAL,
  cards      JSONB NOT NULL,                    -- [{card_id,npu_id,chip_id,serial,...}]
  host       JSONB NOT NULL DEFAULT '{}'::jsonb,
  srv_seq    BIGINT NOT NULL,
  PRIMARY KEY (run_id, node_id, sample_seq)
);
CREATE INDEX IF NOT EXISTS hw_samples_time_idx ON hw_samples (run_id, node_id, ts_ms);
CREATE INDEX IF NOT EXISTS hw_samples_srv_idx  ON hw_samples (run_id, srv_seq);
CREATE INDEX IF NOT EXISTS hw_samples_node_time_idx ON hw_samples (node_id, ts_ms DESC);

-- ---------------------------------------------------------------------------
-- 分钟聚合（docs/03 §6：写入时同步生成，永久保留）
-- 结构：每 (run,node,minute) 一行；per-card 数组按 card_id 顺序对齐
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS hw_rollup_1m (
  run_id          TEXT NOT NULL,
  node_id         TEXT NOT NULL,
  bucket_start_ms BIGINT NOT NULL,             -- ts_ms - ts_ms % 60000
  n_samples       INTEGER NOT NULL DEFAULT 0,
  cards           JSONB NOT NULL,              -- {card_ids:[...], util_avg:[...], ...}
  host            JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at_ms   BIGINT NOT NULL,
  PRIMARY KEY (run_id, node_id, bucket_start_ms)
);
CREATE INDEX IF NOT EXISTS hw_rollup_1m_time_idx ON hw_rollup_1m (node_id, bucket_start_ms DESC);
CREATE INDEX IF NOT EXISTS hw_rollup_1m_bucket_idx ON hw_rollup_1m (bucket_start_ms);

-- ---------------------------------------------------------------------------
-- 系统配置快照
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sys_snapshots (
  run_id      TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id     TEXT NOT NULL,
  snapshot_id TEXT NOT NULL,
  ts_ms       BIGINT NOT NULL,
  doc         JSONB NOT NULL,
  PRIMARY KEY (run_id, node_id, snapshot_id)
);
CREATE INDEX IF NOT EXISTS sys_snapshots_time_idx ON sys_snapshots (run_id, node_id, ts_ms DESC);

-- ---------------------------------------------------------------------------
-- 资产（F5：内容寻址 + 硬链接感知；manifest 记录 relpath→blob_sha256）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS assets (
  asset_id         TEXT PRIMARY KEY,
  run_id           TEXT REFERENCES runs(run_id) ON DELETE CASCADE,
  node_id          TEXT NOT NULL,
  kind             TEXT NOT NULL,
  name             TEXT NOT NULL,
  step             INTEGER,
  path             TEXT NOT NULL,
  location         JSONB NOT NULL DEFAULT '{}'::jsonb,
  size_bytes       BIGINT,
  unique_bytes     BIGINT,                      -- F5：去重后需传输/存储的字节
  dedup_ratio      REAL,                        -- F5：1 - unique/apparent
  file_count       INTEGER,
  largest_file_bytes BIGINT,
  manifest_sha256  TEXT,
  manifest_ref     TEXT,
  manifest         JSONB,                       -- F5：{files:[{relpath,size,blob_sha256,ino,group}],...}
  format           TEXT,
  keep             BOOLEAN NOT NULL DEFAULT FALSE,
  archive          JSONB NOT NULL DEFAULT '{"state":"none"}'::jsonb,
  model_ref        JSONB,
  tags             JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at_ms    BIGINT NOT NULL,
  updated_at_ms    BIGINT,
  UNIQUE (node_id, path)
);
CREATE INDEX IF NOT EXISTS assets_run_idx    ON assets (run_id, created_at_ms DESC);
CREATE INDEX IF NOT EXISTS assets_kind_idx   ON assets (kind, created_at_ms DESC);

-- ---------------------------------------------------------------------------
-- 数据集条目
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS datasets (
  dataset_id   TEXT PRIMARY KEY,
  node_id      TEXT,
  name         TEXT NOT NULL,
  role         TEXT NOT NULL,
  format       TEXT NOT NULL,
  path         TEXT NOT NULL,
  location     JSONB NOT NULL DEFAULT '{}'::jsonb,
  file_count   INTEGER,
  size_bytes   BIGINT,
  sha256       TEXT,
  num_samples  BIGINT,
  num_tokens   BIGINT,
  schema       JSONB,
  meta         JSONB NOT NULL DEFAULT '{}'::jsonb,
  tags         JSONB NOT NULL DEFAULT '{}'::jsonb,
  previewable  BOOLEAN NOT NULL DEFAULT TRUE,
  run_id       TEXT,
  created_at_ms BIGINT NOT NULL,
  UNIQUE (node_id, path, sha256)
);
CREATE INDEX IF NOT EXISTS datasets_role_idx ON datasets (role, created_at_ms DESC);

-- ---------------------------------------------------------------------------
-- 归档作业（F5/F6：内容寻址、配额闸门、lease 至少一次、delete_source 二次确认）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS archive_jobs (
  job_id            TEXT PRIMARY KEY,
  asset_id          TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
  run_id            TEXT,
  node_id           TEXT,
  method            TEXT NOT NULL DEFAULT 'auto',      -- push-upload|rsync-ssh|nfs-local
  source_path       TEXT NOT NULL,
  target_root       TEXT NOT NULL,
  target_path       TEXT,
  state             TEXT NOT NULL,                     -- queued|leased|running|verifying|archived|failed|canceled
  delete_source     BOOLEAN NOT NULL DEFAULT FALSE,
  verify_mode       TEXT NOT NULL DEFAULT 'manifest',
  bwlimit_kbps      INTEGER,
  bytes_total       BIGINT,
  bytes_done        BIGINT NOT NULL DEFAULT 0,
  unique_bytes      BIGINT,
  files_total       INTEGER,
  files_done        INTEGER NOT NULL DEFAULT 0,
  rate_bps          BIGINT,
  eta_s             INTEGER,
  dedup_ratio       REAL,
  lease_owner       TEXT,
  lease_token       TEXT,
  lease_expires_ms  BIGINT,
  attempts          INTEGER NOT NULL DEFAULT 0,
  precheck          JSONB,
  source_manifest   JSONB,
  error             TEXT,
  log_tail          JSONB NOT NULL DEFAULT '[]'::jsonb,
  cancel_requested  BOOLEAN NOT NULL DEFAULT FALSE,
  created_at_ms     BIGINT NOT NULL,
  started_at_ms     BIGINT,
  finished_at_ms    BIGINT
);
CREATE INDEX IF NOT EXISTS archive_jobs_state_idx ON archive_jobs (state, created_at_ms);
CREATE INDEX IF NOT EXISTS archive_jobs_asset_idx ON archive_jobs (asset_id, created_at_ms DESC);
-- 同一资产同时只允许一个未完成作业（幂等 + lease 的基础）
CREATE UNIQUE INDEX IF NOT EXISTS archive_jobs_active_uniq
  ON archive_jobs (asset_id) WHERE state IN ('queued','leased','running','verifying');

-- ---------------------------------------------------------------------------
-- 批次幂等台账
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingest_batches (
  batch_id       TEXT PRIMARY KEY,
  run_id         TEXT,
  session_id     TEXT,
  node_id        TEXT,
  stream         TEXT,
  seq_lo         BIGINT,
  seq_hi         BIGINT,
  n_records      INTEGER NOT NULL DEFAULT 0,
  n_applied      INTEGER NOT NULL DEFAULT 0,
  n_rejected     INTEGER NOT NULL DEFAULT 0,
  is_replay      BOOLEAN NOT NULL DEFAULT FALSE,
  received_at_ms BIGINT NOT NULL,
  state          TEXT NOT NULL DEFAULT 'applied',      -- applied|rejected
  error          TEXT
);
CREATE INDEX IF NOT EXISTS ingest_batches_run_idx ON ingest_batches (run_id, received_at_ms DESC);
CREATE INDEX IF NOT EXISTS ingest_batches_time_idx ON ingest_batches (received_at_ms DESC);

-- ---------------------------------------------------------------------------
-- 客户端会话（seq 缺口检测）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS client_sessions (
  session_id   TEXT PRIMARY KEY,
  run_id       TEXT,
  node_id      TEXT,
  role         TEXT,
  started_ms   BIGINT NOT NULL,
  last_seen_ms BIGINT,
  last_seq     JSONB NOT NULL DEFAULT '{}'::jsonb,   -- {"hw":412,"train":137}
  gap_count    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS client_sessions_run_idx ON client_sessions (run_id);

-- ---------------------------------------------------------------------------
-- 文本 blob（配置/脚本/日志/manifest/数据集预览）—— 只存小文件
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS blobs (
  blob_id      TEXT PRIMARY KEY,
  run_id       TEXT,
  name         TEXT,
  kind         TEXT,
  sha256       TEXT NOT NULL,
  size_bytes   BIGINT NOT NULL,
  content      BYTEA NOT NULL,
  created_at_ms BIGINT NOT NULL,
  UNIQUE (sha256, size_bytes)
);
CREATE INDEX IF NOT EXISTS blobs_run_idx ON blobs (run_id, created_at_ms DESC);
