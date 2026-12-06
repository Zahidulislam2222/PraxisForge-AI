-- Phase 3: accountable batches, task dependencies, a failure taxonomy, retry backoff and a
-- dead-letter review queue. PostgreSQL stays the only owner of workflow state.

CREATE TABLE IF NOT EXISTS batches(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  owner_id uuid NOT NULL REFERENCES users(id),
  idempotency_key text NOT NULL,
  input_hash text NOT NULL,
  title text NOT NULL CHECK (length(title) BETWEEN 1 AND 160),
  item_count integer NOT NULL CHECK (item_count > 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, idempotency_key)
);

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS batch_id uuid REFERENCES batches(id);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS batch_position integer;
-- Why a task stopped, separate from its status: drives retry, dead-lettering and reporting.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS failure_class text CHECK (failure_class IN (
  'transient', 'invalid_output', 'no_evidence', 'budget', 'lease_exhausted', 'dependency', 'poison'
));
-- Earliest time a retried task may be claimed again (exponential backoff).
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz;
-- Set when a failed task needs a person to look at it; cleared by an explicit requeue.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS dead_lettered_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS tasks_batch_position ON tasks(batch_id, batch_position) WHERE batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS tasks_dead_letters ON tasks(workspace_id, dead_lettered_at) WHERE dead_lettered_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS tasks_claimable ON tasks(status, next_attempt_at, created_at) WHERE status = 'queued';

-- A task may start only after every task it depends on has completed (approved).
-- Dependencies stay inside one workspace; the API only links tasks of the same batch.
CREATE TABLE IF NOT EXISTS task_dependencies(
  task_id uuid NOT NULL REFERENCES tasks(id),
  depends_on uuid NOT NULL REFERENCES tasks(id),
  PRIMARY KEY (task_id, depends_on),
  CHECK (task_id <> depends_on)
);
CREATE INDEX IF NOT EXISTS task_dependencies_reverse ON task_dependencies(depends_on);

ALTER TABLE batches ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON batches;
CREATE POLICY workspace_rows ON batches
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());

ALTER TABLE task_dependencies ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS dependency_rows ON task_dependencies;
-- Visible exactly when both tasks are visible (each subquery is filtered by the tasks policy).
CREATE POLICY dependency_rows ON task_dependencies
  USING (app_scope_system() OR (EXISTS (SELECT 1 FROM tasks t WHERE t.id = task_dependencies.task_id)
                                AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = task_dependencies.depends_on)))
  WITH CHECK (app_scope_system() OR (EXISTS (SELECT 1 FROM tasks t WHERE t.id = task_dependencies.task_id)
                                     AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = task_dependencies.depends_on)));
