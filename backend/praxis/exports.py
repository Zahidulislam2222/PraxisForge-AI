"""Phase 8 (E8): the workspace owner's export of business records, and the retention purge.

The export lists fixed columns of each business table (an allowlist, never `SELECT *`), so no password
hash, MFA secret, recovery code, session, connector token, sync cursor or provider reply can leave in it.
Deleted documents appear only as their tombstones (no text). The size is bounded: past the configured
limit the export is refused with a clear reason rather than truncated silently.

The purge removes operational records whose purpose has passed (resolved alerts, assistant feedback,
schedule occurrence history) after the configured number of days. Business records (documents, tasks,
approvals, actions, audit) are kept for the life of the workspace and are not purged here.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from typing import Any

FORMAT_VERSION = 1

# Fixed literals, never user input. Each takes the workspace id as its only parameter.
SECTIONS: dict[str, str] = {
    "workspace": "SELECT id,name,created_at FROM workspaces WHERE id=%s",
    "members": "SELECT u.email,m.role,m.added_at FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=%s ORDER BY u.email",
    "documents": "SELECT id,title,source,version,active,media_type,allowed_roles,content_hash,content,created_at FROM documents "
    "WHERE workspace_id=%s AND deleted_at IS NULL ORDER BY created_at,id",
    "deletedDocuments": "SELECT document_id,content_hash,deleted_at FROM deletion_tombstones WHERE workspace_id=%s ORDER BY deleted_at,id",
    "tasks": "SELECT id,status,stage,request,result,error,failure_class,attempt,batch_id,skill_digests,created_at,updated_at FROM tasks "
    "WHERE workspace_id=%s ORDER BY created_at,id",
    "taskEvents": "SELECT e.task_id,e.kind,e.detail,e.created_at FROM events e JOIN tasks t ON t.id=e.task_id WHERE t.workspace_id=%s ORDER BY e.id",
    "approvals": "SELECT task_id,payload,payload_hash,expires_at,decision,decided_at FROM approvals WHERE workspace_id=%s ORDER BY task_id",
    "receipts": "SELECT task_id,operation,payload_hash,verification,artifact,created_at FROM receipts WHERE workspace_id=%s ORDER BY created_at,id",
    "commitments": "SELECT id,task_id,description,source_ids,created_at FROM commitments WHERE workspace_id=%s ORDER BY created_at,id",
    "memory": "SELECT id,task_id,summary,corrected_summary,source_ids,corrected_at,expired_at,created_at FROM episodes "
    "WHERE workspace_id=%s ORDER BY created_at,id",
    "batches": "SELECT id,title,item_count,created_at FROM batches WHERE workspace_id=%s ORDER BY created_at,id",
    "actions": "SELECT id,task_id,operation,connection,manifest,manifest_digest,policy_id,policy_version,state,reason,expires_at,approved_at,"
    "created_at,state_changed_at FROM actions WHERE workspace_id=%s ORDER BY created_at,id",
    "actionEvents": "SELECT action_id,from_state,to_state,actor,created_at FROM action_events WHERE workspace_id=%s ORDER BY created_at",
    "connections": "SELECT id,kind,account,status,scopes,created_at,updated_at FROM connections WHERE workspace_id=%s ORDER BY created_at,id",
    "schedules": "SELECT id,name,template,cadence,interval_minutes,at_time,weekday,timezone,missed_policy,paused,next_run_at,last_run_at,"
    "deleted_at,created_at FROM schedules WHERE workspace_id=%s ORDER BY created_at,id",
    "auditLog": "SELECT actor_id,action,detail,created_at FROM audit_log WHERE workspace_id=%s ORDER BY id",
}

# Each deletes at most %(batch)s rows; purge() repeats it (bounded) so a large first purge never runs
# into the statement timeout. Fixed literals, never user input.
PURGES: dict[str, str] = {
    # A resolved alert goes with its delivered or abandoned notifications (ON DELETE CASCADE); one
    # whose notification can still be sent (live chat of an owner or approver, as notify_one picks
    # them) stays until that is settled. An unsent notification nobody can receive any more (chat
    # removed, member demoted) does not hold its alert forever.
    "alerts": "DELETE FROM alerts WHERE id IN (SELECT a.id FROM alerts a WHERE a.resolved_at < now() - make_interval(days => %(alert_days)s) "
    "AND NOT EXISTS (SELECT 1 FROM notifications n JOIN telegram_chats c ON c.id = n.telegram_chat "
    "JOIN members m ON m.workspace_id = c.workspace_id AND m.user_id = c.user_id AND m.role IN ('owner', 'approver') "
    "WHERE n.alert_id = a.id AND n.sent_at IS NULL AND n.given_up_at IS NULL AND c.removed_at IS NULL) LIMIT %(batch)s)",
    "assistant_feedback": "DELETE FROM assistant_feedback WHERE id IN (SELECT id FROM assistant_feedback "
    "WHERE created_at < now() - make_interval(days => %(feedback_days)s) LIMIT %(batch)s)",
    "schedule_occurrences": "DELETE FROM schedule_occurrences WHERE ctid IN (SELECT ctid FROM schedule_occurrences "
    "WHERE created_at < now() - make_interval(days => %(occurrence_days)s) LIMIT %(batch)s)",
}


# One export at a time per API process. Peak memory per export is about two to three times the
# configured limit (rows, the joined section and the final body), plus a body still being sent while
# the next export runs: size PRAXIS_EXPORT_MAX_BYTES with that in mind.
EXPORT_SLOT = threading.BoundedSemaphore(1)


class ExportTooLarge(Exception):
    """The workspace's records exceed the configured export size."""


