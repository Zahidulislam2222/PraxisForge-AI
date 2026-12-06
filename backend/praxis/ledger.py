"""The deletion ledger (Phase 4, criterion A5): one definition shared by the application
(`praxis.tombstones apply`) and the private backup/restore helper, so a restored database forgets
exactly what the live one forgot.

A record holds ids, a content hash and times, never text. Applying a ledger, in one transaction:
chunks go, the document text and source are emptied (the title stays so version numbers are
never reused), episodes built from it expire and lose their summary,
its commitments go and its tombstone is recorded again. Applying twice changes nothing. Schemas
older than migration 0006 (no chunks, tombstones or episode expiry) get the parts they have.

This module has no dependencies beyond the standard library: the helper loads it by path.
"""

from __future__ import annotations

import re
from typing import Any

KEYS = ("content_hash", "deleted_at", "deleted_by", "document_id", "workspace_id")
FIELD = re.compile(r"[0-9a-fA-F:+.\-TZ ]{1,64}")

# Load the ledger into a temporary table: through a psql variable (helper) or a query parameter
# (application). Both are quoted by the client, never spliced into the statement.
PSQL_LOAD = """
DROP TABLE IF EXISTS praxis_ledger, praxis_ledger_result;
CREATE TEMP TABLE praxis_ledger AS
  SELECT * FROM json_to_recordset(convert_from(decode(:'ledger','base64'),'UTF8')::json)
  AS x(document_id uuid, workspace_id uuid, content_hash text, deleted_by uuid, deleted_at timestamptz);
"""
# psycopg binds parameters only in single statements: RESET runs first.
RESET = "DROP TABLE IF EXISTS praxis_ledger, praxis_ledger_result"
PARAMETER_LOAD = """
CREATE TEMP TABLE praxis_ledger AS
  SELECT * FROM json_to_recordset(%(ledger)s::json)
  AS x(document_id uuid, workspace_id uuid, content_hash text, deleted_by uuid, deleted_at timestamptz);
"""
# PL/pgSQL plans each statement when it first runs, so a branch for a missing table or column
# never runs on an older schema.
APPLY = """
CREATE TEMP TABLE praxis_ledger_result(name text PRIMARY KEY, n integer NOT NULL);
DO $$
DECLARE affected integer;
BEGIN
  IF to_regclass('public.document_chunks') IS NOT NULL THEN
    DELETE FROM document_chunks c USING praxis_ledger l WHERE c.document_id = l.document_id;
    GET DIAGNOSTICS affected = ROW_COUNT;
    INSERT INTO praxis_ledger_result VALUES ('chunksRemoved', affected);
  END IF;
  IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'documents' AND column_name = 'deleted_at') THEN
    UPDATE documents d SET active = false, content = '', source = '', deleted_at = COALESCE(d.deleted_at, l.deleted_at)
      FROM praxis_ledger l WHERE d.id = l.document_id AND d.workspace_id = l.workspace_id
        AND (d.active OR d.content <> '' OR d.source <> '');
  ELSE
    UPDATE documents d SET active = false, content = '', source = '' FROM praxis_ledger l
      WHERE d.id = l.document_id AND d.workspace_id = l.workspace_id AND (d.active OR d.content <> '' OR d.source <> '');
  END IF;
  GET DIAGNOSTICS affected = ROW_COUNT;
  INSERT INTO praxis_ledger_result VALUES ('documentsErased', affected);
  IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'episodes' AND column_name = 'expired_at') THEN
    UPDATE episodes e SET expired_at = COALESCE(e.expired_at, now()),
        expired_by = COALESCE(e.expired_by, (SELECT u.id FROM users u WHERE u.id = l.deleted_by)),
        summary = '', corrected_summary = NULL
      FROM praxis_ledger l WHERE e.workspace_id = l.workspace_id AND jsonb_typeof(e.source_ids) = 'array'
        AND e.source_ids ? l.document_id::text AND (e.expired_at IS NULL OR e.summary <> '' OR e.corrected_summary IS NOT NULL);
  ELSE
    UPDATE episodes e SET summary = '' FROM praxis_ledger l
      WHERE e.workspace_id = l.workspace_id AND jsonb_typeof(e.source_ids) = 'array'
        AND e.source_ids ? l.document_id::text AND e.summary <> '';
  END IF;
  GET DIAGNOSTICS affected = ROW_COUNT;
  INSERT INTO praxis_ledger_result VALUES ('episodesExpired', affected);
  DELETE FROM commitments c USING praxis_ledger l
    WHERE c.workspace_id = l.workspace_id AND jsonb_typeof(c.source_ids) = 'array' AND c.source_ids ? l.document_id::text;
  GET DIAGNOSTICS affected = ROW_COUNT;
  INSERT INTO praxis_ledger_result VALUES ('commitmentsRemoved', affected);
  IF to_regclass('public.deletion_tombstones') IS NOT NULL THEN
    -- The deleting user may be missing from an older database: the erasure above happens regardless.
    INSERT INTO deletion_tombstones(id, workspace_id, document_id, content_hash, deleted_by, deleted_at)
      SELECT gen_random_uuid(), l.workspace_id, l.document_id, l.content_hash, u.id, l.deleted_at
      FROM praxis_ledger l JOIN users u ON u.id = l.deleted_by JOIN documents d ON d.id = l.document_id
      ON CONFLICT (document_id) DO NOTHING;
    GET DIAGNOSTICS affected = ROW_COUNT;
    INSERT INTO praxis_ledger_result VALUES ('tombstonesRecorded', affected);
  END IF;
END $$;
"""
RESULT = "SELECT name, n FROM praxis_ledger_result ORDER BY name;"
HAS_TOMBSTONES = "SELECT (to_regclass('public.deletion_tombstones') IS NOT NULL)::text;"
EXPORT = """
SELECT coalesce(json_agg(json_build_object('document_id', document_id, 'workspace_id', workspace_id,
  'content_hash', content_hash, 'deleted_by', deleted_by, 'deleted_at', deleted_at) ORDER BY deleted_at, document_id), '[]')::text
FROM deletion_tombstones;
"""


def valid(records: Any) -> list[dict[str, str]]:
    """Refuse anything that is not a list of id/hash/time records."""
    if not isinstance(records, list):
        raise ValueError("A tombstone ledger is a list")
    for record in records:
        if not isinstance(record, dict) or tuple(sorted(record)) != KEYS:
            raise ValueError("Unexpected tombstone record shape")
        if not all(isinstance(record[key], str) and FIELD.fullmatch(record[key]) for key in KEYS):
            raise ValueError("Unexpected tombstone record value")
    return records


def merge(previous: list[dict[str, str]], current: list[dict[str, str]]) -> list[dict[str, str]]:
    """Cumulative: a record never leaves the ledger, even after a restore lost its tombstone row."""
    merged = {record["document_id"]: record for record in valid(previous)}
    merged.update({record["document_id"]: record for record in valid(current)})
    return sorted(merged.values(), key=lambda record: (record["deleted_at"], record["document_id"]))
