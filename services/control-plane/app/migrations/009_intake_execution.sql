-- Additive execution component; core preview schema marker remains unchanged.
CREATE TABLE intake_execution_links(
 parent_id uuid PRIMARY KEY REFERENCES tasks(id),
 task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
 parent_version integer NOT NULL CHECK(parent_version>0),
 binding_key char(64) NOT NULL REFERENCES feishu_bindings(binding_key),
 binding_version integer NOT NULL,
 control_generation integer NOT NULL,
 config_version integer NOT NULL,
 grant_data jsonb NOT NULL CHECK(jsonb_typeof(grant_data)='object'),
 created_at timestamptz NOT NULL DEFAULT now(),
 CHECK(parent_id<>task_id)
);
CREATE FUNCTION protect_intake_execution_link() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Intake execution link is immutable'; END $$;
CREATE TRIGGER intake_execution_link_guard BEFORE UPDATE OR DELETE ON intake_execution_links
 FOR EACH ROW EXECUTE FUNCTION protect_intake_execution_link();
CREATE TABLE execution_component_versions(version integer PRIMARY KEY,applied_at timestamptz NOT NULL DEFAULT now());
INSERT INTO execution_component_versions(version) VALUES(1);
GRANT SELECT,INSERT ON intake_execution_links TO fde_control;
GRANT SELECT ON execution_component_versions TO fde_control;
DO $$ BEGIN
 IF current_database()='fde_control_test' THEN
  GRANT SELECT,INSERT,TRUNCATE ON intake_execution_links TO fde_control_test;
  GRANT SELECT ON execution_component_versions TO fde_control_test;
 END IF;
END $$;
