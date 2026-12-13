REVOKE CONNECT, TEMPORARY ON DATABASE fde_control FROM PUBLIC;
GRANT CONNECT ON DATABASE fde_control TO fde_control, fde_product_console, fde_feishu_intake, fde_execution, fde_publication;

GRANT SELECT ON schema_versions, execution_component_versions, control_settings, projects,
    project_config_heads, project_config_revisions, tasks, task_events, executions, artifacts,
    approvals, audit_logs, idempotency_keys, sessions, oauth_states TO fde_control;
GRANT INSERT, UPDATE ON tasks, executions, projects, project_config_heads TO fde_control;
GRANT UPDATE (frozen, reason, generation) ON control_settings TO fde_control;
GRANT INSERT ON task_events, artifacts, approvals, audit_logs, idempotency_keys, project_config_revisions TO fde_control;
GRANT INSERT, DELETE ON sessions, oauth_states TO fde_control;

GRANT SELECT ON projects, project_config_heads, project_config_revisions, tasks, task_events,
    executions, external_actions, intake_execution_links, audit_logs TO fde_product_console;
GRANT SELECT, INSERT, UPDATE ON feishu_bindings TO fde_product_console;
ALTER TABLE feishu_bindings DROP CONSTRAINT IF EXISTS feishu_bindings_project_id_check;

GRANT SELECT ON feishu_schema_versions, feishu_bindings, projects, tasks, executions, worker_leases,
    intake_execution_links, project_config_heads, project_config_revisions, external_actions TO fde_feishu_intake;
GRANT SELECT, INSERT ON feishu_receipts, feishu_event_ids TO fde_feishu_intake;
GRANT INSERT ON tasks, task_events, audit_logs TO fde_feishu_intake;
GRANT USAGE ON SEQUENCE audit_logs_id_seq, task_events_id_seq TO fde_feishu_intake;
GRANT EXECUTE ON FUNCTION feishu_lock_control(), feishu_lock_binding(text), feishu_lock_config() TO fde_feishu_intake;

GRANT SELECT ON execution_component_versions, control_settings, projects, tasks, task_events,
    executions, worker_leases, intake_execution_links, feishu_bindings, feishu_receipts,
    project_config_heads, project_config_revisions, supervisor_bindings, external_actions TO fde_execution;
GRANT INSERT, UPDATE ON tasks, executions, worker_leases TO fde_execution;
GRANT UPDATE (generation) ON control_settings TO fde_execution;
GRANT INSERT ON intake_execution_links, supervisor_bindings, task_events, audit_logs TO fde_execution;
GRANT USAGE ON SEQUENCE audit_logs_id_seq, task_events_id_seq TO fde_execution;
GRANT EXECUTE ON FUNCTION feishu_lock_binding(text) TO fde_execution;

GRANT SELECT ON projects, control_settings, project_config_heads, project_config_revisions, tasks,
    executions, worker_leases, supervisor_bindings, intake_execution_links, feishu_bindings,
    external_actions, external_action_events TO fde_publication;
GRANT UPDATE (generation) ON control_settings TO fde_publication;
GRANT INSERT ON audit_logs, external_actions, external_action_events TO fde_publication;
GRANT UPDATE(phase, result, updated_at) ON external_actions TO fde_publication;
GRANT USAGE ON SEQUENCE audit_logs_id_seq, external_action_events_id_seq TO fde_publication;
GRANT EXECUTE ON FUNCTION feishu_lock_binding(text) TO fde_publication;

GRANT SELECT, INSERT, UPDATE, DELETE ON console_users, requirements, requirement_subtasks,
    requirement_iterations, requirement_defects, release_batches, requirement_candidates,
    app_groups, person_directory, v2_worker_jobs TO fde_control, fde_product_console;
GRANT USAGE ON SEQUENCE console_users_id_seq, requirement_iterations_id_seq, app_groups_id_seq TO fde_control, fde_product_console;
GRANT SELECT ON app_groups, person_directory TO fde_feishu_intake;
