-- Phase 6: real connectors (memory/phase6-acceptance.md, memory/phase6-design.md).
--
-- A connection belongs to one workspace and the person who connected it. Provider tokens are
-- encrypted by the executor (AES-256-GCM, key held only in executor configuration) and stored in
-- connector_tokens, which the runtime role cannot touch (migrate.RESTRICTED_TABLES). The executor
-- never reads documents: Gmail messages it fetches are staged in inbound_messages and ingested by
-- the worker. Telegram never approves anything: it pairs chats and receives fixed notifications.

CREATE TABLE IF NOT EXISTS connections(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  kind text NOT NULL CHECK (kind IN ('gmail', 'drive')),
  owner_user_id uuid NOT NULL REFERENCES users(id),
  -- The account the provider confirmed after consent (set by the executor), never typed by a person.
  account text CHECK (length(account) <= 320),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN (
    'pending', 'active', 'needs_reconnect', 'disconnect_requested', 'disconnected', 'failed')),
  scopes text[] NOT NULL,
  last_error text CHECK (length(last_error) <= 500),
  health_checked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- One live connection of a kind per person and workspace: reconnecting replaces, never duplicates.
-- A connection being disconnected (its token still being revoked) does not block a new consent.
CREATE UNIQUE INDEX IF NOT EXISTS connections_one_live ON connections(workspace_id, owner_user_id, kind)
  WHERE status IN ('pending', 'active', 'needs_reconnect');

-- The API and worker (logins without the executor's privileges) may only start a connection
-- (pending, no account) and end one (pending -> failed; active or needs_reconnect ->
-- disconnect_requested). Activation, the confirmed account and disconnected are the executor's.
CREATE OR REPLACE FUNCTION connections_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  IF action_actor() = 'executor' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' OR NEW.account IS NOT NULL THEN
      RAISE EXCEPTION 'A new connection starts pending, without an account' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.id, NEW.workspace_id, NEW.kind, NEW.owner_user_id, NEW.scopes, NEW.created_at, NEW.account, NEW.health_checked_at)
     IS DISTINCT FROM
     (OLD.id, OLD.workspace_id, OLD.kind, OLD.owner_user_id, OLD.scopes, OLD.created_at, OLD.account, OLD.health_checked_at) THEN
    RAISE EXCEPTION 'Only the executor changes a connection''s identity, account or health' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
       (OLD.status = 'pending' AND NEW.status = 'failed')
    OR (OLD.status IN ('active', 'needs_reconnect') AND NEW.status = 'disconnect_requested')) THEN
    RAISE EXCEPTION 'This connection change belongs to the executor' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS connections_guard ON connections;
CREATE TRIGGER connections_guard BEFORE INSERT OR UPDATE ON connections FOR EACH ROW EXECUTE FUNCTION connections_guard();

