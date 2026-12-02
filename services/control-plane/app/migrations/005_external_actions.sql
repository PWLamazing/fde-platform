CREATE TABLE external_actions(
 id uuid PRIMARY KEY,
 kind text NOT NULL DEFAULT 'gitlab-mr' CHECK(kind='gitlab-mr'),
 task_id uuid NOT NULL REFERENCES tasks(id),
 project_id integer NOT NULL REFERENCES projects(id),
 gitlab_project_id bigint NOT NULL,
 execution_id uuid NOT NULL,
 lease_id uuid NOT NULL REFERENCES worker_leases(id),
 task_version integer NOT NULL CHECK(task_version>0),
 config_version integer NOT NULL CHECK(config_version>0),
 control_generation integer NOT NULL CHECK(control_generation>0),
 policy_digest text NOT NULL CHECK(policy_digest ~ '^[0-9a-f]{64}$'),
 base_sha text NOT NULL CHECK(base_sha ~ '^[0-9a-f]{40}$'),
 head_sha text NOT NULL CHECK(head_sha ~ '^[0-9a-f]{40}$' AND head_sha<>base_sha),
 patch_digest text NOT NULL CHECK(patch_digest ~ '^[0-9a-f]{64}$'),
 worker_result_digest text NOT NULL CHECK(worker_result_digest ~ '^[0-9a-f]{64}$'),
 request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
 phase text NOT NULL DEFAULT 'prepared' CHECK(phase IN
   ('prepared','branch_inflight','branch_ready','mr_inflight','completed')),
 result jsonb,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(task_id,execution_id) REFERENCES executions(task_id,id),
 FOREIGN KEY(task_id,lease_id) REFERENCES worker_leases(task_id,id),
 UNIQUE(task_id,execution_id,kind),
 CHECK((phase='completed' AND result IS NOT NULL AND jsonb_typeof(result)='object'
        AND octet_length(result::text)<=8192) OR (phase<>'completed' AND result IS NULL))
);
CREATE INDEX external_actions_pending ON external_actions(updated_at,id) WHERE phase<>'completed';
CREATE TABLE external_action_events(
 id bigserial PRIMARY KEY, action_id uuid NOT NULL REFERENCES external_actions(id),
 old_phase text, new_phase text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION protect_external_action_binding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (to_jsonb(NEW)-'phase'-'result'-'updated_at') IS DISTINCT FROM
    (to_jsonb(OLD)-'phase'-'result'-'updated_at') THEN
   RAISE EXCEPTION 'external action binding is immutable';
 END IF;
 IF NOT ((OLD.phase='prepared' AND NEW.phase IN ('branch_inflight','branch_ready')) OR
         (OLD.phase='branch_inflight' AND NEW.phase='branch_ready') OR
         (OLD.phase='branch_ready' AND NEW.phase IN ('mr_inflight','completed')) OR
         (OLD.phase='mr_inflight' AND NEW.phase='completed')) THEN
   RAISE EXCEPTION 'external action phase transition is invalid';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER external_action_binding_guard BEFORE UPDATE ON external_actions
 FOR EACH ROW EXECUTE FUNCTION protect_external_action_binding();
GRANT SELECT,INSERT ON external_actions,external_action_events TO fde_control;
GRANT UPDATE(phase,result,updated_at) ON external_actions TO fde_control;
GRANT USAGE,SELECT ON SEQUENCE external_action_events_id_seq TO fde_control;
-- Test fixtures reset only the independent database; never grant runtime TRUNCATE.
DO $$ BEGIN
 IF current_database()='fde_control_test' THEN
   GRANT SELECT,INSERT,TRUNCATE ON external_actions,external_action_events TO fde_control_test;
   GRANT UPDATE(phase,result,updated_at) ON external_actions TO fde_control_test;
   GRANT USAGE,SELECT ON SEQUENCE external_action_events_id_seq TO fde_control_test;
 END IF;
END $$;
INSERT INTO schema_versions(version) VALUES(5);
