-- User-scoped API keys for transient training containers.
CREATE TABLE IF NOT EXISTS user_api_keys (
  key_id           TEXT PRIMARY KEY,
  username         TEXT NOT NULL,
  label            TEXT NOT NULL,
  token_sha256     TEXT NOT NULL UNIQUE,
  enabled          BOOLEAN NOT NULL DEFAULT TRUE,
  issued_at_ms     BIGINT NOT NULL,
  last_used_at_ms  BIGINT
);
CREATE INDEX IF NOT EXISTS user_api_keys_user_idx ON user_api_keys (username, issued_at_ms DESC);

CREATE TABLE IF NOT EXISTS user_run_owners (
  run_id    TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
  username  TEXT NOT NULL,
  key_id    TEXT NOT NULL REFERENCES user_api_keys(key_id)
);
CREATE INDEX IF NOT EXISTS user_run_owners_user_idx ON user_run_owners (username, run_id);
