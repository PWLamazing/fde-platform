CREATE TABLE IF NOT EXISTS feishu_bindings(
 binding_key char(64) PRIMARY KEY CHECK(binding_key ~ '^[0-9a-f]{64}$'),
 version integer NOT NULL CHECK(version>0), enabled boolean NOT NULL DEFAULT false,
 relay_id varchar(80) NOT NULL, expected_bot_open_id varchar(128) NOT NULL,
 project_id integer NOT NULL REFERENCES projects(id) CHECK(project_id=1),
 module_key varchar(40) NOT NULL, gitlab_user_id bigint NOT NULL CHECK(gitlab_user_id>0),
 gitlab_username varchar(120) NOT NULL, reason varchar(240) NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS feishu_receipts(
 message_key char(64) PRIMARY KEY CHECK(message_key ~ '^[0-9a-f]{64}$'),
 semantic_digest char(64) NOT NULL CHECK(semantic_digest ~ '^[0-9a-f]{64}$'),
 binding_key char(64) NOT NULL REFERENCES feishu_bindings(binding_key),
 binding_version integer NOT NULL, control_generation integer NOT NULL,
 task_id uuid NOT NULL UNIQUE REFERENCES tasks(id), source_created_at_ms bigint NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS feishu_event_ids(
 event_key char(64) PRIMARY KEY CHECK(event_key ~ '^[0-9a-f]{64}$'),
 message_key char(64) NOT NULL REFERENCES feishu_receipts(message_key),
 created_at timestamptz NOT NULL DEFAULT now());
GRANT SELECT ON feishu_bindings TO fde_control;
GRANT SELECT,INSERT ON feishu_receipts,feishu_event_ids TO fde_control;
REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON feishu_bindings FROM fde_control;
REVOKE UPDATE,DELETE,TRUNCATE ON feishu_receipts,feishu_event_ids FROM fde_control;
-- Separate additive component marker supports the deployed schema3 preview.
-- schema_versions8 is used only by the full development/test application.
CREATE TABLE IF NOT EXISTS feishu_schema_versions(version integer PRIMARY KEY,applied_at timestamptz NOT NULL DEFAULT now());
INSERT INTO feishu_schema_versions(version) VALUES(1) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION feishu_lock_control() RETURNS SETOF control_settings
 LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT * FROM public.control_settings WHERE id=1 FOR SHARE;
$$;
CREATE OR REPLACE FUNCTION feishu_lock_binding(k text) RETURNS SETOF feishu_bindings
 LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT * FROM public.feishu_bindings WHERE binding_key=k FOR SHARE;
$$;
CREATE OR REPLACE FUNCTION feishu_lock_config() RETURNS SETOF project_config_heads
 LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
 SELECT * FROM public.project_config_heads WHERE project_id=1 FOR SHARE;
$$;
REVOKE ALL ON FUNCTION feishu_lock_control(),feishu_lock_binding(text),feishu_lock_config() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION feishu_lock_control(),feishu_lock_binding(text),feishu_lock_config() TO fde_control;
CREATE OR REPLACE FUNCTION feishu_intake_only_guard() RETURNS trigger
 LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$
BEGIN
 IF TG_OP='INSERT' AND NEW.source='feishu-intake' AND
    (NEW.state<>'new' OR NEW.execution_id IS NOT NULL OR NEW.policy->>'external_execution' IS DISTINCT FROM 'false') THEN
  RAISE EXCEPTION 'Feishu task intake cannot start execution';
 END IF;
 IF TG_OP='UPDATE' AND OLD.source='feishu-intake' AND
    (NEW.source IS DISTINCT FROM OLD.source OR NEW.state NOT IN ('new','cancelled','frozen') OR NEW.execution_id IS NOT NULL) THEN
  RAISE EXCEPTION 'Feishu intake task execution remains disabled';
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS feishu_intake_only ON tasks;
CREATE TRIGGER feishu_intake_only BEFORE INSERT OR UPDATE ON tasks FOR EACH ROW EXECUTE FUNCTION feishu_intake_only_guard();
