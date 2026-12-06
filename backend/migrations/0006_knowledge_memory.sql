-- Phase 4: permission-aware knowledge and memory.
--
-- PostgreSQL stays the only store. pgvector holds chunk embeddings next to their text, ACL and
-- provenance, so the access filter, the lexical rank and the vector rank run in one query and an
-- inaccessible chunk is never ranked, cached or cited. CREATE EXTENSION needs the migration
-- identity (the bootstrap superuser); the runtime role never holds DDL.
CREATE EXTENSION IF NOT EXISTS vector;

-- The caller's role in the current workspace (NULL outside a workspace or without membership).
-- Reads members under its own policy (a user can read their own membership rows).
CREATE OR REPLACE FUNCTION app_role() RETURNS text LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT m.role FROM members m WHERE m.user_id = app_user() AND m.workspace_id = app_workspace()
$$;

-- Documents: which workspace roles may read them (default every role), the declared media type
-- and a soft-deletion time. Deletion empties the content; the tombstone below keeps the record.
ALTER TABLE documents ADD COLUMN IF NOT EXISTS allowed_roles text[] NOT NULL DEFAULT ARRAY['owner', 'operator', 'approver', 'auditor'];
ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_allowed_roles_check;
ALTER TABLE documents ADD CONSTRAINT documents_allowed_roles_check
  CHECK (cardinality(allowed_roles) > 0 AND allowed_roles <@ ARRAY['owner', 'operator', 'approver', 'auditor'] AND 'owner' = ANY(allowed_roles));
ALTER TABLE documents ADD COLUMN IF NOT EXISTS media_type text NOT NULL DEFAULT 'text/plain';
ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
-- Set by the backfill when a pre-0006 document's text yields no chunks: never selected again.
ALTER TABLE documents ADD COLUMN IF NOT EXISTS chunked_empty boolean NOT NULL DEFAULT false;
-- One active version per title, so a version a caller cannot see is never silently left active.
-- Data written before the per-title lock may hold two active versions: keep the newest active.
UPDATE documents d SET active = false
WHERE d.active AND EXISTS (
  SELECT 1 FROM documents n WHERE n.workspace_id = d.workspace_id AND n.title = d.title AND n.active
    AND (n.version, n.created_at, n.id) > (d.version, d.created_at, d.id));
CREATE UNIQUE INDEX IF NOT EXISTS documents_one_active_title ON documents(workspace_id, title) WHERE active;
-- Lets chunks reference (document, workspace) together, so a chunk can never cross workspaces.
CREATE UNIQUE INDEX IF NOT EXISTS documents_id_workspace ON documents(id, workspace_id);

-- Restrictive: combined with AND on top of the workspace policy. The worker (system scope) reads
-- every document of its task, which the requester could see when the task was created.
DROP POLICY IF EXISTS role_rows ON documents;
-- (SELECT app_role()) runs once per query as an init plan, not once per row.
CREATE POLICY role_rows ON documents AS RESTRICTIVE FOR SELECT
  USING (app_scope_system() OR (SELECT app_role()) = ANY(allowed_roles));

CREATE TABLE IF NOT EXISTS document_chunks(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  document_id uuid NOT NULL,
  version integer NOT NULL,
  ordinal integer NOT NULL CHECK (ordinal >= 0),
  start_char integer NOT NULL CHECK (start_char >= 0),
  end_char integer NOT NULL CHECK (end_char > start_char),
  content text NOT NULL CHECK (length(content) > 0),
  content_hash text NOT NULL CHECK (content_hash ~ '^[a-f0-9]{64}$'),
  -- A copy of the document's roles, so the restrictive policy needs no join per ranked row.
  allowed_roles text[] NOT NULL
    CHECK (cardinality(allowed_roles) > 0 AND allowed_roles <@ ARRAY['owner', 'operator', 'approver', 'auditor'] AND 'owner' = ANY(allowed_roles)),
  search tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
  -- Dimensions are part of the embedding model contract (settings.embedding_dimensions must match).
  embedding vector(768),
  embedding_model text,
  -- Failed embedding attempts: after settings.embedding_max_attempts the chunk stays lexical-only.
  embed_failures smallint NOT NULL DEFAULT 0 CHECK (embed_failures >= 0),
  embed_failed_model text,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_id, ordinal),
  FOREIGN KEY (document_id, workspace_id) REFERENCES documents(id, workspace_id),
  CHECK ((embedding IS NULL) = (embedding_model IS NULL))
);
CREATE INDEX IF NOT EXISTS document_chunks_search ON document_chunks USING gin(search);
CREATE INDEX IF NOT EXISTS document_chunks_workspace ON document_chunks(workspace_id);
CREATE INDEX IF NOT EXISTS document_chunks_pending ON document_chunks(created_at) WHERE embedding IS NULL;
CREATE INDEX IF NOT EXISTS document_chunks_embedding ON document_chunks USING hnsw (embedding vector_cosine_ops);

ALTER TABLE document_chunks ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON document_chunks;
CREATE POLICY workspace_rows ON document_chunks
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());
DROP POLICY IF EXISTS role_rows ON document_chunks;
CREATE POLICY role_rows ON document_chunks AS RESTRICTIVE FOR SELECT
  USING (app_scope_system() OR (SELECT app_role()) = ANY(allowed_roles));

-- A deleted document leaves a tombstone: re-chunking, re-embedding or a restore must never bring
-- its content back. Only the hash and ids are kept, never the text.
CREATE TABLE IF NOT EXISTS deletion_tombstones(
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id),
  document_id uuid NOT NULL UNIQUE REFERENCES documents(id),
  content_hash text NOT NULL CHECK (content_hash ~ '^[a-f0-9]{64}$'),
  deleted_by uuid NOT NULL REFERENCES users(id),
  deleted_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE deletion_tombstones ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_rows ON deletion_tombstones;
CREATE POLICY workspace_rows ON deletion_tombstones
  USING (app_scope_system() OR workspace_id = app_workspace())
  WITH CHECK (app_scope_system() OR workspace_id = app_workspace());

-- Episodic memory: an owner or operator may correct a summary or expire it. Tasks read only
-- unexpired episodes, preferring the correction, at their next start (the session boundary).
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS corrected_summary text CHECK (corrected_summary IS NULL OR length(corrected_summary) BETWEEN 10 AND 3000);
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS corrected_by uuid REFERENCES users(id);
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS corrected_at timestamptz;
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS expired_by uuid REFERENCES users(id);
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS expired_at timestamptz;
