-- FDE v2 Multi-Repo Collaborative Lifecycle & Independent QA Accounts
-- Idempotent, additive-only migration (does not alter v1 schema_versions 1..8)

CREATE TABLE IF NOT EXISTS console_users (
    id              bigserial PRIMARY KEY,
    username        varchar(64) NOT NULL UNIQUE,
    display_name    varchar(120) NOT NULL,
    role            text NOT NULL DEFAULT 'qa' CHECK (role IN ('qa', 'pm', 'operator')),
    password_hash   text NOT NULL,
    feishu_open_id  varchar(128) NOT NULL DEFAULT '',
    enabled         boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS requirements (
    id                    uuid PRIMARY KEY,
    code                  varchar(32) NOT NULL UNIQUE,
    title                 varchar(200) NOT NULL,
    description           text NOT NULL DEFAULT '',
    status                text NOT NULL DEFAULT 'draft' CHECK (status IN (
                              'draft', 'planning', 'contract_review', 'in_dev',
                              'ready_for_test_deploy', 'testing', 'qa_passed',
                              'release_pending', 'released', 'cancelled'
                          )),
    api_contract          jsonb NOT NULL DEFAULT '{}'::jsonb,
    contract_approved_by  text NOT NULL DEFAULT '',
    contract_approved_at  timestamptz,
    source_chat_id        varchar(128) NOT NULL DEFAULT '',
    source_message_id     varchar(128) NOT NULL DEFAULT '',
    reporter_name         text NOT NULL DEFAULT '',
    reporter_open_id      varchar(128) NOT NULL DEFAULT '',
    test_deploy_info      jsonb NOT NULL DEFAULT '{}'::jsonb,
    qa_signoff            jsonb NOT NULL DEFAULT '{}'::jsonb,
    cross_repo_audit      jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_requirements_status_updated
    ON requirements (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS requirement_subtasks (
    id                  uuid PRIMARY KEY,
    requirement_id      uuid NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    project_id          integer NOT NULL REFERENCES projects(id),
    branch_name         varchar(120) NOT NULL,
    base_main_sha       varchar(40) NOT NULL DEFAULT '',
    current_head_sha    varchar(40) NOT NULL DEFAULT '',
    last_verified_sha   varchar(40) NOT NULL DEFAULT '',
    execution_owner     text NOT NULL DEFAULT 'ai' CHECK (execution_owner IN ('ai', 'human')),
    takeover_by         text NOT NULL DEFAULT '',
    iteration_count     integer NOT NULL DEFAULT 0,
    max_iterations      integer NOT NULL DEFAULT 5,
    subtask_spec        text NOT NULL DEFAULT '',
    status              text NOT NULL DEFAULT 'queued' CHECK (status IN (
                            'queued', 'ai_working', 'owner_review', 'manual_takeover',
                            'merged_to_dev', 'main_mr_open', 'merged_to_main',
                            'cancelled', 'failed'
                        )),
    dev_mr_iid          integer,
    dev_mr_url          text NOT NULL DEFAULT '',
    main_mr_iid         integer,
    main_mr_url         text NOT NULL DEFAULT '',
    latest_task_id      uuid REFERENCES tasks(id),
    deploy_order        integer NOT NULL DEFAULT 10,
    owner_approval      jsonb NOT NULL DEFAULT '{}'::jsonb,
    last_error          text NOT NULL DEFAULT '',
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (requirement_id, project_id)
);

CREATE INDEX IF NOT EXISTS idx_req_subtasks_req_order
    ON requirement_subtasks (requirement_id, deploy_order, project_id);

CREATE TABLE IF NOT EXISTS requirement_iterations (
    id              bigserial PRIMARY KEY,
    subtask_id      uuid NOT NULL REFERENCES requirement_subtasks(id) ON DELETE CASCADE,
    round_no        integer NOT NULL,
    trigger_type    text NOT NULL CHECK (trigger_type IN (
                        'initial', 'owner_reject', 'qa_bug', 'human_push', 'maintainer_reject'
                    )),
    actor_name      text NOT NULL,
    feedback_text   text NOT NULL DEFAULT '',
    base_sha        varchar(40) NOT NULL DEFAULT '',
    head_sha        varchar(40) NOT NULL DEFAULT '',
    changed_paths   jsonb NOT NULL DEFAULT '[]'::jsonb,
    sandbox_passed  boolean NOT NULL DEFAULT false,
    sandbox_summary text NOT NULL DEFAULT '',
    receipt_digest  varchar(64) NOT NULL DEFAULT '',
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_req_iterations_subtask_round
    ON requirement_iterations (subtask_id, round_no DESC, id DESC);

CREATE TABLE IF NOT EXISTS requirement_defects (
    id                  uuid PRIMARY KEY,
    requirement_id      uuid NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    target_subtask_ids  jsonb NOT NULL DEFAULT '[]'::jsonb,
    triage_reason       text NOT NULL DEFAULT '',
    title               varchar(200) NOT NULL,
    description         text NOT NULL,
    severity            varchar(20) NOT NULL DEFAULT 'normal',
    status              text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'fixing', 'resolved', 'closed')),
    reporter_name       text NOT NULL,
    external_system     varchar(32) NOT NULL DEFAULT '',
    external_id         varchar(64) NOT NULL DEFAULT '',
    external_url        text NOT NULL DEFAULT '',
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_req_defects_req_status
    ON requirement_defects (requirement_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS release_batches (
    id                uuid PRIMARY KEY,
    requirement_id    uuid NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    status            text NOT NULL DEFAULT 'pending_approvals' CHECK (status IN (
                          'pending_approvals', 'ready_to_release', 'releasing', 'released', 'failed'
                      )),
    ordered_subtasks  jsonb NOT NULL DEFAULT '[]'::jsonb,
    release_logs      jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE requirements ADD COLUMN IF NOT EXISTS source_message_id varchar(128) NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_requirements_source_message_id ON requirements (source_message_id) WHERE source_message_id <> '';

ALTER TABLE requirements ADD COLUMN IF NOT EXISTS cross_repo_audit jsonb NOT NULL DEFAULT '{}'::jsonb;
