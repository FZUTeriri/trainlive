CREATE TABLE IF NOT EXISTS agent_machines (
    node_id text PRIMARY KEY REFERENCES nodes(node_id),
    public_key text NOT NULL,
    audience text NOT NULL,
    enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS agent_users (
    node_id text NOT NULL REFERENCES agent_machines(node_id),
    uid bigint NOT NULL,
    username text NOT NULL,
    project text NOT NULL UNIQUE,
    token_sha256 text NOT NULL UNIQUE,
    enabled boolean NOT NULL DEFAULT true,
    issued_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, uid)
);
CREATE TABLE IF NOT EXISTS agent_nonces (
    node_id text NOT NULL REFERENCES agent_machines(node_id),
    nonce text NOT NULL,
    issued_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, nonce)
);
CREATE INDEX IF NOT EXISTS agent_nonces_issued_at ON agent_nonces (issued_at);
CREATE TABLE IF NOT EXISTS agent_run_owners (
    run_id text PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id text NOT NULL,
    uid bigint NOT NULL,
    FOREIGN KEY (node_id, uid) REFERENCES agent_users(node_id, uid)
);