-- OAuth authorization requests: single use, ten minutes, bound to the person and workspace.
-- Only the SHA-256 of the state is stored; the code is redeemed by the executor, which alone holds
-- the client secret, and both the verifier and the code are blanked once redeemed.
CREATE TABLE IF NOT EXISTS oauth_states(
  state_hash text PRIMARY KEY CHECK (state_hash ~ '^[a-f0-9]{64}$'),
  connection_id uuid NOT NULL REFERENCES connections(id),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  user_id uuid NOT NULL REFERENCES users(id),
  code_verifier text CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{43,128}$'),
  -- SHA-256 of a one-time cookie set in the browser that started consent: the callback accepts the
  -- code only from that browser, so a consent link handed to someone else connects nothing.
  browser_hash text NOT NULL CHECK (browser_hash ~ '^[a-f0-9]{64}$'),
  code text CHECK (length(code) <= 2048),
  expires_at timestamptz NOT NULL,
  used_at timestamptz,
  redeemed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Executor only (the runtime role holds no privilege here).
CREATE TABLE IF NOT EXISTS connector_tokens(
  connection_id uuid PRIMARY KEY REFERENCES connections(id),
  key_id text NOT NULL CHECK (key_id ~ '^[A-Za-z0-9_-]{1,40}$'),
  nonce bytea NOT NULL CHECK (length(nonce) = 12),
  ciphertext bytea NOT NULL CHECK (length(ciphertext) BETWEEN 17 AND 8192),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Executor only: where incremental reading resumes (the newest Gmail message time read, in
-- epoch seconds; reading asks for messages after it, with an overlap, and skips ones seen before).
CREATE TABLE IF NOT EXISTS sync_cursors(
  connection_id uuid PRIMARY KEY REFERENCES connections(id),
  cursor text NOT NULL CHECK (length(cursor) <= 200),
  synced_at timestamptz NOT NULL DEFAULT now()
);

-- Synthetic test messages fetched by the executor; the worker turns each into a document once.
CREATE TABLE IF NOT EXISTS inbound_messages(
  id uuid PRIMARY KEY,
  connection_id uuid NOT NULL REFERENCES connections(id),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  provider_message_id text NOT NULL CHECK (provider_message_id ~ '^[A-Za-z0-9_-]{1,100}$'),
  -- A listed message that failed the marker, sender or authentication check is remembered by id
  -- only (no subject, sender or text), so it is never fetched again.
  skipped boolean NOT NULL DEFAULT false,
  -- Gmail's receive time (epoch seconds): the cursor is the newest of these once all were looked at.
  provider_time bigint NOT NULL DEFAULT 0 CHECK (provider_time >= 0),
  sender text NOT NULL DEFAULT '' CHECK (length(sender) <= 320),
  subject text NOT NULL CHECK (length(subject) <= 500),
  body text NOT NULL CHECK (length(body) <= 100000),
  received_at timestamptz NOT NULL DEFAULT now(),
  ingested_at timestamptz,
  document_id uuid REFERENCES documents(id),
  UNIQUE (connection_id, provider_message_id)
);
CREATE INDEX IF NOT EXISTS inbound_messages_pending ON inbound_messages(received_at) WHERE ingested_at IS NULL AND NOT skipped;

CREATE TABLE IF NOT EXISTS telegram_pairings(
  code_hash text PRIMARY KEY CHECK (code_hash ~ '^[a-f0-9]{64}$'),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  user_id uuid NOT NULL REFERENCES users(id),
  expires_at timestamptz NOT NULL,
  used_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS telegram_chats(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  user_id uuid NOT NULL REFERENCES users(id),
  chat_id bigint NOT NULL,
  paired_at timestamptz NOT NULL DEFAULT now(),
  removed_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS telegram_chats_live ON telegram_chats(workspace_id, chat_id) WHERE removed_at IS NULL;

-- Executor only: each Telegram update is handled once (duplicate deliveries are dropped).
CREATE TABLE IF NOT EXISTS telegram_updates(
  update_id bigint PRIMARY KEY,
  received_at timestamptz NOT NULL DEFAULT now()
);

-- Outbox of fixed-text notifications, filled only by the trigger below and sent by the executor.
CREATE TABLE IF NOT EXISTS notifications(
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  telegram_chat uuid NOT NULL REFERENCES telegram_chats(id),
  action_id uuid NOT NULL REFERENCES actions(id),
  kind text NOT NULL CHECK (kind IN ('approval_waiting', 'needs_person')),
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  sent_at timestamptz,
  given_up_at timestamptz,
  -- After a failed send: not before this time (exponential backoff, or Telegram's retry_after).
  next_attempt_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (telegram_chat, action_id, kind)
);
CREATE INDEX IF NOT EXISTS notifications_pending ON notifications(created_at) WHERE sent_at IS NULL AND given_up_at IS NULL;

-- Runs as the schema owner (migrate.DEFINER_FUNCTIONS): neither login can write notifications itself.
CREATE OR REPLACE FUNCTION action_notify() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  wanted text;
BEGIN
  IF NEW.state = OLD.state THEN
    RETURN NEW;
  END IF;
  wanted := CASE NEW.state WHEN 'awaiting_approval' THEN 'approval_waiting' WHEN 'referred' THEN 'needs_person' END;
  IF wanted IS NULL THEN
    RETURN NEW;
  END IF;
  -- Only people who may decide: pairing a chat never grants a role.
  INSERT INTO notifications(workspace_id, telegram_chat, action_id, kind)
    SELECT NEW.workspace_id, c.id, NEW.id, wanted
    FROM telegram_chats c JOIN members m ON m.workspace_id = c.workspace_id AND m.user_id = c.user_id
    WHERE c.workspace_id = NEW.workspace_id AND c.removed_at IS NULL AND m.role IN ('owner', 'approver')
  ON CONFLICT DO NOTHING;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS action_notify ON actions;
CREATE TRIGGER action_notify AFTER UPDATE OF state ON actions FOR EACH ROW EXECUTE FUNCTION action_notify();

ALTER TABLE connections ENABLE ROW LEVEL SECURITY;
ALTER TABLE connections FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON connections;
CREATE POLICY workspace_rows ON connections
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE oauth_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE oauth_states FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON oauth_states;
CREATE POLICY workspace_rows ON oauth_states
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE inbound_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE inbound_messages FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON inbound_messages;
CREATE POLICY workspace_rows ON inbound_messages
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE telegram_pairings ENABLE ROW LEVEL SECURITY;
ALTER TABLE telegram_pairings FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON telegram_pairings;
CREATE POLICY workspace_rows ON telegram_pairings
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE telegram_chats ENABLE ROW LEVEL SECURITY;
ALTER TABLE telegram_chats FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON telegram_chats;
CREATE POLICY workspace_rows ON telegram_chats
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE notifications FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON notifications;
CREATE POLICY workspace_rows ON notifications
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
