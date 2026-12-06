"""Phase 7: schedules (D1–D4), quotas and fair claiming (D5), health, metrics and redaction (D6–D9),
alerts (D7) and assistant feedback (D12), against the real database."""

from __future__ import annotations

import threading
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from helpers import check, check_status
from test_identity import browser, invite_and_join, sign_in

from praxis import ops, scheduler, watchdog, worker
from praxis.db import system_database
from praxis.settings import get_migration_settings, get_settings

SETTINGS = get_settings()
# Seeded into documents and task text: none of these may ever appear in health, export or metrics (D9).
SECRET_MARKER = "SEEDED-SECRET-" + uuid4().hex


def owner_sql(query, params=()):
    with psycopg.connect(get_migration_settings().migration_database_url.get_secret_value(), autocommit=True) as connection:
        return connection.execute(query, params)


def rows(query, params=()):
    with system_database() as connection:
        return connection.execute(query, params).fetchall()


def evidence(client, headers, workspace, text="Synthetic notes: Alex will send the revised agenda."):
    created = client.post(
        f"/api/workspaces/{workspace}/documents",
        headers=headers,
        json={"title": "Notes " + uuid4().hex[:6], "content": text, "source": "Synthetic"},
    )
    check_status(created, 201)
    return created.json()["id"]


def template(document_id, request="Prepare the weekly client follow-up draft from the shared notes."):
    return {
        "request": request,
        "client": "Synthetic test client",
        "recipient": "morgan@example.test",
        "account": "internal-drafts",
        "document_ids": [document_id],
    }


def schedule(admin, **changes):
    client, headers, workspace, _ = admin
    body = {
        "name": "Weekly follow-up",
        "template": template(evidence(client, headers, workspace)),
        "cadence": "interval",
        "interval_minutes": 60,
        "timezone": "Asia/Dhaka",
        "missed_policy": "skip",
    } | changes
    return client.post(f"/api/workspaces/{workspace}/schedules", headers=headers, json=body)


def make_due(schedule_id, minutes_ago=1):
    """Move a schedule's next run into the past, as if the clock had reached it."""
    with system_database() as connection:
        connection.execute(
            "UPDATE schedules SET next_run_at=now()-make_interval(mins=>%s),anchor=now()-make_interval(mins=>%s) WHERE id=%s",
            (minutes_ago, minutes_ago, schedule_id),
        )


def run_scheduler(**overrides):
    settings = SETTINGS.model_copy(update=overrides) if overrides else SETTINGS
    return scheduler.run_due(system_database, settings)


def occurrences(schedule_id):
    return rows("SELECT status,task_id,lateness_seconds FROM schedule_occurrences WHERE schedule_id=%s ORDER BY scheduled_for", (schedule_id,))


# -- D1 schedules API ---------------------------------------------------------------------------


def test_schedules_are_validated_when_made(admin):
    check_status(schedule(admin, interval_minutes=SETTINGS.schedule_min_interval_minutes - 1), 422)
    check_status(schedule(admin, timezone="Mars/Olympus"), 422)
    check_status(schedule(admin, cadence="weekly", at_time="09:00", interval_minutes=None), 422)
    check_status(schedule(admin, cadence="daily", interval_minutes=None), 422)
    made = schedule(admin, cadence="weekly", at_time="09:30", weekday=0, interval_minutes=None, timezone="America/New_York")
    check_status(made, 201)
    body = made.json()
    check(body["at_time"] == "09:30:00" and body["weekday"] == 0 and body["next_run_at"], "a weekly schedule with its next run")


def test_only_owners_and_operators_manage_schedules_and_others_cannot_see_them(admin):
    client, headers, workspace, _ = admin
    made = schedule(admin)
    check_status(made, 201)
    email, password = invite_and_join(admin, "auditor")
    with browser() as auditor:
        auditor_headers = sign_in(auditor, email, password)
        listed = auditor.get(f"/api/workspaces/{workspace}/schedules", headers=auditor_headers)
        check(listed.status_code == 200 and len(listed.json()) == 1, "an auditor may read schedules")
        refused = auditor.patch(f"/api/workspaces/{workspace}/schedules/{made.json()['id']}", headers=auditor_headers, json={"paused": True})
        check_status(refused, 403)
    other = client.post("/api/workspaces", headers=headers, json={"name": "Other client"}).json()["id"]
    check(client.get(f"/api/workspaces/{other}/schedules", headers=headers).json() == [], "schedules stay in their workspace")
    check_status(client.delete(f"/api/workspaces/{other}/schedules/{made.json()['id']}", headers=headers), 404)


