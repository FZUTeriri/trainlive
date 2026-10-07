-- trainlive schema v1.4（追加式）：给"服务端内部游标列" `srv_seq` 补默认值。
--
-- 背景（verifier 实测被绊）：`hw_samples.srv_seq` 等列是 `NOT NULL` 且**无默认值**，
-- 它们是服务端内部记账列（Q9 增量游标），`docs/02 §2.9` 的 DDL 里没有；
-- 结果任何"运维/修复脚本直插"都必须显式提供，否则 `null value in column "srv_seq" violates not-null`。
--
-- 语义：`srv_seq` 取全局序列 `record_seq` 的下一个值（单调，跨表可比）。
-- 显式传值的路径（ingest 里的 `nextval('record_seq')`）不受影响 —— 显式值优先于 DEFAULT。

ALTER TABLE hw_samples    ALTER COLUMN srv_seq SET DEFAULT nextval('record_seq');
ALTER TABLE metric_points ALTER COLUMN srv_seq SET DEFAULT nextval('record_seq');
ALTER TABLE events        ALTER COLUMN srv_seq SET DEFAULT nextval('record_seq');
-- assets.srv_seq 可空（migrations/003 加的）：补默认值，避免直插后 Q9 看不到该资产的增量
ALTER TABLE assets        ALTER COLUMN srv_seq SET DEFAULT nextval('record_seq');
UPDATE assets SET srv_seq = nextval('record_seq') WHERE srv_seq IS NULL;
