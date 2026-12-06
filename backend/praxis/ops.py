"""Phase 7 operational visibility (D6, D8, D9, D12): health, diagnostics and metrics.

Everything here is counts, states, ages and identifiers. No document text, email text, task request
text, names, addresses or tokens is ever selected, so none can leak into the Health tab, the
diagnostic export or the metrics endpoint. Metric labels are fixed sets (statuses, states, kinds),
so label cardinality stays bounded.
"""

from __future__ import annotations

import threading
from collections import Counter
from datetime import datetime
from typing import Any

from . import watchdog

TASK_STATUSES = ("queued", "running", "approval", "completed", "blocked", "failed", "cancelled", "rejected")
ACTION_STATES = (
    "proposed",
    "policy_validated",
    "awaiting_approval",
    "approved",
    "executing",
    "accepted",
    "verified",
    "failed",
    "outcome_unknown",
    "referred",
    "rejected",
    "revoked",
    "expired",
)
CONNECTION_STATUSES = ("pending", "active", "needs_reconnect", "disconnect_requested", "disconnected", "failed")
OCCURRENCE_STATUSES = ("created", "skipped", "quota_exceeded", "queue_full", "invalid")
ASSISTANT_OUTCOMES = ("grounded", "fallback", "degraded", "rate_limited", "disabled")
AUDIENCES = ("public", "signed_in", "admin")


class AssistantCounters:
    """In-process assistant outcome counters (per API process, since it started)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Counter[tuple[str, str]] = Counter()

    def add(self, audience: str, outcome: str) -> None:
        if audience in AUDIENCES and outcome in ASSISTANT_OUTCOMES:
            with self._lock:
                self._counts[(audience, outcome)] += 1

    def snapshot(self) -> dict[tuple[str, str], int]:
        with self._lock:
            return dict(self._counts)


ASSISTANT = AssistantCounters()


def outcome_of(result: dict[str, Any]) -> str:
    if result.get("degraded"):
        return "degraded"
    return "grounded" if result.get("grounded") else "fallback"


def _counts(rows, key: str, known: tuple[str, ...]) -> dict[str, int]:
    found = {row[key]: int(row["n"]) for row in rows}
    return {name: found.get(name, 0) for name in known}


def _age(now: datetime, then: datetime | None) -> int | None:
    return None if then is None else max(0, int((now - then).total_seconds()))


def heartbeats(connection) -> dict[str, int | None]:
    now = connection.execute("SELECT now() AS now").fetchone()["now"]
    worker = connection.execute("SELECT max(updated_at) AS at FROM worker_heartbeats").fetchone()
    executor = connection.execute("SELECT max(updated_at) AS at FROM executor_heartbeats").fetchone()
    return {"worker": _age(now, worker["at"] if worker else None), "executor": _age(now, executor["at"] if executor else None)}


def open_alerts(connection, alerts_file, workspace_id=None) -> list[dict[str, Any]]:
    """Open alerts with their catalog texts: one workspace's plus platform ones, or all (None)."""
    entries = watchdog.catalog(alerts_file)["kinds"]
    if workspace_id is None:
        rows = connection.execute(
            "SELECT id,workspace_id,kind,subject,opened_at,last_seen_at FROM alerts WHERE resolved_at IS NULL ORDER BY opened_at LIMIT 200"
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT id,workspace_id,kind,subject,opened_at,last_seen_at FROM alerts WHERE resolved_at IS NULL "
            "AND (workspace_id IS NULL OR workspace_id=%s) ORDER BY opened_at LIMIT 200",
            (workspace_id,),
        ).fetchall()
    # An alert of a kind a later catalog no longer lists still shows, with the catalog's generic text.
    unknown = watchdog.catalog(alerts_file)["unknownKind"]
    return [row | {key: entries.get(row["kind"], unknown)[key] for key in ("severity", "title", "action")} for row in rows]