def test_pause_resume_and_delete(admin):
    client, headers, workspace, _ = admin
    made = schedule(admin).json()
    paused = client.patch(f"/api/workspaces/{workspace}/schedules/{made['id']}", headers=headers, json={"paused": True})
    check(paused.status_code == 200 and paused.json()["paused"], "paused")
    make_due(made["id"], minutes_ago=180)
    check(run_scheduler() == {}, "a paused schedule never runs")
    resumed = client.patch(f"/api/workspaces/{workspace}/schedules/{made['id']}", headers=headers, json={"paused": False}).json()
    check(not resumed["paused"], "resumed")
    check(run_scheduler() == {}, "resuming starts from now: runs inside the pause are not made up")
    check_status(client.delete(f"/api/workspaces/{workspace}/schedules/{made['id']}", headers=headers), 204)
    check(client.get(f"/api/workspaces/{workspace}/schedules", headers=headers).json() == [], "deleted")


# -- D2/D4 occurrence keys, duplicates and restarts -----------------------------------------------


def test_a_due_schedule_creates_one_task_under_its_occurrence_key(admin):
    client, headers, workspace, _ = admin
    made = schedule(admin).json()
    make_due(made["id"])
    check(run_scheduler() == {"created": 1}, "one task")
    created = occurrences(made["id"])
    check(len(created) == 1 and created[0]["status"] == "created" and created[0]["lateness_seconds"] >= 60, f"recorded with lateness: {created}")
    task = rows("SELECT idempotency_key,owner_id,status,request FROM tasks WHERE id=%s", (created[0]["task_id"],))[0]
    check(task["idempotency_key"].startswith(made["id"] + ":") and task["status"] == "queued", "the occurrence key is the idempotency key")
    check(task["request"] == made["template"], "the task is exactly the template")
    check(run_scheduler() == {}, "a second pass finds nothing due")
    schedules = client.get(f"/api/workspaces/{workspace}/schedules", headers=headers).json()
    check(schedules[0]["last_run_at"] and schedules[0]["next_run_at"] > schedules[0]["last_run_at"], "the next run moved on")


def test_a_repeated_trigger_for_the_same_instant_creates_no_second_task(admin):
    made = schedule(admin).json()
    make_due(made["id"])
    before = rows("SELECT next_run_at FROM schedules WHERE id=%s", (made["id"],))[0]["next_run_at"]
    run_scheduler()
    # A restart that lost the schedule's update (crash after the task commit) sees the same instant again.
    with system_database() as connection:
        connection.execute("UPDATE schedules SET next_run_at=%s WHERE id=%s", (before, made["id"]))
    check(run_scheduler() == {"duplicate": 1}, "the occurrence key refuses a second task")
    check(len(rows("SELECT id FROM tasks WHERE idempotency_key LIKE %s", (made["id"] + ":%",))) == 1, "still one task")


def test_two_schedulers_at_once_create_one_task(admin):
    made = schedule(admin).json()
    make_due(made["id"])
    results: list[dict] = []
    gate = threading.Barrier(2)

    def run():
        gate.wait()
        results.append(run_scheduler())

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(sum(result.get("created", 0) for result in results) == 1, f"exactly one created: {results}")
    check(len(rows("SELECT id FROM tasks WHERE idempotency_key LIKE %s", (made["id"] + ":%",))) == 1, "one task")


# -- D3 missed runs -----------------------------------------------------------------------------


def test_missed_runs_are_skipped_or_run_once_by_policy(admin):
    skip = schedule(admin, missed_policy="skip").json()
    once = schedule(admin, missed_policy="run_once").json()
    for made in (skip, once):
        make_due(made["id"], minutes_ago=5 * 60 + 30)  # 05:30 of downtime: six hourly runs missed
    result = run_scheduler()
    check(result == {"skipped": 11, "created": 1}, f"six skipped, five skipped plus one run: {result}")
    check([row["status"] for row in occurrences(skip["id"])] == ["skipped"] * 6, "skip: recorded without tasks")
    statuses = [row["status"] for row in occurrences(once["id"])]
    check(statuses == ["skipped"] * 5 + ["created"], f"run_once: only the newest missed run: {statuses}")


