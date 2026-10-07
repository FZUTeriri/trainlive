-- trainlive schema v1.1（对应 docs/03 v1.1：F13 completeness 落库；F14 key_params 白名单配合）
-- 追加式迁移：只加列/表，不改已有列语义（契约 §7 只允许追加）

-- F13：归档完成判据由节点侧 agent 计算并上报，服务端**存储 + 展示**（Q10/M9 返回）
ALTER TABLE assets ADD COLUMN IF NOT EXISTS completeness JSONB;

-- F14：key_params 白名单服务端兜底回填（从 config.yaml blob 里抽取），便于审计
ALTER TABLE runs ADD COLUMN IF NOT EXISTS config_sources JSONB NOT NULL DEFAULT '[]'::jsonb;

-- F3 修订：逐卡字段级新鲜度（最后已知值 + 各自 ts）。
-- 结构存于 hw_samples.cards[i].field_ts = {<field>: <unix_ms>}，
-- 另外提供一个便于 SQL 排查的汇总列（非权威，权威在 cards 内）。
ALTER TABLE hw_samples ADD COLUMN IF NOT EXISTS field_freshness JSONB;

CREATE INDEX IF NOT EXISTS hw_samples_run_node_seq_idx ON hw_samples (run_id, node_id, sample_seq DESC);