def workspace_health(connection, settings, workspace_id) -> dict[str, Any]:
    """The Health tab (D8): service indicators against objectives, alerts and schedules."""
    now = connection.execute("SELECT now() AS now").fetchone()["now"]
    tasks = connection.execute("SELECT status,count(*) AS n FROM tasks WHERE workspace_id=%s GROUP BY status", (workspace_id,)).fetchall()
    oldest = connection.execute(
        "SELECT min(coalesce(t.next_attempt_at,t.updated_at)) AS at FROM tasks t WHERE t.workspace_id=%s AND t.status='queued' "
        "AND (t.next_attempt_at IS NULL OR t.next_attempt_at<=now()) "
        "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status<>'completed')",
        (workspace_id,),
    ).fetchone()
    settled = connection.execute(
        "SELECT count(*) FILTER (WHERE status='completed') AS ok, count(*) FILTER (WHERE status='failed') AS failed, "
        "count(*) FILTER (WHERE created_at>now()-interval '1 day') AS created FROM tasks WHERE workspace_id=%s AND updated_at>now()-interval '1 day'",
        (workspace_id,),
    ).fetchone()
    created_today = connection.execute(
        "SELECT count(*) AS n FROM tasks WHERE workspace_id=%s AND created_at>now()-interval '1 day'", (workspace_id,)
    ).fetchone()
    connections = connection.execute("SELECT status,count(*) AS n FROM connections WHERE workspace_id=%s GROUP BY status", (workspace_id,)).fetchall()
    schedules = connection.execute(
        "SELECT s.id,s.name,s.cadence,s.interval_minutes,s.at_time,s.weekday,s.timezone,s.missed_policy,s.paused,s.next_run_at,s.last_run_at,"
        "o.status AS last_status,o.lateness_seconds AS last_lateness_seconds FROM schedules s "
        "LEFT JOIN LATERAL (SELECT status,lateness_seconds FROM schedule_occurrences WHERE schedule_id=s.id ORDER BY scheduled_for DESC LIMIT 1) o ON true "
        "WHERE s.workspace_id=%s AND s.deleted_at IS NULL ORDER BY s.created_at",
        (workspace_id,),
    ).fetchall()
    finished = int(settled["ok"]) + int(settled["failed"]) if settled else 0
    beats = heartbeats(connection)
    oldest_age = _age(now, oldest["at"] if oldest else None)
    return {
        "checked_at": now,
        "indicators": {
            "queue_oldest_ready_seconds": oldest_age,
            "queue_objective_seconds": settings.alert_queue_age_seconds,
            "success_rate_24h": None if finished == 0 else round(int(settled["ok"]) / finished, 4),
            "success_objective": settings.slo_success_rate,
            "finished_24h": finished,
            "worker_heartbeat_seconds": beats["worker"],
            "executor_heartbeat_seconds": beats["executor"],
            "heartbeat_objective_seconds": settings.alert_heartbeat_stale_seconds,
            "tasks_created_24h": int(created_today["n"]) if created_today else 0,
            "daily_task_quota": settings.workspace_daily_task_quota,
        },
        "tasks": _counts(tasks, "status", TASK_STATUSES),
        "connections": _counts(connections, "status", CONNECTION_STATUSES),
        "alerts": open_alerts(connection, settings.alerts_file, workspace_id),
        "schedules": schedules,
    }


def diagnostics(connection, settings, workspace_id, schema: dict[str, Any], knowledge_version: str) -> dict[str, Any]:
    """Owner diagnostic export (D8/D9): health plus states and versions. Identifiers, never text."""
    health = workspace_health(connection, settings, workspace_id)
    actions = connection.execute("SELECT state,count(*) AS n FROM actions WHERE workspace_id=%s GROUP BY state", (workspace_id,)).fetchall()
    occurrences = connection.execute(
        "SELECT status,count(*) AS n,max(lateness_seconds) AS worst FROM schedule_occurrences "
        "WHERE workspace_id=%s AND created_at>now()-interval '1 day' GROUP BY status",
        (workspace_id,),
    ).fetchall()
    documents = connection.execute(
        "SELECT count(*) FILTER (WHERE active AND deleted_at IS NULL) AS active, count(*) AS total FROM documents WHERE workspace_id=%s",
        (workspace_id,),
    ).fetchone()
    pending = connection.execute(
        "SELECT count(*) AS n FROM notifications WHERE workspace_id=%s AND sent_at IS NULL AND given_up_at IS NULL", (workspace_id,)
    ).fetchone()
    # Schedules keep identifiers and timing only: their names and templates are workspace text.
    schedules = [
        {
            key: row[key]
            for key in ("id", "cadence", "timezone", "missed_policy", "paused", "next_run_at", "last_run_at", "last_status", "last_lateness_seconds")
        }
        for row in health["schedules"]
    ]
    return {
        "kind": "praxisforge-diagnostics",
        "workspace_id": str(workspace_id),
        "generated_at": health["checked_at"],
        "schema": schema,
        "knowledge_version": knowledge_version,
        "indicators": health["indicators"],
        "tasks": health["tasks"],
        "actions": _counts(actions, "state", ACTION_STATES),
        "connections": health["connections"],
        "schedule_occurrences_24h": {
            row["status"]: {"count": int(row["n"]), "worst_lateness_seconds": int(row["worst"] or 0)} for row in occurrences
        },
        "schedules": schedules,
        "documents": {"active": int(documents["active"]), "total": int(documents["total"])} if documents else {},
        "notifications_pending": int(pending["n"]) if pending else 0,
        "alerts": [{key: alert[key] for key in ("kind", "severity", "subject", "opened_at", "last_seen_at")} for alert in health["alerts"]],
    }


