"""Phase 7 alerts watchdog (D7): open, refresh and resolve operational alerts.

Each alert kind is one fixed query that lists the subjects currently in that condition. A sweep
opens an alert for a new subject, refreshes `last_seen_at` while it stays, and resolves every open
alert of that kind whose subject has recovered. The database keeps at most one open alert per
(kind, subject); opening one queues Telegram notifications through a trigger (migration 0009).

The worker sweeps every kind except its own heartbeat; the executor sweeps only `worker_stale`, so
a stopped worker or a stopped executor is still reported by the other process.

Subjects are identifiers (workspace, task, schedule, connection ids) or service names: never
document text, email text, names or tokens (D9).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

# Protocol bound: one sweep never opens more than this many alerts of one kind.
MAX_SUBJECTS_PER_KIND = 200

# Fixed literals, never user input. Each returns (workspace_id, subject) in a stable order, at most
# %(limit)s rows (the sweep asks for one past its bound to know whether the list was cut).
CONDITIONS: dict[str, str] = {
    "worker_stale": "SELECT NULL::uuid AS workspace_id, service AS subject FROM worker_heartbeats "
    "WHERE updated_at < now() - make_interval(secs => %(stale)s) ORDER BY subject LIMIT %(limit)s",
    "executor_stale": "SELECT NULL::uuid AS workspace_id, executor_id AS subject FROM executor_heartbeats "
    "WHERE updated_at < now() - make_interval(secs => %(stale)s) ORDER BY subject LIMIT %(limit)s",
    # Ready to run (no backoff, no unfinished prerequisite) and waiting longer than the threshold.
    "queue_stuck": "SELECT t.workspace_id, t.workspace_id::text AS subject FROM tasks t WHERE t.status = 'queued' "
    "AND coalesce(t.next_attempt_at, t.updated_at) < now() - make_interval(secs => %(queue)s) "
    "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id = d.depends_on WHERE d.task_id = t.id AND p.status <> 'completed') "
    "GROUP BY t.workspace_id ORDER BY subject LIMIT %(limit)s",
    "action_referred": "SELECT workspace_id, id::text AS subject FROM actions WHERE state = 'referred' ORDER BY subject LIMIT %(limit)s",
    "connector_reconnect": "SELECT workspace_id, id::text AS subject FROM connections WHERE status = 'needs_reconnect' ORDER BY subject LIMIT %(limit)s",
    "schedule_late": "SELECT workspace_id, id::text AS subject FROM schedules WHERE NOT paused AND deleted_at IS NULL "
    "AND next_run_at < now() - make_interval(secs => %(late)s) ORDER BY subject LIMIT %(limit)s",
}
WORKER_KINDS = ("executor_stale", "queue_stuck", "action_referred", "connector_reconnect", "schedule_late")
EXECUTOR_KINDS = ("worker_stale",)


@lru_cache
def catalog(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    kinds = data["kinds"]
    fallback = data["unknownKind"]
    if fallback["severity"] not in ("critical", "warning") or not fallback["title"] or not fallback["action"]:
        raise ValueError("The alerts catalog needs a complete unknownKind entry")
    if set(kinds) != set(CONDITIONS):
        raise ValueError("The alerts catalog must describe exactly the watched alert kinds")
    for kind, entry in kinds.items():
        if entry["scope"] not in ("platform", "workspace") or entry["severity"] not in ("critical", "warning"):
            raise ValueError(f"Alert kind {kind} has an unknown scope or severity")
        if not isinstance(entry["notify"], bool) or not 5 <= len(entry["title"]) <= 120 or not 5 <= len(entry["action"]) <= 240:
            raise ValueError(f"Alert kind {kind} is incomplete")
    return data


def sweep(connection, kinds: tuple[str, ...], thresholds: dict[str, int], alerts_file: Path) -> dict[str, int]:
    """Bring the open alerts of `kinds` in line with the current conditions. Returns counts."""
    entries = catalog(alerts_file)["kinds"]
    opened = resolved = 0
    for kind in kinds:
        # A stable order, and one row past the bound to know whether the list was cut: a cut list must
        # not resolve the alerts of subjects it left out (they would close and reopen every sweep).
        found = connection.execute(CONDITIONS[kind], thresholds | {"limit": MAX_SUBJECTS_PER_KIND + 1}).fetchall()
        truncated = len(found) > MAX_SUBJECTS_PER_KIND
        rows = found[:MAX_SUBJECTS_PER_KIND]
        subjects = [str(row["subject"]) for row in rows]
        for row in rows:
            created = connection.execute(
                "INSERT INTO alerts(workspace_id,kind,subject,notify) VALUES(%s,%s,%s,%s) "
                "ON CONFLICT (kind,subject) WHERE resolved_at IS NULL DO UPDATE SET last_seen_at=now() RETURNING (xmax = 0) AS inserted",
                (row["workspace_id"], kind, str(row["subject"]), entries[kind]["notify"]),
            ).fetchone()
            opened += 1 if created and created["inserted"] else 0
        if truncated:
            continue
        gone = connection.execute(
            "UPDATE alerts SET resolved_at=now() WHERE kind=%s AND resolved_at IS NULL AND NOT (subject = ANY(%s)) RETURNING id",
            (kind, subjects),
        ).fetchall()
        resolved += len(gone)
    # Alerts of a kind no longer watched can never recover through a condition: resolve them.
    retired = connection.execute(
        "UPDATE alerts SET resolved_at=now() WHERE resolved_at IS NULL AND NOT (kind = ANY(%s)) RETURNING id", (list(CONDITIONS),)
    ).fetchall()
    return {"opened": opened, "resolved": resolved + len(retired)}


def thresholds(settings) -> dict[str, int]:
    """The thresholds a process has: the executor knows only the heartbeat one."""
    found = {"stale": settings.alert_heartbeat_stale_seconds}
    for name, field in (("queue", "alert_queue_age_seconds"), ("late", "alert_schedule_late_seconds")):
        if hasattr(settings, field):
            found[name] = getattr(settings, field)
    return found


def sweep_with(database, settings, kinds: tuple[str, ...]) -> dict[str, int]:
    """One sweep in its own transaction (the worker's and the executor's entry point)."""
    with database() as connection:
        return sweep(connection, kinds, thresholds(settings), settings.alerts_file)
