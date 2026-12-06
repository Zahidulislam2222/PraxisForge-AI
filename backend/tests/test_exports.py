"""Phase 8 (E8): the owner's workspace export (allowlisted, no secrets, bounded, audited) and the
retention purge of operational records, against the real database."""

from __future__ import annotations

import json
from datetime import datetime
from uuid import uuid4

import psycopg
from helpers import check, check_status
from test_identity import browser, invite_and_join, sign_in

from praxis import exports
from praxis.db import system_database
from praxis.settings import get_migration_settings, get_settings

SETTINGS = get_settings()


def owner_sql(query, params=()):
    with psycopg.connect(get_migration_settings().migration_database_url.get_secret_value(), autocommit=True) as connection:
        return connection.execute(query, params)


def upload(client, headers, workspace, title, content):
    created = client.post(f"/api/workspaces/{workspace}/documents", headers=headers, json={"title": title, "content": content, "source": "Synthetic"})
    check_status(created, 201)
    return created.json()["id"]


def test_the_owner_exports_business_records_and_no_secrets(admin):
    client, headers, workspace, _ = admin
    kept = upload(client, headers, workspace, "Kept notes", "Synthetic notes: Alex will send the revised plan on Friday.")
    removed_text = "Synthetic removed text " + uuid4().hex
    removed = upload(client, headers, workspace, "Removed notes", removed_text + " about the workshop agenda.")
    check_status(client.delete(f"/api/workspaces/{workspace}/documents/{removed}", headers=headers), 200)
    exported = client.get(f"/api/workspaces/{workspace}/export", headers=headers)
    check_status(exported, 200)
    check("attachment" in exported.headers["content-disposition"] and exported.headers["cache-control"] == "no-store", "a private download")
    body = exported.json()
    check(body["format"] == exports.FORMAT_VERSION and body["workspace"]["id"] == workspace, "the workspace is named")
    check([d["id"] for d in body["documents"]] == [kept], "active documents only")
    check(any(t["document_id"] == removed for t in body["deletedDocuments"]), "a deleted document appears as its tombstone")
    check(removed_text not in exported.text, "deleted text never leaves")
    check(body["members"] and all(set(m) == {"email", "role", "added_at"} for m in body["members"]), "members: email and role only")
    secrets_held = [value for row in owner_sql("SELECT password_hash,mfa_secret FROM users").fetchall() for value in row if value]
    check(secrets_held and not any(value in exported.text for value in secrets_held), "no password hash or MFA secret")
    for word in ("password_hash", "mfa_secret", "recovery_code", "lease_token", "refresh_token", "idempotency_key"):
        check(word not in exported.text, f"no {word}")
    audit = [row["action"] for row in client.get(f"/api/workspaces/{workspace}/audit", headers=headers).json()]
    check("workspace.exported" in audit, "the export is audited")


def test_the_export_carries_tasks_events_actions_and_their_history(admin):
    from test_actions import approve, propose

    client, headers, workspace, _ = admin
    document = upload(client, headers, workspace, "Notes", "Synthetic notes: Alex will send the revised agenda on Monday.")
    task = client.post(
        f"/api/workspaces/{workspace}/tasks",
        headers={**headers, "idempotency-key": str(uuid4())},
        json={"request": "Prepare the follow-up draft.", "client": "Synthetic", "recipient": "alex@example.test", "account": "internal-drafts", "document_ids": [document]},
    )
    check_status(task, 202)
    action = propose(admin)
    approve(admin, action)
    body = client.get(f"/api/workspaces/{workspace}/export", headers=headers).json()
    check([t["id"] for t in body["tasks"]] == [task.json()["id"]], "the task")
    check(any(e["kind"] == "task.queued" for e in body["taskEvents"]), "its events")
    check([a["id"] for a in body["actions"]] == [action["id"]] and body["actionEvents"], "the action and its history")
    check(all(set(a) & {"approved_digest", "approved_by", "decided_by"} == set() for a in body["actions"]), "action rows are allowlisted")


