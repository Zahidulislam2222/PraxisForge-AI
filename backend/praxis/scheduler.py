"""Phase 7 scheduler (D1–D5): turns due schedules into ordinary queued tasks.

Runs inside the worker loop. Each pass claims due schedules one at a time, each in its own
transaction with `FOR UPDATE SKIP LOCKED`, so two workers never handle the same schedule and a
worker killed mid-claim leaves the row for the next pass (D4). Every occurrence the scheduler
handles is recorded once under its occurrence key (schedule id + UTC instant): the task it creates
carries the same key as its idempotency key, so a repeat can never create a second task (D2).

A schedule creates a task exactly as the API would: the template is validated against the same
contract, the evidence must still be shared with every role, the schedule's owner must still be an
owner or operator, and the workspace's queue limit and daily task quota apply (D5).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .cadence import Rule, next_after, occurrence_key, occurrences_between
from .contracts import ALL_WORKSPACE_ROLES, EDIT_ROLES, TaskInput
from .security import payload_hash


def rule_for(row: dict[str, Any]) -> Rule:
    return Rule(
        row["cadence"],
        row["timezone"],
        interval_minutes=row["interval_minutes"],
        at=row["at_time"],
        weekday=row["weekday"],
        anchor=row["anchor"],
    )


def daily_tasks(connection, workspace_id) -> int:
    """Tasks the workspace created in the last 24 hours (the daily quota window, D5)."""
    row = connection.execute(
        "SELECT count(*) AS n FROM tasks WHERE workspace_id=%s AND created_at>now()-interval '1 day'", (workspace_id,)
    ).fetchone()
    return int(row["n"]) if row else 0


def open_tasks(connection, workspace_id) -> int:
    row = connection.execute("SELECT count(*) AS n FROM tasks WHERE workspace_id=%s AND status IN ('queued','running')", (workspace_id,)).fetchone()
    return int(row["n"]) if row else 0


def refusal(connection, settings, schedule: dict[str, Any]) -> tuple[str, dict | None]:
    """Why this schedule may not create a task now, or ("created", payload) when it may."""
    role = connection.execute(
        "SELECT role FROM members WHERE workspace_id=%s AND user_id=%s", (schedule["workspace_id"], schedule["owner_id"])
    ).fetchone()
    if not role or role["role"] not in EDIT_ROLES:
        return "invalid", None
    try:
        payload = TaskInput.model_validate(schedule["template"]).model_dump(mode="json")
    except ValidationError:
        return "invalid", None
    wanted = set(payload["document_ids"])
    shared = connection.execute(
        "SELECT count(*) AS n FROM documents WHERE workspace_id=%s AND id::text=ANY(%s) AND active AND deleted_at IS NULL AND allowed_roles @> %s::text[]",
        (schedule["workspace_id"], list(wanted), list(ALL_WORKSPACE_ROLES)),
    ).fetchone()
    if not shared or shared["n"] != len(wanted):
        return "invalid", None
    if daily_tasks(connection, schedule["workspace_id"]) >= settings.workspace_daily_task_quota:
        return "quota_exceeded", None
    if open_tasks(connection, schedule["workspace_id"]) >= settings.queue_limit:
        return "queue_full", None
    return "created", payload


def record(connection, schedule, scheduled_for: datetime, status: str, now: datetime, task_id=None) -> bool:
    """Record one handled occurrence; False when it was already handled (a duplicate trigger)."""
    lateness = max(0, int((now - scheduled_for).total_seconds()))
    inserted = connection.execute(
        "INSERT INTO schedule_occurrences(schedule_id,scheduled_for,workspace_id,status,task_id,lateness_seconds) "
        "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING schedule_id",
        (schedule["id"], scheduled_for, schedule["workspace_id"], status, task_id, lateness),
    ).fetchone()
    return inserted is not None


def fire(connection, settings, schedule: dict[str, Any], scheduled_for: datetime, now: datetime) -> str:
    """Handle one occurrence: create its task, or record why not. Returns the occurrence status."""
    key = occurrence_key(str(schedule["id"]), scheduled_for)
    done = connection.execute(
        "SELECT status FROM schedule_occurrences WHERE schedule_id=%s AND scheduled_for=%s", (schedule["id"], scheduled_for)
    ).fetchone()
    if done:
        return "duplicate"
    status, payload = refusal(connection, settings, schedule)
    if status != "created" or payload is None:
        record(connection, schedule, scheduled_for, status, now)
        return status
    task_id = uuid4()
    created = connection.execute(
        "INSERT INTO tasks(id,workspace_id,owner_id,idempotency_key,input_hash,request,status) VALUES(%s,%s,%s,%s,%s,%s,'queued') "
        "ON CONFLICT (workspace_id,idempotency_key) DO NOTHING RETURNING id",
        (task_id, schedule["workspace_id"], schedule["owner_id"], key, payload_hash(payload), Jsonb(payload)),
    ).fetchone()
    if not created:
        return "duplicate"
    connection.execute(
        "INSERT INTO events(task_id,kind,detail) VALUES(%s,'task.queued',%s)",
        (task_id, Jsonb({"input_hash": payload_hash(payload), "schedule_id": str(schedule["id"]), "occurrence": key})),
    )
    record(connection, schedule, scheduled_for, "created", now, task_id)
    return "created"


def plan(settings, schedule: dict[str, Any], now: datetime, since: datetime | None = None) -> tuple[list[datetime], list[datetime]]:
    """Split the due occurrences into (to_run, to_skip) by the missed-run policy (D3).

    An occurrence within the grace window is on time and runs, and so is one that fell due after this
    worker's previous successful pass (`since`): the scheduler was up, only busy running a task, so
    nothing was missed. Older ones were missed (downtime): `skip` records them without tasks;
    `run_once` runs only the newest missed one, and none at all when an on-time occurrence runs in
    the same pass.
    """
    rule = rule_for(schedule)
    first = schedule["next_run_at"]
    due = [first] + occurrences_between(rule, first, now)
    grace = timedelta(seconds=settings.schedule_grace_seconds)

    def is_on_time(t: datetime) -> bool:
        return now - t <= grace or (since is not None and t >= since - grace)

    on_time = [t for t in due if is_on_time(t)]
    missed = [t for t in due if not is_on_time(t)]
    if schedule["missed_policy"] == "run_once" and missed and not on_time:
        return [missed[-1]], missed[:-1]
    return on_time, missed


def run_due(database, settings, since: datetime | None = None) -> dict[str, int]:
    """One scheduler pass: at most `scheduler_batch` schedules, one transaction each. `since` is the
    database time of this worker's previous successful pass (None after a start or an outage).
    `batch_full` in the result means schedules may still be due: the caller keeps its `since`."""
    counts: dict[str, int] = {}
    for _ in range(settings.scheduler_batch):
        with database() as connection:
            schedule = connection.execute(
                "SELECT * FROM schedules WHERE NOT paused AND deleted_at IS NULL AND next_run_at<=now() "
                "ORDER BY next_run_at FOR UPDATE SKIP LOCKED LIMIT 1"
            ).fetchone()
            if not schedule:
                return counts
            # The workspace lock is the one the API takes before counting its queue and quota.
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(schedule["workspace_id"]),))
            now_row = connection.execute("SELECT now() AS now").fetchone()
            if now_row is None:
                raise RuntimeError("Database clock unavailable")
            now = now_row["now"]
            to_run, to_skip = plan(settings, schedule, now, since)
            for scheduled_for in to_skip:
                if record(connection, schedule, scheduled_for, "skipped", now):
                    counts["skipped"] = counts.get("skipped", 0) + 1
            for scheduled_for in to_run:
                status = fire(connection, settings, schedule, scheduled_for, now)
                counts[status] = counts.get(status, 0) + 1
            handled = to_run + to_skip
            last = max(handled) if handled else schedule["last_run_at"]
            invalid = any(
                connection.execute(
                    "SELECT 1 FROM schedule_occurrences WHERE schedule_id=%s AND scheduled_for=%s AND status='invalid'", (schedule["id"], t)
                ).fetchone()
                for t in to_run
            )
            # A schedule whose owner, template or evidence is no longer valid pauses instead of
            # recording an invalid occurrence every period; its owner fixes it and resumes it.
            connection.execute(
                "UPDATE schedules SET last_run_at=%s,next_run_at=%s,paused=paused OR %s,updated_at=now() WHERE id=%s",
                (last, next_after(rule_for(schedule), now), invalid, schedule["id"]),
            )
    counts["batch_full"] = 1
    return counts
