CREATE TABLE IF NOT EXISTS executions(
 id uuid PRIMARY KEY, task_id uuid NOT NULL REFERENCES tasks(id),
 kind text NOT NULL DEFAULT 'manual-simulation' CHECK(kind='manual-simulation'),
 status text NOT NULL CHECK(status IN ('running','completed','invalidated')),
 actor_id bigint NOT NULL, actor_name text NOT NULL, config_version integer NOT NULL,
 policy_digest char(64) NOT NULL, base_sha varchar(40) NOT NULL,
 started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 result jsonb NOT NULL DEFAULT '{}', UNIQUE(task_id,id));
CREATE TABLE IF NOT EXISTS artifacts(
 id uuid PRIMARY KEY, task_id uuid NOT NULL REFERENCES tasks(id), execution_id uuid NOT NULL,
 kind text NOT NULL CHECK(kind='simulation-evidence'), content jsonb NOT NULL,
 digest char(64) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(task_id,execution_id) REFERENCES executions(task_id,id),
 UNIQUE(execution_id,kind), UNIQUE(task_id,id));
CREATE TABLE IF NOT EXISTS approvals(
 id uuid PRIMARY KEY, task_id uuid NOT NULL REFERENCES tasks(id), execution_id uuid NOT NULL,
 artifact_id uuid NOT NULL, artifact_digest char(64) NOT NULL,
 config_version integer NOT NULL, control_generation integer NOT NULL, policy_digest char(64) NOT NULL, base_sha varchar(40) NOT NULL,
 task_version integer NOT NULL, reviewer_id bigint NOT NULL,
 kind text NOT NULL CHECK(kind IN ('request','approve','reject')),
 request_id uuid REFERENCES approvals(id), actor_id bigint NOT NULL, actor_name text NOT NULL,
 event_key varchar(120) NOT NULL, payload_hash char(64) NOT NULL,
 reason varchar(1000) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(task_id,execution_id) REFERENCES executions(task_id,id),
 FOREIGN KEY(task_id,artifact_id) REFERENCES artifacts(task_id,id),
 CHECK((kind='request' AND request_id IS NULL) OR (kind<>'request' AND request_id IS NOT NULL)),
 UNIQUE(task_id,event_key));
CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_request_per_execution ON approvals(execution_id) WHERE kind='request';
CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_decision_per_request ON approvals(request_id) WHERE kind<>'request';
INSERT INTO schema_versions(version) VALUES(3) ON CONFLICT DO NOTHING;
