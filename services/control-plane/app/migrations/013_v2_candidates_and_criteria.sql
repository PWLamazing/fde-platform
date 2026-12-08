-- FDE v2 Phase A: Acceptance Criteria, Assumptions, Upstream-First Dependency,
-- Immutable Multi-Repo Integration Candidates (C1/C2...) & Failure Classification
-- Idempotent, additive-only migration (safe to run repeatedly)

ALTER TABLE requirements
    ADD COLUMN IF NOT EXISTS acceptance_criteria jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS assumptions jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS contract_version integer NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS active_candidate_id uuid,
    ADD COLUMN IF NOT EXISTS qa_signed_candidate_id uuid;

ALTER TABLE requirement_subtasks
    ADD COLUMN IF NOT EXISTS last_failure_kind varchar(32) NOT NULL DEFAULT '';

ALTER TABLE requirement_subtasks
    DROP CONSTRAINT IF EXISTS requirement_subtasks_status_check;
ALTER TABLE requirement_subtasks
    ADD CONSTRAINT requirement_subtasks_status_check CHECK (status IN (
        'queued', 'waiting_upstream', 'ai_working', 'owner_review', 'manual_takeover',
        'merged_to_dev', 'main_mr_open', 'merged_to_main',
        'cancelled', 'failed'
    ));

CREATE TABLE IF NOT EXISTS requirement_candidates (
    id                uuid PRIMARY KEY,
    requirement_id    uuid NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    candidate_no      integer NOT NULL,
    repo_shas         jsonb NOT NULL DEFAULT '{}'::jsonb,
    contract_version  integer NOT NULL DEFAULT 1,
    audit_status      varchar(32) NOT NULL DEFAULT 'pending',
    qa_status         varchar(32) NOT NULL DEFAULT 'pending',
    qa_signoff        jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (requirement_id, candidate_no)
);

CREATE INDEX IF NOT EXISTS idx_req_candidates_req_no
    ON requirement_candidates (requirement_id, candidate_no DESC);
