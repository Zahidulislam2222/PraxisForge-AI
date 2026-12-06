-- Phase 2: four workspace roles, invitations, administrator MFA and row-level workspace isolation.
--
-- Isolation model: every API transaction sets app.user_id and, after the membership check,
-- app.workspace_id (transaction-local). The worker and bootstrap set app.scope=system.
-- Row policies then hide every row outside that scope, so a query that forgets its workspace
-- filter returns nothing instead of another client's data. Policies are defence in depth for
-- application bugs; they do not protect against a compromised runtime credential, which could
-- set the same settings.

-- The version-1 rule only allows owner/member, so it must go before 'member' rows are renamed.
ALTER TABLE members DROP CONSTRAINT IF EXISTS members_role_check;
UPDATE members SET role = 'operator' WHERE role = 'member';
ALTER TABLE members ADD CONSTRAINT members_role_check CHECK (role IN ('owner', 'operator', 'approver', 'auditor'));
ALTER TABLE members ADD COLUMN IF NOT EXISTS added_at timestamptz NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS invitations(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  email text NOT NULL CHECK (email = lower(email) AND length(email) BETWEEN 3 AND 254),
  role text NOT NULL CHECK (role IN ('operator', 'approver', 'auditor')),
  token_hash text NOT NULL UNIQUE,
  invited_by uuid NOT NULL REFERENCES users(id),
  expires_at timestamptz NOT NULL,
  accepted_at timestamptz,
  accepted_by uuid REFERENCES users(id),
  revoked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (accepted_at IS NULL OR revoked_at IS NULL)
);
-- At most one open invitation per address and workspace.
CREATE UNIQUE INDEX IF NOT EXISTS invitations_open ON invitations(workspace_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL;

-- TOTP secret is stored encrypted by the application; recovery codes are stored as hashes.
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_secret text;
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enabled_at timestamptz;
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_last_step bigint;
CREATE TABLE IF NOT EXISTS recovery_codes(
  user_id uuid NOT NULL REFERENCES users(id),
  code_hash text NOT NULL,
  used_at timestamptz,
  PRIMARY KEY (user_id, code_hash)
);
-- A password-verified login waiting for its second factor.
CREATE TABLE IF NOT EXISTS pending_logins(
  token_hash text PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES users(id),
  expires_at timestamptz NOT NULL,
  attempts integer NOT NULL DEFAULT 0
);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
-- Platform administrator (the bootstrap account): may create workspaces and read the operator runbook.
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin boolean NOT NULL DEFAULT false;

-- Workspace access changes, readable by every member including auditors.
CREATE TABLE IF NOT EXISTS audit_log(
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  actor_id uuid REFERENCES users(id),
  action text NOT NULL,
  detail jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_log_workspace ON audit_log(workspace_id, id);

CREATE OR REPLACE FUNCTION app_scope_system() RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT coalesce(current_setting('app.scope', true), '') = 'system'
$$;
CREATE OR REPLACE FUNCTION app_user() RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT NULLIF(current_setting('app.user_id', true), '')::uuid
$$;
CREATE OR REPLACE FUNCTION app_workspace() RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT NULLIF(current_setting('app.workspace_id', true), '')::uuid
$$;

-- Workspaces and memberships: a signed-in user may READ their own rows in every workspace
-- (to list workspaces), but may only WRITE inside the workspace the request is scoped to.
-- Permissive policies combine per command, so write commands get the narrow rule only.
ALTER TABLE workspaces ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_read ON workspaces;
DROP POLICY IF EXISTS workspace_write ON workspaces;
CREATE POLICY workspace_read ON workspaces FOR SELECT
  USING (app_scope_system() OR id = app_workspace() OR id IN (SELECT m.workspace_id FROM members m WHERE m.user_id = app_user()));
CREATE POLICY workspace_write ON workspaces FOR ALL
  USING (app_scope_system() OR id = app_workspace())
  WITH CHECK (app_scope_system() OR id = app_workspace());

ALTER TABLE members ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS member_read ON members;
DROP POLICY IF EXISTS member_write ON members;
CREATE POLICY member_read ON members FOR SELECT
  USING (app_scope_system() OR workspace_id = app_workspace() OR user_id = app_user());
CREATE POLICY member_write ON members FOR ALL
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());

DO $$
DECLARE scoped text;
BEGIN
  FOREACH scoped IN ARRAY ARRAY['documents', 'tasks', 'approvals', 'receipts', 'commitments', 'episodes', 'invitations', 'audit_log'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', scoped);
    EXECUTE format('DROP POLICY IF EXISTS workspace_rows ON %I', scoped);
    EXECUTE format(
      'CREATE POLICY workspace_rows ON %I USING (app_scope_system() OR workspace_id = app_workspace()) WITH CHECK (app_scope_system() OR workspace_id = app_workspace())',
      scoped
    );
  END LOOP;
END $$;

ALTER TABLE events ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS event_rows ON events;
-- The subquery is itself filtered by the tasks policy.
CREATE POLICY event_rows ON events
  USING (app_scope_system() OR EXISTS (SELECT 1 FROM tasks t WHERE t.id = events.task_id))
  WITH CHECK (app_scope_system() OR EXISTS (SELECT 1 FROM tasks t WHERE t.id = events.task_id));
