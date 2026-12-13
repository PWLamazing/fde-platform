-- FR-002: PostgreSQL durable job queue for independent fde-v2-worker container

CREATE TABLE IF NOT EXISTS v2_worker_jobs (
    id uuid PRIMARY KEY,
    job_type text NOT NULL,
    requirement_id uuid,
    subtask_id uuid,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 2,
    worker_id text NOT NULL DEFAULT '',
    lease_expires_at timestamptz,
    heartbeat_at timestamptz,
    last_error text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_v2_worker_jobs_claim ON v2_worker_jobs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_v2_worker_jobs_req ON v2_worker_jobs (requirement_id);
CREATE INDEX IF NOT EXISTS idx_v2_worker_jobs_lease ON v2_worker_jobs (status, lease_expires_at);
