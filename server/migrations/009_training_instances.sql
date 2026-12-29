-- Apply after 007_user_api_keys.sql. Dynamic instances never enter the physical nodes table.
-- Existing physical nodes may retain a secondary credential after a node merge.
ALTER TABLE nodes ADD COLUMN IF NOT EXISTS secondary_token_sha256 TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS nodes_secondary_token_sha256_unique ON nodes (secondary_token_sha256)
  WHERE secondary_token_sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS training_instances (
  instance_id TEXT PRIMARY KEY,
  registration_id UUID NOT NULL,
  key_id TEXT NOT NULL REFERENCES user_api_keys(key_id),
  token_sha256 TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL,
  hostname TEXT NOT NULL,
  os_user TEXT NOT NULL,
  architecture TEXT NOT NULL,
  reported_ip TEXT,
  container_id TEXT,
  created_at_ms BIGINT NOT NULL,
  last_seen_ms BIGINT NOT NULL,
  revoked_at_ms BIGINT,
  archived_at_ms BIGINT,
  UNIQUE (key_id, registration_id)
);
CREATE INDEX IF NOT EXISTS training_instances_key_idx ON training_instances (key_id, last_seen_ms DESC);
ALTER TABLE user_run_owners ADD COLUMN IF NOT EXISTS instance_id TEXT REFERENCES training_instances(instance_id);
CREATE INDEX IF NOT EXISTS user_run_owners_instance_idx ON user_run_owners (instance_id);
