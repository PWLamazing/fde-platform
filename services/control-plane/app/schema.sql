CREATE TABLE IF NOT EXISTS schema_versions(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS control_settings(id integer PRIMARY KEY CHECK(id=1), frozen boolean NOT NULL DEFAULT false, reason text NOT NULL DEFAULT '', generation integer NOT NULL DEFAULT 1);
INSERT INTO control_settings(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS oauth_states(state_hash text PRIMARY KEY, verifier_cipher text NOT NULL, expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(sid_hash text PRIMARY KEY, user_id bigint NOT NULL, username text NOT NULL, token_cipher text NOT NULL, csrf text NOT NULL, expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS projects(id integer PRIMARY KEY, gitlab_project_id bigint NOT NULL UNIQUE, path text NOT NULL, label text NOT NULL);
INSERT INTO projects(id,gitlab_project_id,path,label) VALUES(1,2,'fde-pilot/sample-api','FDE 隔离试点') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS tasks(
 id uuid PRIMARY KEY, project_id integer NOT NULL REFERENCES projects(id), creator_id bigint NOT NULL,
 creator_name text NOT NULL, title varchar(160) NOT NULL, description varchar(8000) NOT NULL DEFAULT '',
 state text NOT NULL CHECK(state IN ('new','ready','simulating','review','cancelled','frozen')),
 version integer NOT NULL DEFAULT 1, execution_id uuid, base_sha varchar(40),
 source text NOT NULL DEFAULT 'manual-preview', policy jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS tasks_project_created ON tasks(project_id,created_at DESC);
CREATE TABLE IF NOT EXISTS task_events(
 id bigserial PRIMARY KEY, task_id uuid NOT NULL REFERENCES tasks(id), event_key varchar(120) NOT NULL,
 payload_hash text NOT NULL, actor_id bigint NOT NULL, actor_name text NOT NULL, action text NOT NULL,
 old_state text, new_state text NOT NULL, version integer NOT NULL, execution_id uuid,
 data jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(task_id,event_key));
CREATE TABLE IF NOT EXISTS audit_logs(
 id bigserial PRIMARY KEY, actor_id bigint NOT NULL, actor_name text NOT NULL, project_id integer REFERENCES projects(id),
 task_id uuid REFERENCES tasks(id), action text NOT NULL, result text NOT NULL, data jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS idempotency_keys(
 user_id bigint NOT NULL, project_id integer NOT NULL REFERENCES projects(id), request_key varchar(120) NOT NULL,
 payload_hash text NOT NULL, task_id uuid NOT NULL REFERENCES tasks(id), PRIMARY KEY(user_id,project_id,request_key));
INSERT INTO schema_versions(version) VALUES(1) ON CONFLICT DO NOTHING;