def _line(name: str, value: float | int | None, labels: dict[str, str] | None = None) -> str:
    rendered = "" if not labels else "{" + ",".join(f'{key}="{val}"' for key, val in sorted(labels.items())) + "}"
    return f"{name}{rendered} {'NaN' if value is None else value}"


def metrics_text(connection, settings) -> str:
    """Platform metrics in the Prometheus text format (D6). Fixed label sets only."""
    out: list[str] = []

    def gauge(name: str, help_text: str, samples: list[tuple[dict[str, str] | None, float | int | None]], kind: str = "gauge") -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {kind}")
        out.extend(_line(name, value, labels) for labels, value in samples)

    tasks = _counts(connection.execute("SELECT status,count(*) AS n FROM tasks GROUP BY status").fetchall(), "status", TASK_STATUSES)
    gauge("praxis_tasks", "Tasks by status.", [({"status": status}, n) for status, n in tasks.items()])
    now = connection.execute("SELECT now() AS now").fetchone()["now"]
    oldest = connection.execute(
        "SELECT min(coalesce(next_attempt_at,updated_at)) AS at FROM tasks WHERE status='queued' AND (next_attempt_at IS NULL OR next_attempt_at<=now())"
    ).fetchone()
    gauge("praxis_queue_oldest_ready_seconds", "Age of the oldest ready queued task.", [(None, _age(now, oldest["at"] if oldest else None) or 0)])
    occurrences = connection.execute(
        "SELECT status,count(*) AS n FROM schedule_occurrences WHERE created_at>now()-interval '1 day' GROUP BY status"
    ).fetchall()
    gauge(
        "praxis_schedule_occurrences_24h",
        "Schedule occurrences handled in the last 24 hours by status.",
        [({"status": status}, n) for status, n in _counts(occurrences, "status", OCCURRENCE_STATUSES).items()],
    )
    late = connection.execute(
        "SELECT coalesce(max(lateness_seconds),0) AS worst, coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY lateness_seconds),0) AS p95 "
        "FROM schedule_occurrences WHERE created_at>now()-interval '1 day' AND status='created'"
    ).fetchone()
    gauge(
        "praxis_schedule_lateness_seconds",
        "Lateness of scheduled runs in the last 24 hours.",
        [({"quantile": "0.95"}, round(float(late["p95"]), 3)), ({"quantile": "1"}, int(late["worst"]))],
    )
    actions = _counts(connection.execute("SELECT state,count(*) AS n FROM actions GROUP BY state").fetchall(), "state", ACTION_STATES)
    gauge("praxis_actions", "Actions by state.", [({"state": state}, n) for state, n in actions.items()])
    beats = heartbeats(connection)
    gauge("praxis_heartbeat_age_seconds", "Seconds since each service last reported.", [({"service": name}, age) for name, age in beats.items()])
    connections = _counts(
        connection.execute("SELECT status,count(*) AS n FROM connections GROUP BY status").fetchall(), "status", CONNECTION_STATUSES
    )
    gauge("praxis_connections", "Account connections by status.", [({"status": status}, n) for status, n in connections.items()])
    pending = connection.execute("SELECT count(*) AS n FROM notifications WHERE sent_at IS NULL AND given_up_at IS NULL").fetchone()
    gauge("praxis_notifications_pending", "Telegram notifications waiting to be sent.", [(None, int(pending["n"]) if pending else 0)])
    kinds = tuple(watchdog.CONDITIONS)
    alerts = _counts(connection.execute("SELECT kind,count(*) AS n FROM alerts WHERE resolved_at IS NULL GROUP BY kind").fetchall(), "kind", kinds)
    gauge("praxis_alerts_open", "Open alerts by kind.", [({"kind": kind}, n) for kind, n in alerts.items()])
    counts = ASSISTANT.snapshot()
    gauge(
        "praxis_assistant_answers_total",
        "Assistant replies by audience and outcome (this API process, since it started).",
        [({"audience": a, "outcome": o}, counts.get((a, o), 0)) for a in AUDIENCES for o in ASSISTANT_OUTCOMES],
        kind="counter",
    )
    feedback = connection.execute(
        "SELECT audience,helpful,count(*) AS n FROM assistant_feedback WHERE created_at>now()-interval '1 day' GROUP BY audience,helpful"
    ).fetchall()
    found = {(row["audience"], row["helpful"]): int(row["n"]) for row in feedback}
    gauge(
        "praxis_assistant_feedback_24h",
        "Assistant answer verdicts in the last 24 hours.",
        [({"audience": a, "helpful": str(h).lower()}, found.get((a, h), 0)) for a in AUDIENCES for h in (True, False)],
    )
    return "\n".join(out) + "\n"
