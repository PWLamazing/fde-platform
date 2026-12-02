CREATE TABLE IF NOT EXISTS project_config_revisions(
 project_id integer NOT NULL REFERENCES projects(id), version integer NOT NULL CHECK(version>0),
 config jsonb NOT NULL, actor_id bigint NOT NULL, actor_name text NOT NULL,
 reason varchar(240) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(project_id,version));
CREATE TABLE IF NOT EXISTS project_config_heads(
 project_id integer PRIMARY KEY REFERENCES projects(id), version integer NOT NULL,
 FOREIGN KEY(project_id,version) REFERENCES project_config_revisions(project_id,version));
INSERT INTO project_config_revisions(project_id,version,config,actor_id,actor_name,reason)
VALUES(1,1,'{"enabled":true,"gitlab_project_id":2,"repository":"fde-pilot/sample-api","model":"gpt-6.1-sol","model_reasoning_effort":"xhigh","mode":"manual-simulation-only","external_execution":false,"modules":[{"key":"default","name":"默认模块","path_prefix":".","owner":null,"reviewer":null}]}',0,'installation','初始隔离配置，角色待指派')
ON CONFLICT DO NOTHING;
INSERT INTO project_config_heads VALUES(1,1) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION fde_immutable_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.policy IS DISTINCT FROM OLD.policy THEN
  RAISE EXCEPTION 'Task configuration snapshot is immutable';
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS immutable_task_policy ON tasks;
CREATE TRIGGER immutable_task_policy BEFORE UPDATE ON tasks FOR EACH ROW EXECUTE FUNCTION fde_immutable_snapshot();
INSERT INTO schema_versions(version) VALUES(2) ON CONFLICT DO NOTHING;
