-- trainlive schema v1.2：`assets` 需要与服务端单调序号统一（Q9 增量游标）
--
-- 背景：Q9 的 `next_seq` 取各表 `srv_seq` 的最大值，`assets` 之前没有该列，
-- 导致 `GET /runs/{id}/incremental` 直接报 `column "srv_seq" does not exist`。
-- 资产也是增量的一部分（归档状态变化要推给页面），因此补齐。

ALTER TABLE assets ADD COLUMN IF NOT EXISTS srv_seq BIGINT;
UPDATE assets SET srv_seq = nextval('record_seq') WHERE srv_seq IS NULL;
CREATE INDEX IF NOT EXISTS assets_srv_idx ON assets (run_id, srv_seq);