def test_a_worker_busy_with_a_long_task_does_not_skip_what_fell_due_meanwhile(admin):
    """Review fix (D3): the worker's previous pass was 12 minutes ago because it ran a long task, not
    because it was down. The occurrence due 9 minutes ago is past the grace window, yet on time."""
    made = schedule(admin, missed_policy="skip", interval_minutes=15).json()
    make_due(made["id"], minutes_ago=9)
    previous_pass = rows("SELECT now()-interval '12 minutes' AS t")[0]["t"]
    check(SETTINGS.schedule_grace_seconds < 9 * 60, "the occurrence is outside the grace window")
    check(scheduler.run_due(system_database, SETTINGS, since=previous_pass) == {"created": 1}, "run, not skipped")
    make_due(made["id"], minutes_ago=9)
    check(scheduler.run_due(system_database, SETTINGS, since=None) == {"skipped": 1}, "after a restart it counts as missed")


# -- D5 quotas, queue limit, invalid schedules and fair claiming ----------------------------------


def test_the_daily_quota_refuses_api_and_scheduled_tasks(admin, monkeypatch):
    from praxis import api

    client, headers, workspace, _ = admin
    monkeypatch.setattr(api.settings, "workspace_daily_task_quota", 1)
    document = evidence(client, headers, workspace)
    first = client.post(f"/api/workspaces/{workspace}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=template(document))
    check_status(first, 202)
    second = client.post(f"/api/workspaces/{workspace}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=template(document))
    check(second.status_code == 429 and "quota" in second.json()["detail"], "the API refuses past the quota")
    batch = client.post(
        f"/api/workspaces/{workspace}/batches",
        headers={**headers, "idempotency-key": str(uuid4())},
        json={"title": "Two more", "items": [template(document)]},
    )
    check_status(batch, 429)
    made = schedule(admin).json()
    make_due(made["id"])
    check(run_scheduler(workspace_daily_task_quota=1) == {"quota_exceeded": 1}, "the scheduler records quota_exceeded")
    check(occurrences(made["id"])[0]["task_id"] is None, "and creates no task")


def test_a_full_queue_is_recorded_not_overfilled(admin):
    made = schedule(admin).json()
    make_due(made["id"])
    check(run_scheduler(queue_limit=1) == {"created": 1}, "fits")
    make_due(made["id"])
    check(run_scheduler(queue_limit=1) == {"queue_full": 1}, "the queue is full now")


def test_a_schedule_whose_owner_lost_the_right_to_edit_pauses_itself(admin):
    client, headers, workspace, _ = admin
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        operator_headers = sign_in(operator, email, password)
        document = evidence(client, headers, workspace)
        made = operator.post(
            f"/api/workspaces/{workspace}/schedules",
            headers=operator_headers,
            json={
                "name": "Operator run",
                "template": template(document),
                "cadence": "interval",
                "interval_minutes": 60,
                "timezone": "UTC",
                "missed_policy": "skip",
            },
        )
        check_status(made, 201)
    member = rows("SELECT id FROM users WHERE email=%s", (email,))[0]["id"]
    check_status(client.patch(f"/api/workspaces/{workspace}/members/{member}", headers=headers, json={"role": "auditor"}), 200)
    make_due(made.json()["id"])
    check(run_scheduler() == {"invalid": 1}, "no task runs as someone who may no longer submit tasks")
    check(rows("SELECT paused FROM schedules WHERE id=%s", (made.json()["id"],))[0]["paused"], "the schedule paused itself")


def test_claiming_is_fair_across_workspaces(admin):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Quiet client"}).json()["id"]
    busy = [evidence(client, headers, first) for _ in range(3)]
    for document in busy:
        check_status(
            client.post(f"/api/workspaces/{first}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=template(document)), 202
        )
    quiet = evidence(client, headers, second)
    check_status(client.post(f"/api/workspaces/{second}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=template(quiet)), 202)
    order = []
    for _ in range(3):
        task = worker.claim()
        check(task is not None, "a ready task")
        order.append(str(task["workspace_id"]))
    check(order[:2] in ([first, second], [second, first]), f"the quiet workspace is not starved behind the busy one: {order}")


# -- D6/D8/D9 health, export, metrics and redaction -----------------------------------------------


def seed_secret_text(admin):
    client, headers, workspace, _ = admin
    document = evidence(client, headers, workspace, text="Confidential note " + SECRET_MARKER + " about the client.")
    check_status(
        client.post(
            f"/api/workspaces/{workspace}/tasks",
            headers={**headers, "idempotency-key": str(uuid4())},
            json=template(document, request="Draft a reply quoting " + SECRET_MARKER + " for the client."),
        ),
        202,
    )
    made = schedule(admin, name="Schedule " + SECRET_MARKER)
    check_status(made, 201)


def test_health_and_the_diagnostic_export_carry_no_text(admin):
    client, headers, workspace, _ = admin
    seed_secret_text(admin)
    health = client.get(f"/api/workspaces/{workspace}/health", headers=headers)
    check_status(health, 200)
    body = health.json()
    check(body["tasks"]["queued"] == 1 and body["indicators"]["daily_task_quota"] == SETTINGS.workspace_daily_task_quota, "counts")
    exported = client.get(f"/api/workspaces/{workspace}/health/export", headers=headers)
    check_status(exported, 200)
    check("attachment" in exported.headers["content-disposition"], "downloaded as a file")
    check(SECRET_MARKER not in exported.text, "the export carries no document, task or schedule text")
    check(exported.json()["schema"]["ready"] and exported.json()["tasks"]["queued"] == 1, "versions and counts")
    check(SETTINGS.mfa_key.get_secret_value() not in exported.text, "no keys")


def test_the_export_is_for_owners_and_metrics_for_the_administrator(admin):
    client, headers, workspace, _ = admin
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        operator_headers = sign_in(operator, email, password)
        check_status(operator.get(f"/api/workspaces/{workspace}/health", headers=operator_headers), 200)
        check_status(operator.get(f"/api/workspaces/{workspace}/health/export", headers=operator_headers), 403)
        check_status(operator.get("/api/metrics", headers=operator_headers), 403)
    with browser() as anonymous:
        check_status(anonymous.get("/api/metrics"), 401)


def test_metrics_are_prometheus_text_with_fixed_labels_and_no_text(admin):
    client, headers, workspace, _ = admin
    seed_secret_text(admin)
    answer = client.post(f"/api/workspaces/{workspace}/assistant/ask", headers=headers, json={"question": "How do schedules work?"})
    check_status(answer, 200)
    response = client.get("/api/metrics", headers=headers)
    check(response.status_code == 200 and response.headers["content-type"].startswith("text/plain"), "text format")
    text = response.text
    check('praxis_tasks{status="queued"} 1' in text, "tasks by status")
    check("praxis_heartbeat_age_seconds" in text and "praxis_queue_oldest_ready_seconds" in text, "heartbeats and queue age")
    check('praxis_assistant_answers_total{audience="admin"' in text, "assistant outcomes")
    check(SECRET_MARKER not in text and "example.test" not in text, "no text, no addresses")
    labels = {line.split("{", 1)[1].split("}", 1)[0] for line in text.splitlines() if "{" in line and not line.startswith("#")}
    for label in labels:
        for pair in label.split(","):
            key, value = pair.split("=", 1)
            check(key in {"status", "state", "service", "kind", "audience", "outcome", "helpful", "quantile"}, f"fixed label key {key}")
            check(len(value) <= 40, "short fixed values")


def test_metrics_can_be_switched_off(admin, monkeypatch):
    from praxis import api

    client, headers, _, _ = admin
    monkeypatch.setattr(api.settings, "metrics_enabled", False)
    check_status(client.get("/api/metrics", headers=headers), 404)


# -- D7 alerts ----------------------------------------------------------------------------------


def worker_sweep():
    return watchdog.sweep_with(system_database, SETTINGS, watchdog.WORKER_KINDS)


def test_alerts_open_once_refresh_and_resolve_by_themselves(admin):
    client, headers, workspace, _ = admin
    owner_sql("DELETE FROM executor_heartbeats")
    owner_sql("INSERT INTO executor_heartbeats VALUES('executor-watch',now()-interval '1 hour')")
    first = worker_sweep()
    check(first["opened"] == 1, f"a stale executor opens one alert: {first}")
    check(worker_sweep()["opened"] == 0, "a second sweep only refreshes it")
    alerts = client.get(f"/api/workspaces/{workspace}/health", headers=headers).json()["alerts"]
    check([(a["kind"], a["severity"]) for a in alerts] == [("executor_stale", "critical")] and alerts[0]["title"], "platform alerts reach owners")
    owner_sql("UPDATE executor_heartbeats SET updated_at=now() WHERE executor_id='executor-watch'")
    check(worker_sweep()["resolved"] == 1, "recovered: resolved")
    check(client.get(f"/api/workspaces/{workspace}/health", headers=headers).json()["alerts"] == [], "no open alerts")
    owner_sql("DELETE FROM executor_heartbeats WHERE executor_id='executor-watch'")


def test_a_stuck_queue_and_a_late_schedule_raise_workspace_alerts(admin):
    client, headers, workspace, _ = admin
    made = schedule(admin).json()
    with system_database() as connection:
        connection.execute("UPDATE schedules SET next_run_at=now()-interval '2 hours' WHERE id=%s", (made["id"],))
    document = evidence(client, headers, workspace)
    client.post(f"/api/workspaces/{workspace}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=template(document))
    with system_database() as connection:
        connection.execute("UPDATE tasks SET updated_at=now()-interval '2 hours' WHERE workspace_id=%s", (workspace,))
    worker_sweep()
    kinds = sorted(a["kind"] for a in client.get(f"/api/workspaces/{workspace}/health", headers=headers).json()["alerts"])
    check(kinds == ["queue_stuck", "schedule_late"], f"both workspace alerts: {kinds}")
    other = client.post("/api/workspaces", headers=headers, json={"name": "Elsewhere"}).json()["id"]
    check(client.get(f"/api/workspaces/{other}/health", headers=headers).json()["alerts"] == [], "another workspace never sees them")


def test_the_executor_reports_a_stopped_worker():
    from test_actions import executor_settings

    settings = executor_settings()
    owner_sql(
        "INSERT INTO worker_heartbeats VALUES('primary',now()-interval '1 hour') ON CONFLICT(service) DO UPDATE SET updated_at=excluded.updated_at"
    )
    from praxis.executor import executor_database

    result = watchdog.sweep_with(lambda: executor_database(settings), settings, watchdog.EXECUTOR_KINDS)
    check(result["opened"] == 1, f"worker_stale opened by the executor's own login: {result}")
    owner_sql("UPDATE worker_heartbeats SET updated_at=now() WHERE service='primary'")
    check(watchdog.sweep_with(lambda: executor_database(settings), settings, watchdog.EXECUTOR_KINDS)["resolved"] == 1, "and resolved")


def test_the_alert_catalog_covers_every_watched_kind():
    entries = watchdog.catalog(SETTINGS.alerts_file)["kinds"]
    check(set(entries) == set(watchdog.CONDITIONS), "every kind has its text")
    check(set(watchdog.WORKER_KINDS) | set(watchdog.EXECUTOR_KINDS) == set(watchdog.CONDITIONS), "every kind is watched by someone")


# -- D12 assistant feedback ---------------------------------------------------------------------


def test_feedback_is_a_verdict_only_and_bounded(admin, monkeypatch):
    from praxis import api

    client, headers, workspace, _ = admin
    body = {"knowledge_version": "2026-12-06a+connectors-2026-12-06c", "helpful": True, "grounded": True}
    check_status(client.post(f"/api/workspaces/{workspace}/assistant/feedback", headers=headers, json=body), 201)
    check_status(client.post(f"/api/workspaces/{workspace}/assistant/feedback", headers=headers, json=body | {"comment": "free text"}), 422)
    stored = rows("SELECT audience,helpful FROM assistant_feedback")
    check(stored == [{"audience": "admin", "helpful": True}], f"the audience comes from the session, not the caller: {stored}")
    monkeypatch.setattr(api.settings, "assistant_rate_per_minute", 1)
    with browser() as public:
        origin = {"origin": SETTINGS.origin}
        check_status(public.post("/api/assistant/feedback", headers=origin, json=body | {"helpful": False}), 201)
        check_status(public.post("/api/assistant/feedback", headers=origin, json=body), 429)
        check_status(public.post("/api/assistant/feedback", headers={"origin": "https://elsewhere.example"}, json=body), 403)


def test_assistant_outcomes_are_counted_without_text():
    counters = ops.AssistantCounters()
    counters.add("public", "grounded")
    counters.add("public", "fallback")
    counters.add("public", "not-an-outcome")
    check(counters.snapshot() == {("public", "grounded"): 1, ("public", "fallback"): 1}, "only fixed outcomes")
    check(ops.outcome_of({"grounded": True}) == "grounded" and ops.outcome_of({"grounded": False, "degraded": True}) == "degraded", "mapping")


@pytest.fixture(autouse=True)
def heartbeats_fresh():
    """Other tests leave heartbeats behind; alert tests set exactly what they need."""
    owner_sql("INSERT INTO worker_heartbeats VALUES('primary',now()) ON CONFLICT(service) DO UPDATE SET updated_at=now()")
    owner_sql("UPDATE executor_heartbeats SET updated_at=now()")
    yield


def test_lateness_is_measured_from_the_scheduled_instant(admin):
    made = schedule(admin).json()
    make_due(made["id"], minutes_ago=3)
    run_scheduler()
    late = occurrences(made["id"])[0]["lateness_seconds"]
    check(timedelta(minutes=3).total_seconds() <= late < timedelta(minutes=4).total_seconds(), f"about three minutes late: {late}")


def test_logs_carry_no_seeded_text_or_keys(admin, caplog):
    """D9: everything the API, scheduler and watchdog log while handling seeded text stays free of it."""
    import logging

    from praxis.observability import JsonFormatter

    caplog.set_level(logging.DEBUG)
    # The app's loggers do not propagate (observability.configure): capture them where they write.
    app_logger = logging.getLogger("praxis")
    app_logger.addHandler(caplog.handler)
    try:
        seed_secret_text(admin)
        made = schedule(admin, name="Logged " + SECRET_MARKER)
        make_due(made.json()["id"])
        run_scheduler()
        worker_sweep()
        client, headers, workspace, _ = admin
        client.post(f"/api/workspaces/{workspace}/assistant/ask", headers=headers, json={"question": "Tell me about " + SECRET_MARKER})
    finally:
        app_logger.removeHandler(caplog.handler)
    formatter = JsonFormatter()
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    check(any(record.name.startswith("praxis") for record in caplog.records), "the app's own log lines were captured")
    check(SECRET_MARKER not in rendered, "no seeded document, task, schedule or question text in the logs")
    check(SETTINGS.mfa_key.get_secret_value() not in rendered, "no keys in the logs")


def test_schedule_changes_and_diagnostic_exports_are_audited(admin):
    """Phase 8 (E9): management actions land in the append-only audit log, readable by members."""
    client, headers, workspace, _ = admin
    created = schedule(admin)
    check_status(created, 201)
    schedule_id = created.json()["id"]
    path = f"/api/workspaces/{workspace}/schedules/{schedule_id}"
    check_status(client.patch(path, headers=headers, json={"paused": True}), 200)
    check_status(client.patch(path, headers=headers, json={"paused": False}), 200)
    check_status(client.delete(path, headers=headers), 204)
    check_status(client.get(f"/api/workspaces/{workspace}/health/export", headers=headers), 200)
    trail = client.get(f"/api/workspaces/{workspace}/audit", headers=headers).json()
    actions = [row["action"] for row in trail]
    for expected in ("schedule.created", "schedule.paused", "schedule.resumed", "schedule.deleted", "diagnostics.exported"):
        check(expected in actions, f"{expected} is audited")
    details = [row["detail"] for row in trail if row["action"].startswith("schedule.")]
    check(all(detail.get("schedule_id") == schedule_id for detail in details), "schedule audits name the schedule")


# -- review round 2: alert routing, capped sweeps, the catalog fallback ----------------------------


def pair_chat(workspace, email, chat_id):
    owner_sql(
        "INSERT INTO telegram_chats(id,workspace_id,user_id,chat_id) SELECT gen_random_uuid(),%s,id,%s FROM users WHERE email=%s",
        (workspace, chat_id, email),
    )


def alert_notifications(kind):
    return owner_sql(
        "SELECT u.email FROM notifications n JOIN alerts a ON a.id=n.alert_id JOIN telegram_chats c ON c.id=n.telegram_chat "
        "JOIN users u ON u.id=c.user_id WHERE a.kind=%s",
        (kind,),
    ).fetchall()


def test_platform_alerts_reach_each_administrator_once_and_executor_stale_reaches_no_phone(admin):
    from praxis.settings import get_bootstrap_settings

    client, headers, workspace, _ = admin
    admin_email = owner_sql("SELECT email FROM users WHERE is_admin LIMIT 1").fetchone()[0]
    approver_email, _ = invite_and_join(admin, "approver")
    pair_chat(workspace, admin_email, 7001)
    pair_chat(workspace, admin_email, 7002)
    pair_chat(workspace, approver_email, 7003)
    check(get_bootstrap_settings().admin_email == admin_email, "the bootstrap administrator")
    owner_sql("INSERT INTO worker_heartbeats VALUES('primary',now()-interval '1 hour') ON CONFLICT(service) DO UPDATE SET updated_at=excluded.updated_at")
    with system_database() as connection:
        watchdog.sweep(connection, ("worker_stale",), watchdog.thresholds(SETTINGS), SETTINGS.alerts_file)
    check([row[0] for row in alert_notifications("worker_stale")] == [admin_email], "one copy, to the administrator only")
    owner_sql("UPDATE worker_heartbeats SET updated_at=now() WHERE service='primary'")
    owner_sql("DELETE FROM executor_heartbeats")
    owner_sql("INSERT INTO executor_heartbeats VALUES('executor-watch',now()-interval '1 hour')")
    check(worker_sweep()["opened"] == 1, "executor_stale opens")
    check(alert_notifications("executor_stale") == [], "but queues no notification: nothing could deliver it")
    owner_sql("DELETE FROM executor_heartbeats WHERE executor_id='executor-watch'")


def test_a_capped_sweep_never_resolves_the_subjects_it_left_out(admin, monkeypatch):
    first, second = schedule(admin).json(), schedule(admin).json()
    for made in (first, second):
        owner_sql("UPDATE schedules SET next_run_at=now()-interval '2 hours' WHERE id=%s", (made["id"],))
    late = sorted([first["id"], second["id"]])
    owner_sql("INSERT INTO alerts(workspace_id,kind,subject,notify) SELECT workspace_id,'schedule_late',id::text,false FROM schedules WHERE id=%s", (late[1],))
    monkeypatch.setattr(watchdog, "MAX_SUBJECTS_PER_KIND", 1)
    with system_database() as connection:
        watchdog.sweep(connection, ("schedule_late",), watchdog.thresholds(SETTINGS), SETTINGS.alerts_file)
    open_subjects = {row[0] for row in owner_sql("SELECT subject FROM alerts WHERE kind='schedule_late' AND resolved_at IS NULL").fetchall()}
    check(open_subjects == set(late), f"the first is opened, the one past the cap stays open: {open_subjects}")


def test_an_alert_of_a_kind_the_catalog_no_longer_lists_still_shows(admin):
    client, headers, workspace, _ = admin
    owner_sql("INSERT INTO alerts(workspace_id,kind,subject,notify) VALUES(%s,'retired_kind','x',false)", (workspace,))
    alerts = client.get(f"/api/workspaces/{workspace}/health", headers=headers).json()["alerts"]
    fallback = watchdog.catalog(SETTINGS.alerts_file)["unknownKind"]
    check([a["title"] for a in alerts if a["kind"] == "retired_kind"] == [fallback["title"]], "the catalog's generic text")
    worker_sweep()
    check(owner_sql("SELECT resolved_at FROM alerts WHERE kind='retired_kind'").fetchone()[0] is not None, "and a sweep resolves it")


def test_a_full_scheduler_batch_says_so_and_the_rest_run_next_pass(admin):
    first, second = schedule(admin).json(), schedule(admin).json()
    for made in (first, second):
        make_due(made["id"])
    check(run_scheduler(scheduler_batch=1) == {"created": 1, "batch_full": 1}, "the batch was full")
    check(run_scheduler(scheduler_batch=1) == {"created": 1, "batch_full": 1}, "the second one runs next pass")
    check(run_scheduler(scheduler_batch=1) == {}, "then nothing is due")


def test_capabilities_publish_the_schedule_form_bounds(admin):
    client, headers, _, _ = admin
    limits = client.get("/api/capabilities", headers=headers).json()["limits"]
    check(limits["scheduleMinIntervalMinutes"] == SETTINGS.schedule_min_interval_minutes, "the minimum interval")
    check(limits["scheduleNameChars"] == 120 and limits["scheduleMaxIntervalMinutes"] == 10080 and limits["timezoneChars"] == 64, "contract bounds")
    check(limits["recipientMinChars"] == 3, "recipient minimum")