def test_only_the_owner_may_export(admin):
    _, _, workspace, _ = admin
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        operator_headers = sign_in(operator, email, password)
        check_status(operator.get(f"/api/workspaces/{workspace}/export", headers=operator_headers), 403)
    with browser() as anonymous:
        check_status(anonymous.get(f"/api/workspaces/{workspace}/export"), 401)


def test_an_export_over_the_limit_is_refused_not_truncated(admin, monkeypatch):
    client, headers, workspace, _ = admin
    upload(client, headers, workspace, "Notes", "Synthetic notes about the plan. " * 60)
    # Below the setting's floor on purpose: this exercises the refusal, not a deployable value.
    monkeypatch.setattr("praxis.api.settings", SETTINGS.model_copy(update={"export_max_bytes": 1000}))
    refused = client.get(f"/api/workspaces/{workspace}/export", headers=headers)
    check_status(refused, 413)
    check("export limit" in refused.json()["detail"], "the reason is stated")
    audit = [row["action"] for row in client.get(f"/api/workspaces/{workspace}/audit", headers=headers).json()]
    check("workspace.export_refused" in audit and "workspace.exported" not in audit, "a refused export is audited as refused")


def test_retention_purges_only_old_operational_records(admin):
    client, headers, workspace, _ = admin
    owner_sql(
        "INSERT INTO alerts(workspace_id,kind,subject,notify,opened_at,last_seen_at,resolved_at) VALUES"
        "(%s,'queue_stuck','old',false,now()-interval '400 days',now()-interval '400 days',now()-interval '400 days'),"
        "(%s,'queue_stuck','recent',false,now()-interval '2 days',now()-interval '2 days',now()-interval '1 day'),"
        "(%s,'queue_stuck','open',false,now()-interval '400 days',now()-interval '400 days',NULL)",
        (workspace, workspace, workspace),
    )
    owner_sql(
        "INSERT INTO assistant_feedback(audience,knowledge_version,helpful,grounded,created_at) VALUES"
        "('public','v',true,true,now()-interval '400 days'),('public','v',true,true,now())"
    )
    with system_database() as connection:
        purged = exports.purge(connection, SETTINGS)
    check(purged["alerts"] == 1 and purged["assistant_feedback"] == 1, f"only the old rows: {purged}")
    left = {row[0] for row in owner_sql("SELECT subject FROM alerts WHERE workspace_id=%s", (workspace,)).fetchall()}
    check(left == {"recent", "open"}, "an open alert is never purged, however old")
    check(json.dumps(purged) and owner_sql("SELECT count(*) FROM assistant_feedback").fetchone()[0] == 1, "recent feedback stays")


def test_a_resolved_alert_goes_with_its_sent_notification_but_waits_for_an_unsent_one(admin):
    client, headers, workspace, _ = admin
    owner_sql("INSERT INTO telegram_chats(id,workspace_id,user_id,chat_id) SELECT gen_random_uuid(),%s,user_id,8001 FROM members WHERE workspace_id=%s AND role='owner'", (workspace, workspace))
    for subject, sent in (("sent", True), ("waiting", False)):
        owner_sql(
            "WITH a AS (INSERT INTO alerts(workspace_id,kind,subject,notify,opened_at,last_seen_at,resolved_at) "
            "VALUES(%s,'queue_stuck',%s,false,now()-interval '400 days',now()-interval '400 days',now()-interval '400 days') RETURNING id) "
            "INSERT INTO notifications(workspace_id,telegram_chat,alert_id,kind,sent_at) "
            "SELECT %s,(SELECT id FROM telegram_chats WHERE workspace_id=%s LIMIT 1),a.id,'alert',"
            "CASE WHEN %s THEN now()-interval '400 days' END FROM a",
            (workspace, subject, workspace, workspace, sent),
        )
    with system_database() as connection:
        purged = exports.purge(connection, SETTINGS)
    check(purged["alerts"] == 1, f"only the alert whose notification was delivered: {purged}")
    left = {row[0] for row in owner_sql("SELECT subject FROM alerts WHERE workspace_id=%s", (workspace,)).fetchall()}
    check(left == {"waiting"}, "the one still waiting to be sent stays")
    check(owner_sql("SELECT count(*) FROM notifications WHERE workspace_id=%s", (workspace,)).fetchone()[0] == 1, "its sent notification went with it")


