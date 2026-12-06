-- Phase 5: exact approvals and safe external action execution (memory/phase5-acceptance.md).
--
-- An action is an immutable, canonical manifest with a server-computed SHA-256 digest. Its state
-- moves only along the transitions below, enforced here so no application path can skip a step.
-- The executor is told apart by capability, not by role name: only the executor role may write
-- action_executions (the runtime role has no privilege on it, see migrate.RESTRICTED_TABLES).
-- Events are written only by the guard trigger, which runs as the schema owner (migrate reassigns
-- it); neither login may insert, change or delete an event itself.

CREATE TABLE IF NOT EXISTS actions(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  task_id uuid REFERENCES tasks(id),
  proposed_by uuid NOT NULL REFERENCES users(id),
  -- A changed proposal is a new action that supersedes the old one; the old approval never carries over.
  supersedes uuid REFERENCES actions(id),
  operation text NOT NULL CHECK (operation ~ '^[a-z][a-z_]{2,63}$'),
  connection text NOT NULL CHECK (connection ~ '^[a-z][a-z0-9_-]{2,63}$'),
  manifest jsonb NOT NULL,
  manifest_digest text NOT NULL CHECK (manifest_digest ~ '^[a-f0-9]{64}$'),
  policy_id text NOT NULL,
  policy_version text NOT NULL,
  expires_at timestamptz NOT NULL,
  state text NOT NULL DEFAULT 'proposed' CHECK (state IN (
    'proposed', 'policy_validated', 'awaiting_approval', 'approved', 'executing', 'accepted', 'verified',
    'failed', 'outcome_unknown', 'referred', 'rejected', 'revoked', 'expired')),
  approved_by uuid REFERENCES users(id),
  approved_digest text CHECK (approved_digest ~ '^[a-f0-9]{64}$'),
  approved_at timestamptz,
  decided_by uuid REFERENCES users(id),
  reason text CHECK (length(reason) <= 500),
  created_at timestamptz NOT NULL DEFAULT now(),
  state_changed_at timestamptz NOT NULL DEFAULT now(),
  -- An approval is for this exact manifest: the digest it approved equals the manifest digest.
  CHECK (approved_digest IS NULL OR approved_digest = manifest_digest),
  CHECK ((state IN ('proposed', 'policy_validated', 'awaiting_approval', 'rejected')) OR state IN ('revoked', 'expired') OR approved_by IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS actions_one_successor ON actions(supersedes) WHERE supersedes IS NOT NULL;
-- One open action per task: a double click or a second tab cannot propose the same draft twice.
CREATE UNIQUE INDEX IF NOT EXISTS actions_one_open_per_task ON actions(task_id)
  WHERE task_id IS NOT NULL
    AND state IN ('proposed', 'policy_validated', 'awaiting_approval', 'approved', 'executing', 'accepted', 'outcome_unknown', 'referred');
CREATE INDEX IF NOT EXISTS actions_workspace_state ON actions(workspace_id, state, created_at DESC);
CREATE INDEX IF NOT EXISTS actions_ready ON actions(state_changed_at) WHERE state IN ('approved', 'outcome_unknown');

-- Executor-only: the claim, the idempotency reservation (one per action, made before any provider
-- call) and what the provider said. The runtime role holds no privilege here.
CREATE TABLE IF NOT EXISTS action_executions(
  action_id uuid PRIMARY KEY REFERENCES actions(id),
  idempotency_key text NOT NULL UNIQUE CHECK (idempotency_key ~ '^[A-Za-z0-9-]{16,80}$'),
  lease_owner text NOT NULL,
  lease_until timestamptz NOT NULL,
  reconcile_attempts integer NOT NULL DEFAULT 0 CHECK (reconcile_attempts >= 0),
  verify_attempts integer NOT NULL DEFAULT 0 CHECK (verify_attempts >= 0),
  -- NULL: no further automatic check (an accepted action the provider never confirmed).
  next_check_at timestamptz DEFAULT now(),
  provider_reference text CHECK (length(provider_reference) <= 200),
  provider_digest text CHECK (provider_digest ~ '^[a-f0-9]{64}$'),
  last_error text CHECK (length(last_error) <= 500),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Liveness of each executor (its health check); written by the executor login only.
CREATE TABLE IF NOT EXISTS executor_heartbeats(
  executor_id text PRIMARY KEY CHECK (executor_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  updated_at timestamptz NOT NULL
);

-- Every transition, written by the guard trigger only (see migrate.RESTRICTED_TABLES).
CREATE TABLE IF NOT EXISTS action_events(
  id bigserial PRIMARY KEY,
  action_id uuid NOT NULL REFERENCES actions(id),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  from_state text,
  to_state text NOT NULL,
  actor text NOT NULL CHECK (actor IN ('app', 'executor')),
  detail jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS action_events_action ON action_events(action_id, id);

-- Allowed moves and who may make them.
CREATE TABLE IF NOT EXISTS action_transitions(
  from_state text NOT NULL,
  to_state text NOT NULL,
  actor text NOT NULL CHECK (actor IN ('app', 'executor')),
  PRIMARY KEY (from_state, to_state, actor)
);
INSERT INTO action_transitions(from_state, to_state, actor) VALUES
  ('proposed', 'policy_validated', 'app'),
  ('proposed', 'rejected', 'app'),
  ('policy_validated', 'awaiting_approval', 'app'),
  ('awaiting_approval', 'approved', 'app'),
  ('awaiting_approval', 'rejected', 'app'),
  ('awaiting_approval', 'revoked', 'app'),
  ('awaiting_approval', 'expired', 'app'),
  ('approved', 'revoked', 'app'),
  ('approved', 'expired', 'app'),
  ('approved', 'expired', 'executor'),
  ('approved', 'failed', 'executor'),
  ('approved', 'executing', 'executor'),
  ('executing', 'accepted', 'executor'),
  ('executing', 'failed', 'executor'),
  ('executing', 'outcome_unknown', 'executor'),
  -- A sent action can be cancelled by nobody; an accepted one waits for the provider's confirmation.
  ('accepted', 'verified', 'executor'),
  -- The provider reports other content for the key: a person decides.
  ('accepted', 'referred', 'executor'),
  ('outcome_unknown', 'accepted', 'executor'),
  ('outcome_unknown', 'failed', 'executor'),
  ('outcome_unknown', 'referred', 'executor'),
  -- A person resolves what the provider could not answer.
  ('referred', 'accepted', 'app'),
  ('referred', 'failed', 'app')
ON CONFLICT DO NOTHING;

-- session_user: the login that opened the connection (the guard itself runs as the schema owner).
CREATE OR REPLACE FUNCTION action_actor() RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN has_table_privilege(session_user, 'public.action_executions', 'INSERT') THEN 'executor' ELSE 'app' END
$$;

CREATE OR REPLACE FUNCTION action_guard() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE who text := action_actor();
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'proposed' OR NEW.approved_by IS NOT NULL OR NEW.approved_digest IS NOT NULL THEN
      RAISE EXCEPTION 'An action starts as an unapproved proposal' USING ERRCODE = 'check_violation';
    END IF;
    -- The 'proposed' event is written by action_proposed once the row exists.
    RETURN NEW;
  END IF;
  IF (NEW.id, NEW.workspace_id, NEW.task_id, NEW.proposed_by, NEW.supersedes, NEW.operation, NEW.connection,
      NEW.manifest, NEW.manifest_digest, NEW.policy_id, NEW.policy_version, NEW.expires_at, NEW.created_at)
     IS DISTINCT FROM
     (OLD.id, OLD.workspace_id, OLD.task_id, OLD.proposed_by, OLD.supersedes, OLD.operation, OLD.connection,
      OLD.manifest, OLD.manifest_digest, OLD.policy_id, OLD.policy_version, OLD.expires_at, OLD.created_at) THEN
    RAISE EXCEPTION 'An action manifest is immutable; propose a new action' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.state = OLD.state THEN
    RAISE EXCEPTION 'An action changes only by moving to another state' USING ERRCODE = 'check_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM action_transitions t WHERE t.from_state = OLD.state AND t.to_state = NEW.state AND t.actor = who) THEN
    RAISE EXCEPTION 'Action transition % -> % is not allowed for %', OLD.state, NEW.state, who USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.approved_by, NEW.approved_digest, NEW.approved_at) IS DISTINCT FROM (OLD.approved_by, OLD.approved_digest, OLD.approved_at)
     AND NOT (OLD.state = 'awaiting_approval' AND NEW.state = 'approved') THEN
    RAISE EXCEPTION 'Approval is recorded only when approving' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.state = 'approved' AND (NEW.approved_by IS NULL OR NEW.approved_digest IS DISTINCT FROM NEW.manifest_digest OR NEW.approved_at IS NULL) THEN
    RAISE EXCEPTION 'Approval must name the approver and the exact manifest digest' USING ERRCODE = 'check_violation';
  END IF;
  NEW.state_changed_at := now();
  INSERT INTO action_events(action_id, workspace_id, from_state, to_state, actor, detail)
    VALUES (NEW.id, NEW.workspace_id, OLD.state, NEW.state, who, jsonb_strip_nulls(jsonb_build_object('reason', NEW.reason)));
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS action_guard ON actions;
CREATE TRIGGER action_guard BEFORE INSERT OR UPDATE ON actions FOR EACH ROW EXECUTE FUNCTION action_guard();

CREATE OR REPLACE FUNCTION action_proposed() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  INSERT INTO action_events(action_id, workspace_id, from_state, to_state, actor)
    VALUES (NEW.id, NEW.workspace_id, NULL, 'proposed', action_actor());
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS action_proposed ON actions;
CREATE TRIGGER action_proposed AFTER INSERT ON actions FOR EACH ROW EXECUTE FUNCTION action_proposed();

CREATE OR REPLACE FUNCTION action_no_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Actions are never deleted' USING ERRCODE = 'check_violation';
END $$;
DROP TRIGGER IF EXISTS action_no_delete ON actions;
CREATE TRIGGER action_no_delete BEFORE DELETE ON actions FOR EACH ROW EXECUTE FUNCTION action_no_delete();

ALTER TABLE actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE actions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON actions;
CREATE POLICY workspace_rows ON actions
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE action_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE action_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON action_events;
CREATE POLICY workspace_rows ON action_events
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