def encoded(value: Any) -> bytes:
    return json.dumps(value, default=str, ensure_ascii=False).encode("utf-8")


def workspace_export(connection, workspace_id, max_bytes: int, batch_rows: int = 200) -> bytes:
    """The owner's export as UTF-8 JSON bytes, refused (not truncated) when larger than `max_bytes`.

    Each section is read through a server-side cursor in batches and every byte is counted as it is
    encoded, so a workspace past the limit is refused after holding about `max_bytes` of it, never
    after loading all of it. The caller runs this in one read-only REPEATABLE READ transaction, so
    every section shows the same moment, and allows one export at a time (EXPORT_SLOT)."""
    head = encoded({"format": FORMAT_VERSION, "exportedAt": datetime.now(UTC).isoformat()})
    parts: list[bytes] = [head[:-1]]
    size = len(head)  # the closing brace is counted here and appended last
    for name, query in SECTIONS.items():
        prefix = b"," + encoded(name) + b":"
        size += len(prefix) + (0 if name == "workspace" else 2)  # the section's brackets
        rows: list[bytes] = []
        with connection.cursor(name="praxis_export_" + name) as cursor:
            cursor.execute(query, (workspace_id,))
            while batch := cursor.fetchmany(batch_rows):
                for row in batch:
                    rows.append(encoded(row))
                    size += len(rows[-1]) + (1 if len(rows) > 1 else 0)  # the separating comma
                    if size > max_bytes:
                        raise ExportTooLarge
        if name == "workspace":
            section = rows[0] if rows else b"null"
            size += 0 if rows else len(section)
        else:
            section = b"[" + b",".join(rows) + b"]"
        if size > max_bytes:
            raise ExportTooLarge
        parts.append(prefix + section)
    return b"".join(parts) + b"}"


def purge(connection, settings, batch: int = 1000, max_batches: int = 50) -> dict[str, int]:
    """Delete operational records past their retention period, in committed batches of `batch` rows
    and at most `max_batches` per table per call (the rest goes on the next hourly pass). Returns rows
    removed per table."""
    days = {
        "alert_days": settings.retention_alert_days,
        "feedback_days": settings.retention_feedback_days,
        "occurrence_days": settings.retention_occurrence_days,
        "batch": batch,
    }
    removed: dict[str, int] = {}
    for table, query in PURGES.items():
        removed[table] = 0
        for _ in range(max_batches):
            count = connection.execute(query, days).rowcount
            connection.commit()
            removed[table] += count
            if count < batch:
                break
    return removed