def test_old_schedule_occurrences_are_purged(admin):
    from test_scheduling import make_due, run_scheduler, schedule

    made = schedule(admin).json()
    make_due(made["id"])
    run_scheduler()
    owner_sql("UPDATE schedule_occurrences SET created_at=now()-interval '400 days' WHERE schedule_id=%s", (made["id"],))
    with system_database() as connection:
        purged = exports.purge(connection, SETTINGS)
    check(purged["schedule_occurrences"] == 1, f"the old occurrence history is purged: {purged}")


def test_the_export_size_is_counted_exactly(admin, monkeypatch):
    """Review fix: the limit is compared with the exact body size (brackets and commas included)."""
    client, headers, workspace, _ = admin
    upload(client, headers, workspace, "Notes", "Synthetic notes about the plan. " * 10)

    class FixedClock:
        # A fixed export time, so every run has the same header length and the limit can be exact.
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 6, 12, 0, 0, 123456, tzinfo=tz)

    monkeypatch.setattr(exports, "datetime", FixedClock)
    with system_database() as connection:
        body = exports.workspace_export(connection, workspace, 10_000_000)
    json.loads(body)
    with system_database() as connection:
        exact = exports.workspace_export(connection, workspace, len(body))
    check(len(exact) == len(body), "an export exactly at the limit is accepted")
    with system_database() as connection:
        try:
            exports.workspace_export(connection, workspace, len(body) - 1)
        except exports.ExportTooLarge:
            pass
        else:
            raise AssertionError("an export one byte over the limit must be refused")


def test_a_second_export_at_the_same_time_is_turned_away(admin):
    client, headers, workspace, _ = admin
    check(exports.EXPORT_SLOT.acquire(blocking=False), "slot taken by another export")
    try:
        check_status(client.get(f"/api/workspaces/{workspace}/export", headers=headers), 429)
    finally:
        exports.EXPORT_SLOT.release()
    check_status(client.get(f"/api/workspaces/{workspace}/export", headers=headers), 200)


def test_an_unsent_notification_nobody_can_receive_does_not_hold_its_alert(admin):
    client, headers, workspace, _ = admin
    owner_sql(
        "INSERT INTO telegram_chats(id,workspace_id,user_id,chat_id,removed_at) SELECT gen_random_uuid(),%s,user_id,8002,now() "
        "FROM members WHERE workspace_id=%s AND role='owner'",
        (workspace, workspace),
    )
    owner_sql(
        "WITH a AS (INSERT INTO alerts(workspace_id,kind,subject,notify,opened_at,last_seen_at,resolved_at) "
        "VALUES(%s,'queue_stuck','orphan',false,now()-interval '400 days',now()-interval '400 days',now()-interval '400 days') RETURNING id) "
        "INSERT INTO notifications(workspace_id,telegram_chat,alert_id,kind) "
        "SELECT %s,(SELECT id FROM telegram_chats WHERE workspace_id=%s AND chat_id=8002 LIMIT 1),a.id,'alert' FROM a",
        (workspace, workspace, workspace),
    )
    with system_database() as connection:
        exports.purge(connection, SETTINGS)
    left = {row[0] for row in owner_sql("SELECT subject FROM alerts WHERE workspace_id=%s", (workspace,)).fetchall()}
    check("orphan" not in left, "a notification for a removed chat can never be sent, so the alert is purged")


def test_the_purge_works_in_bounded_batches(admin):
    with system_database() as connection:
        exports.purge(connection, SETTINGS)  # start from no old feedback
    owner_sql(
        "INSERT INTO assistant_feedback(audience,knowledge_version,helpful,grounded,created_at) "
        "SELECT 'public','v',true,true,now()-interval '400 days' FROM generate_series(1,7)"
    )
    with system_database() as connection:
        first = exports.purge(connection, SETTINGS, batch=2, max_batches=2)
    check(first["assistant_feedback"] == 4, f"two batches of two: {first}")
    with system_database() as connection:
        rest = exports.purge(connection, SETTINGS, batch=2, max_batches=10)
    check(rest["assistant_feedback"] == 3, f"the rest on the next pass: {rest}")
