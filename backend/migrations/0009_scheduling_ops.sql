-- Phase 7: schedules with per-occurrence keys, open alerts, alert notifications and assistant feedback.
-- PostgreSQL stays the only owner of workflow state: the worker's scheduler claims due schedules with
-- row locks and creates tasks whose idempotency key is the occurrence key.

CREATE TABLE IF NOT EXISTS schedules(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  owner_id uuid NOT NULL REFERENCES users(id),
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
  -- The task to create: the same JSON the API validates for POST /tasks (TaskInput).
  template jsonb NOT NULL,
  cadence text NOT NULL CHECK (cadence IN ('interval', 'daily', 'weekly')),
  interval_minutes integer CHECK (interval_minutes IS NULL OR interval_minutes BETWEEN 1 AND 10080),
  at_time time,
  weekday smallint CHECK (weekday IS NULL OR weekday BETWEEN 0 AND 6),
  timezone text NOT NULL CHECK (length(timezone) BETWEEN 1 AND 64),
  anchor timestamptz NOT NULL DEFAULT now(),
  missed_policy text NOT NULL CHECK (missed_policy IN ('skip', 'run_once')),
  paused boolean NOT NULL DEFAULT false,
  next_run_at timestamptz,
  last_run_at timestamptz,
  deleted_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK ((cadence = 'interval' AND interval_minutes IS NOT NULL)
      OR (cadence = 'daily' AND at_time IS NOT NULL)
      OR (cadence = 'weekly' AND at_time IS NOT NULL AND weekday IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_run_at) WHERE NOT paused AND deleted_at IS NULL;

-- One row per occurrence the scheduler handled: the primary key is the occurrence key, so a second
-- scheduler, a retry or a restart can never create a second task for the same instant.
CREATE TABLE IF NOT EXISTS schedule_occurrences(
  schedule_id uuid NOT NULL REFERENCES schedules(id),
  scheduled_for timestamptz NOT NULL,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  status text NOT NULL CHECK (status IN ('created', 'skipped', 'quota_exceeded', 'queue_full', 'invalid')),
  task_id uuid REFERENCES tasks(id),
  lateness_seconds integer NOT NULL CHECK (lateness_seconds >= 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (schedule_id, scheduled_for),
  CHECK ((status = 'created') = (task_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS schedule_occurrences_recent ON schedule_occurrences(workspace_id, created_at DESC);

ALTER TABLE schedules ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON schedules;
CREATE POLICY workspace_rows ON schedules
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
ALTER TABLE schedule_occurrences ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON schedule_occurrences;
CREATE POLICY workspace_rows ON schedule_occurrences
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());

-- Open operational alerts (D7). workspace_id NULL = platform-wide (seen by owners of every workspace).
-- At most one open alert per (kind, subject): raising it again only refreshes last_seen_at.
CREATE TABLE IF NOT EXISTS alerts(
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid REFERENCES workspaces(id),
  kind text NOT NULL CHECK (kind ~ '^[a-z_]{3,40}$'),
  subject text NOT NULL CHECK (length(subject) BETWEEN 1 AND 120),
  -- false when another notification already covers it (alerts.json "notify").
  notify boolean NOT NULL DEFAULT true,
  opened_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS alerts_one_open ON alerts(kind, subject) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS alerts_open ON alerts(opened_at) WHERE resolved_at IS NULL;

ALTER TABLE alerts ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS alert_rows ON alerts;
CREATE POLICY alert_rows ON alerts
  USING (app_scope_system() OR workspace_id IS NULL OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system());

-- Notifications may now be about an alert instead of an action (exactly one of the two).
ALTER TABLE notifications ALTER COLUMN action_id DROP NOT NULL;
-- An alert's notifications go with it when the retention purge removes the resolved alert.
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS alert_id uuid REFERENCES alerts(id) ON DELETE CASCADE;
ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE notifications ADD CONSTRAINT notifications_kind_check CHECK (kind IN ('approval_waiting', 'needs_person', 'alert'));
ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_subject_check;
ALTER TABLE notifications ADD CONSTRAINT notifications_subject_check
  CHECK ((kind = 'alert') = (alert_id IS NOT NULL) AND (action_id IS NULL) = (alert_id IS NOT NULL));
CREATE UNIQUE INDEX IF NOT EXISTS notifications_one_per_alert ON notifications(telegram_chat, alert_id) WHERE alert_id IS NOT NULL;

-- Runs as the schema owner (migrate.DEFINER_FUNCTIONS): a new open alert notifies paired chats of
-- people who may act on it (owners for platform alerts; owners and approvers in its workspace).
CREATE OR REPLACE FUNCTION alert_notify() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF NOT NEW.notify THEN
    RETURN NEW;
  END IF;
  IF NEW.workspace_id IS NULL THEN
    -- Platform alerts: one copy per platform administrator, on their earliest live paired chat in a
    -- workspace where they may receive notifications (owners of other workspaces see platform
    -- alerts on the Health tab, not on their phones).
    INSERT INTO notifications(workspace_id, telegram_chat, alert_id, kind)
      SELECT DISTINCT ON (c.user_id) c.workspace_id, c.id, NEW.id, 'alert'
      FROM telegram_chats c
      JOIN members m ON m.workspace_id = c.workspace_id AND m.user_id = c.user_id AND m.role IN ('owner', 'approver')
      JOIN users u ON u.id = c.user_id AND u.is_admin
      WHERE c.removed_at IS NULL
      ORDER BY c.user_id, c.paired_at, c.id
    ON CONFLICT DO NOTHING;
  ELSE
    -- Workspace alerts: that workspace's owners and approvers.
    INSERT INTO notifications(workspace_id, telegram_chat, alert_id, kind)
      SELECT c.workspace_id, c.id, NEW.id, 'alert'
      FROM telegram_chats c JOIN members m ON m.workspace_id = c.workspace_id AND m.user_id = c.user_id
      WHERE c.removed_at IS NULL AND c.workspace_id = NEW.workspace_id AND m.role IN ('owner', 'approver')
    ON CONFLICT DO NOTHING;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS alert_notify ON alerts;
CREATE TRIGGER alert_notify AFTER INSERT ON alerts FOR EACH ROW EXECUTE FUNCTION alert_notify();

-- Fair claiming (D5): when each workspace last had a task claimed. The worker claims the ready task
-- of the workspace that has waited longest since its last claim, so one busy workspace cannot starve
-- the others.
CREATE TABLE IF NOT EXISTS workspace_turns(
  workspace_id uuid PRIMARY KEY REFERENCES workspaces(id),
  last_claimed_at timestamptz NOT NULL
);
ALTER TABLE workspace_turns ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS system_rows ON workspace_turns;
CREATE POLICY system_rows ON workspace_turns USING (app_scope_system()) WITH CHECK (app_scope_system());

-- Assistant answer feedback (D12): a verdict per answer, no free text, no question stored.
CREATE TABLE IF NOT EXISTS assistant_feedback(
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  audience text NOT NULL CHECK (audience IN ('public', 'signed_in', 'admin')),
  knowledge_version text NOT NULL CHECK (length(knowledge_version) BETWEEN 1 AND 80),
  helpful boolean NOT NULL,
  grounded boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
