-- Phase 9 (F1–F3): versioned workflow-role prompts ("skills") with a server-enforced promotion gate.
-- Platform-wide (not per workspace): only the platform administrator manages them. Versions are
-- immutable; their state moves candidate -> tested -> evaluated -> approved, or to rejected/retired.

CREATE TABLE IF NOT EXISTS skill_versions(
  id uuid PRIMARY KEY,
  role text NOT NULL CHECK (role IN ('coordinator', 'researcher', 'operator')),
  version integer NOT NULL CHECK (version >= 1),
  digest text NOT NULL CHECK (digest ~ '^[a-f0-9]{64}$'),
  body text NOT NULL CHECK (length(body) BETWEEN 20 AND 6000),
  parent_id uuid REFERENCES skill_versions(id),
  -- Fixed permission manifest: workflow roles never get tools; recorded so a change would be visible.
  permissions jsonb NOT NULL DEFAULT '{"tools": []}'::jsonb CHECK (permissions = '{"tools": []}'::jsonb),
  state text NOT NULL CHECK (state IN ('candidate', 'tested', 'evaluated', 'approved', 'rejected', 'retired')),
  created_by uuid REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  tested_at timestamptz,
  reviewed_by uuid REFERENCES users(id),
  approved_at timestamptz,
  retired_at timestamptz,
  UNIQUE (role, version),
  UNIQUE (role, digest)
);
CREATE UNIQUE INDEX IF NOT EXISTS skill_one_approved ON skill_versions(role) WHERE state = 'approved';

-- Evaluation results: append-only, one per version and development set (the runtime may not update
-- or delete them: migrate.py), so a recorded baseline can never be lowered, raised or cleared.
CREATE TABLE IF NOT EXISTS skill_evaluations(
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  skill_id uuid NOT NULL REFERENCES skill_versions(id),
  set_name text NOT NULL CHECK (length(set_name) BETWEEN 1 AND 80),
  set_sha256 text NOT NULL CHECK (set_sha256 ~ '^[a-f0-9]{64}$'),
  cases integer NOT NULL CHECK (cases BETWEEN 1 AND 1000),
  repeats integer NOT NULL CHECK (repeats BETWEEN 1 AND 10),
  score numeric(6,4) NOT NULL CHECK (score BETWEEN 0 AND 1),
  run_at timestamptz NOT NULL,
  recorded_by uuid REFERENCES users(id),
  recorded_at timestamptz NOT NULL DEFAULT now(),
  -- One result per version, set and case count: a partial run (fewer cases) never blocks the full
  -- run that the promotion gate requires; the same run can never be recorded twice.
  UNIQUE (skill_id, set_sha256, cases)
);

-- Immutability in the database, not only in code: the runtime may move a version's state, never
-- change what the version is. (The runtime role may not DELETE or TRUNCATE versions, nor change
-- skill_events or skill_evaluations: migrate.py.)
CREATE OR REPLACE FUNCTION skill_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id OR NEW.role IS DISTINCT FROM OLD.role OR NEW.version IS DISTINCT FROM OLD.version
     OR NEW.digest IS DISTINCT FROM OLD.digest OR NEW.body IS DISTINCT FROM OLD.body
     OR NEW.parent_id IS DISTINCT FROM OLD.parent_id OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'skill versions are immutable' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS skill_version_guard ON skill_versions;
CREATE TRIGGER skill_version_guard BEFORE UPDATE ON skill_versions FOR EACH ROW EXECUTE FUNCTION skill_version_guard();

-- Append-only history of every state change (who, when, from, to).
CREATE TABLE IF NOT EXISTS skill_events(
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  skill_id uuid NOT NULL REFERENCES skill_versions(id),
  actor_id uuid REFERENCES users(id),
  from_state text,
  to_state text NOT NULL,
  note text CHECK (length(note) <= 300),
  happened_at timestamptz NOT NULL DEFAULT now()
);

-- Provenance (F3): the approved version digests a task ran with, recorded when the worker claims it.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS skill_digests jsonb;

-- Evaluation runs only: a task may pin candidate versions ({"role": "<skill id>"}). The worker honours
-- it only where skill evaluation is enabled (the isolated eval stack), never in production.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS skill_override jsonb;
