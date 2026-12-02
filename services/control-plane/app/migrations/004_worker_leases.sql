ALTER TABLE executions DROP CONSTRAINT IF EXISTS executions_kind_check;
ALTER TABLE executions ADD CONSTRAINT executions_kind_check CHECK(kind IN ('manual-simulation','worker'));

CREATE TABLE IF NOT EXISTS worker_leases(
 id uuid PRIMARY KEY,
 task_id uuid NOT NULL REFERENCES tasks(id),
 execution_id uuid NOT NULL REFERENCES executions(id),
 worker_id varchar(120) NOT NULL,
 request_key varchar(120) NOT NULL,
 lease_generation integer NOT NULL,
 status text NOT NULL CHECK(status IN ('active','completed','cancelled','expired')),
 token_hash char(64) NOT NULL,
 policy_digest char(64) NOT NULL,
 base_sha varchar(40) NOT NULL,
 issued_at timestamptz NOT NULL DEFAULT now(),
 heartbeat_at timestamptz NOT NULL DEFAULT now(),
 expires_at timestamptz NOT NULL,
 finished_at timestamptz,
 result jsonb NOT NULL DEFAULT '{}',
 UNIQUE(worker_id,request_key),
 UNIQUE(task_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS worker_leases_one_active_task ON worker_leases(task_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS worker_leases_expiry ON worker_leases(status,expires_at);
INSERT INTO schema_versions(version) VALUES(4) ON CONFLICT DO NOTHING;
GRANT SELECT,INSERT,UPDATE ON executions,worker_leases TO fde_control;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO fde_control;
