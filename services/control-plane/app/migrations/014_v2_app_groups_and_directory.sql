-- FDE v2 FR-006: Multi-Project Business Workspaces (App Groups),
-- Feishu Chat Routing Isolation, QA Project Scoping & Global Person Directory
-- Idempotent, additive-only migration (safe to run repeatedly)

CREATE TABLE IF NOT EXISTS app_groups (
    id               serial PRIMARY KEY,
    code             varchar(24) NOT NULL UNIQUE,
    name             varchar(120) NOT NULL,
    description      text NOT NULL DEFAULT '',
    feishu_chat_ids  jsonb NOT NULL DEFAULT '[]'::jsonb,
    project_ids      jsonb NOT NULL DEFAULT '[]'::jsonb,
    enabled          boolean NOT NULL DEFAULT true,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS person_directory (
    gitlab_user_id   integer PRIMARY KEY,
    gitlab_username  varchar(120) NOT NULL DEFAULT '',
    display_name     varchar(120) NOT NULL DEFAULT '',
    feishu_open_id   varchar(128) NOT NULL DEFAULT '',
    email            varchar(160) NOT NULL DEFAULT '',
    notes            text NOT NULL DEFAULT '',
    updated_at       timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE requirements
    ADD COLUMN IF NOT EXISTS app_group_id integer REFERENCES app_groups(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_requirements_app_group_updated
    ON requirements (app_group_id, updated_at DESC);

ALTER TABLE console_users
    ADD COLUMN IF NOT EXISTS app_group_ids jsonb NOT NULL DEFAULT '[]'::jsonb;
