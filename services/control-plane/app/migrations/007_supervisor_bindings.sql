CREATE TABLE supervisor_bindings(
 request_id uuid PRIMARY KEY,
 task_id uuid NOT NULL REFERENCES tasks(id),
 execution_id uuid NOT NULL UNIQUE REFERENCES executions(id),
 lease_id uuid NOT NULL UNIQUE REFERENCES worker_leases(id),
 request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
 policy_digest text NOT NULL CHECK(policy_digest ~ '^[0-9a-f]{64}$'),
 request jsonb NOT NULL CHECK(jsonb_typeof(request)='object' AND octet_length(request::text)<=4096),
 policy jsonb NOT NULL CHECK(jsonb_typeof(policy)='object' AND octet_length(policy::text)<=8192),
 claims jsonb NOT NULL CHECK(jsonb_typeof(claims)='object' AND octet_length(claims::text)<=4096),
 expires_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(task_id,execution_id) REFERENCES executions(task_id,id),
 FOREIGN KEY(task_id,lease_id) REFERENCES worker_leases(task_id,id)
);
CREATE FUNCTION protect_supervisor_binding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'supervisor binding is immutable'; END $$;
CREATE TRIGGER supervisor_binding_guard BEFORE UPDATE OR DELETE ON supervisor_bindings
 FOR EACH ROW EXECUTE FUNCTION protect_supervisor_binding();
GRANT SELECT,INSERT ON supervisor_bindings TO fde_control;
DO $$ BEGIN
 IF current_database()='fde_control_test' THEN
  GRANT SELECT,INSERT,TRUNCATE ON supervisor_bindings TO fde_control_test;
 END IF;
END $$;
INSERT INTO schema_versions(version) VALUES(7);
