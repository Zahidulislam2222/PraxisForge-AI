"""Phase 2: roles, invitations, revocation, administrator MFA and enforced workspace isolation."""

import base64
import os
import secrets
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from helpers import check, check_status
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from praxis import mfa
from praxis.db import database, system_database
from praxis.security import payload_hash
from praxis.settings import get_bootstrap_settings, get_migration_settings, get_settings

SETTINGS = get_settings()
ORIGIN = {"origin": SETTINGS.origin}


def new_password() -> str:
    return secrets.token_urlsafe(18)


@contextmanager
def browser():
    """A separate cookie jar: one signed-in person."""
    from praxis.api import app

    with TestClient(app, base_url=SETTINGS.origin) as instance:
        yield instance


def sign_in(client, email, password):
    response = client.post("/api/login", headers=ORIGIN, json={"email": email, "password": password})
    check_status(response, 200)
    return {**ORIGIN, "x-csrf-token": response.json()["csrf"]}


def enable_mfa(client, headers) -> str:
    secret = client.post("/api/mfa/enroll", headers=headers, json={}).json()["secret"]
    code = mfa.code_at(secret, mfa.current_step())
    confirmed = client.post("/api/mfa/confirm", headers=headers, json={"code": code})
    check_status(confirmed, 200)
    return secret


def invite_and_join(admin, role, email=None):
    client, headers, workspace, _ = admin
    email = email or f"{role}-{uuid4().hex[:8]}@example.test"
    created = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": email, "role": role})
    check_status(created, 201)
    password = new_password()
    with browser() as other:
        joined = other.post("/api/invitations/accept", headers=ORIGIN, json={"token": created.json()["token"], "email": email, "password": password})
        check_status(joined, 200)
    return email, password


def add_document(client, headers, workspace):
    return client.post(
        f"/api/workspaces/{workspace}/documents",
        headers=headers,
        json={"title": "Notes", "content": "Synthetic meeting notes about a revised proposal for the client.", "source": "Synthetic"},
    )


def test_row_policies_hide_other_workspaces_from_the_runtime_role(admin):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Second client"}).json()["id"]
    check_status(add_document(client, headers, first), 201)
    check_status(add_document(client, headers, second), 201)
    with system_database() as connection:
        owner_id = connection.execute("SELECT user_id FROM members WHERE workspace_id=%s", (first,)).fetchone()["user_id"]
    with database() as connection:
        check(connection.execute("SELECT count(*) AS n FROM documents").fetchone()["n"] == 0, "no scope: no workspace rows at all")
        connection.execute("SELECT set_config('app.workspace_id', %s, true)", (first,))
        # Migration 0006: documents also need a member's role, so a workspace scope alone reads nothing.
        check(connection.execute("SELECT count(*) AS n FROM documents").fetchone()["n"] == 0, "workspace without a member role: no documents")
        connection.execute("SELECT set_config('app.user_id', %s, true)", (str(owner_id),))
        rows = connection.execute("SELECT DISTINCT workspace_id FROM documents").fetchall()
        check([str(r["workspace_id"]) for r in rows] == [first], "scoped to one workspace: only its rows, even without a WHERE clause")
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute(
                "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash) VALUES(%s,%s,'x','y','z',1,'h')", (uuid4(), second)
            )
    with system_database() as connection:
        check(connection.execute("SELECT count(DISTINCT workspace_id) AS n FROM documents").fetchone()["n"] == 2, "system scope sees both")


def test_members_of_one_workspace_cannot_reach_another(admin):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Second client"}).json()["id"]
    foreign = add_document(client, headers, second).json()["id"]
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        own = sign_in(operator, email, password)
        for path in [f"/api/workspaces/{second}/documents", f"/api/workspaces/{second}/tasks", f"/api/workspaces/{second}/memory"]:
            check_status(operator.get(path), 404)
        check_status(add_document(operator, own, second), 404)
        # Identifier swapping: a foreign document ID under the caller's own workspace.
        check_status(operator.delete(f"/api/workspaces/{first}/documents/{foreign}", headers=own), 404)
        check_status(operator.post(f"/api/workspaces/{second}/assistant/ask", headers=own, json={"question": "Why is my task blocked?"}), 404)
        listed = [w["id"] for w in operator.get("/api/session").json()["workspaces"]]
        check(listed == [first], "the session lists only the caller's workspaces")


def test_role_matrix(admin):
    client, headers, workspace, _ = admin
    auditor_email, auditor_password = invite_and_join(admin, "auditor")
    operator_email, operator_password = invite_and_join(admin, "operator")
    with browser() as auditor:
        read_only = sign_in(auditor, auditor_email, auditor_password)
        check_status(auditor.get(f"/api/workspaces/{workspace}/documents"), 200)
        check_status(auditor.get(f"/api/workspaces/{workspace}/audit"), 200)
        check_status(add_document(auditor, read_only, workspace), 403)
        check_status(auditor.get(f"/api/workspaces/{workspace}/members"), 403)
    with browser() as operator:
        edit = sign_in(operator, operator_email, operator_password)
        check_status(add_document(operator, edit, workspace), 201)
        check_status(operator.get(f"/api/workspaces/{workspace}/members"), 403)
        check_status(operator.post("/api/workspaces", headers=edit, json={"name": "Not allowed"}), 403)


def test_owner_must_turn_on_mfa_before_managing_members(client):
    bootstrap = get_bootstrap_settings()
    headers = sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
    workspace = client.get("/api/session").json()["workspaces"][0]["id"]
    blocked = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "x@example.test", "role": "operator"})
    check_status(blocked, 403)
    check(client.get("/api/mfa").json() == {"enabled": False, "required": True}, "status reports the requirement")


def test_invitations_are_single_use_bound_to_email_and_revocable(admin):
    client, headers, workspace, _ = admin
    created = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "new@example.test", "role": "approver"}).json()
    with browser() as other:
        wrong_email = other.post(
            "/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": "else@example.test", "password": new_password()}
        )
        check_status(wrong_email, 404)
        short = other.post(
            "/api/invitations/accept",
            headers=ORIGIN,
            json={"token": created["token"], "email": "new@example.test", "password": new_password()[: SETTINGS.password_min_chars - 1]},
        )
        check_status(short, 422)
        good = other.post(
            "/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": "new@example.test", "password": new_password()}
        )
        check_status(good, 200)
        again = other.post(
            "/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": "new@example.test", "password": new_password()}
        )
        check_status(again, 404)
    revoked = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "gone@example.test", "role": "auditor"}).json()
    check_status(client.delete(f"/api/workspaces/{workspace}/invitations/{revoked['id']}", headers=headers), 200)
    with browser() as other:
        late = other.post(
            "/api/invitations/accept", headers=ORIGIN, json={"token": revoked["token"], "email": "gone@example.test", "password": new_password()}
        )
        check_status(late, 404)
    with system_database() as connection:
        stored = connection.execute("SELECT token_hash FROM invitations WHERE id=%s", (created["id"],)).fetchone()["token_hash"]
    check(created["token"] not in stored, "only a hash of the token is stored")
    actions = [row["action"] for row in client.get(f"/api/workspaces/{workspace}/audit").json()]
    check({"invitation.created", "invitation.accepted", "invitation.revoked"} <= set(actions), "access changes are audited")


def test_expired_invitation_is_refused(admin):
    client, headers, workspace, _ = admin
    created = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "late@example.test", "role": "operator"}).json()
    with system_database() as connection:
        connection.execute("UPDATE invitations SET expires_at=now()-interval '1 minute' WHERE id=%s", (created["id"],))
    with browser() as other:
        response = other.post(
            "/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": "late@example.test", "password": new_password()}
        )
        check_status(response, 404)


def test_removal_and_downgrade_take_effect_on_the_next_request(admin):
    client, headers, workspace, _ = admin
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        own = sign_in(operator, email, password)
        member_id = operator.get("/api/session").json()["user_id"]
        check_status(add_document(operator, own, workspace), 201)
        check_status(client.patch(f"/api/workspaces/{workspace}/members/{member_id}", headers=headers, json={"role": "auditor"}), 200)
        check_status(add_document(operator, own, workspace), 403)
        check_status(client.delete(f"/api/workspaces/{workspace}/members/{member_id}", headers=headers), 200)
        check_status(operator.get(f"/api/workspaces/{workspace}/documents"), 404)


def test_owners_cannot_lock_themselves_out(admin):
    client, headers, workspace, _ = admin
    me = client.get("/api/session").json()["user_id"]
    check_status(client.patch(f"/api/workspaces/{workspace}/members/{me}", headers=headers, json={"role": "auditor"}), 409)
    check_status(client.delete(f"/api/workspaces/{workspace}/members/{me}", headers=headers), 409)


def test_approver_decides_but_operator_cannot(admin, monkeypatch):
    from test_workflow import proposal

    client, headers, workspace, _ = admin
    owner_fixture = (client, f"/api/workspaces/{workspace}", headers)
    task_id, fingerprint = proposal(owner_fixture, monkeypatch)
    operator_email, operator_password = invite_and_join(admin, "operator")
    approver_email, approver_password = invite_and_join(admin, "approver")
    decision = {"decision": "approve", "payload_hash": fingerprint}
    with browser() as operator:
        own = sign_in(operator, operator_email, operator_password)
        check_status(operator.post(f"/api/workspaces/{workspace}/tasks/{task_id}/decision", headers=own, json=decision), 403)
    with browser() as approver:
        own = sign_in(approver, approver_email, approver_password)
        check_status(approver.post(f"/api/workspaces/{workspace}/tasks/{task_id}/decision", headers=own, json=decision), 200)
        approver_id = approver.get("/api/session").json()["user_id"]
    with system_database() as connection:
        row = connection.execute("SELECT actor_id,payload FROM approvals WHERE task_id=%s", (task_id,)).fetchone()
    check(str(row["actor_id"]) == approver_id, "the decider is recorded")
    check(row["payload"]["actor_id"] != approver_id, "the envelope stays bound to the requester")


def test_mfa_login_requires_a_fresh_code_or_a_single_use_recovery_code(admin):
    client, headers, _, secret = admin
    bootstrap = get_bootstrap_settings()
    with browser() as fresh:
        first = fresh.post(
            "/api/login", headers=ORIGIN, json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()}
        )
        check(first.json() == {"status": "mfa_required"}, "password alone does not start a session")
        check_status(fresh.get("/api/session"), 401)
        check_status(fresh.post("/api/login/mfa", headers=ORIGIN, json={"code": "000000"}), 401)
        code = mfa.code_at(secret, mfa.current_step() + 1)
        check_status(fresh.post("/api/login/mfa", headers=ORIGIN, json={"code": code}), 200)
        check_status(fresh.get("/api/session"), 200)
    with browser() as replay:
        replay.post("/api/login", headers=ORIGIN, json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()})
        check_status(replay.post("/api/login/mfa", headers=ORIGIN, json={"code": code}), 401)


def test_recovery_codes_work_once_and_attempts_are_bounded(client):
    bootstrap = get_bootstrap_settings()
    headers = sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
    secret = client.post("/api/mfa/enroll", headers=headers, json={}).json()["secret"]
    codes = client.post("/api/mfa/confirm", headers=headers, json={"code": mfa.code_at(secret, mfa.current_step())}).json()["recovery_codes"]
    check_status(client.get("/api/session"), 200)
    login = {"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()}
    with browser() as one:
        one.post("/api/login", headers=ORIGIN, json=login)
        check_status(one.post("/api/login/mfa", headers=ORIGIN, json={"code": codes[0]}), 200)
    with browser() as two:
        two.post("/api/login", headers=ORIGIN, json=login)
        check_status(two.post("/api/login/mfa", headers=ORIGIN, json={"code": codes[0]}), 401)
    with browser() as three:
        three.post("/api/login", headers=ORIGIN, json=login)
        for _ in range(SETTINGS.mfa_max_attempts):
            three.post("/api/login/mfa", headers=ORIGIN, json={"code": "999999"})
        # Refused by the per-sign-in bound (410) or, first, by the per-account bound (429).
        bounded = three.post("/api/login/mfa", headers=ORIGIN, json={"code": codes[1]})
        check(bounded.status_code in {410, 429}, f"a valid code is refused once attempts are spent: {bounded.status_code}")


def test_enabling_mfa_ends_other_sessions(client):
    bootstrap = get_bootstrap_settings()
    with browser() as older:
        sign_in(older, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
        headers = sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
        enable_mfa(client, headers)
        check_status(older.get("/api/session"), 401)
        check_status(client.get("/api/session"), 200)


def test_mfa_secret_is_stored_encrypted(admin):
    _, _, _, secret = admin
    with system_database() as connection:
        stored = connection.execute("SELECT mfa_secret FROM users WHERE is_admin").fetchone()["mfa_secret"]
    check(secret not in stored and mfa.decrypt(stored, SETTINGS.mfa_keys()) == secret, "sealed at rest")


def test_signed_in_assistant_limits_are_per_user(admin, monkeypatch):
    from praxis import api

    client, headers, workspace, _ = admin
    email, password = invite_and_join(admin, "operator")
    monkeypatch.setattr(api.settings, "assistant_rate_per_minute", 2)
    ask = {"question": "Why is my task blocked?"}
    path = f"/api/workspaces/{workspace}/assistant/ask"
    statuses = [client.post(path, headers=headers, json=ask).status_code for _ in range(3)]
    check(statuses == [200, 200, 429], f"owner limited after their own quota: {statuses}")
    with browser() as operator:
        own = sign_in(operator, email, password)
        check_status(operator.post(path, headers=own, json=ask), 200)
        answer = operator.post(path, headers=own, json={"question": "How do I restart and recover the service runbook?"}).json()
    check(all(c["id"] != "recovery-runbook" for c in answer["citations"]), "only the platform administrator sees runbook entries")


def test_row_policies_cover_events_audit_and_invitations(admin, monkeypatch):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Second client"}).json()["id"]
    for workspace in (first, second):
        client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": f"x-{workspace[:8]}@example.test", "role": "auditor"})
    from test_workflow import proposal

    proposal((client, f"/api/workspaces/{second}", headers), monkeypatch)
    with database() as connection:
        for table in ["events", "audit_log", "invitations", "tasks", "approvals"]:
            count = connection.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))).fetchone()["n"]
            check(count == 0, f"no scope: {table} hides every row")
        connection.execute("SELECT set_config('app.workspace_id', %s, true)", (first,))
        check(connection.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 0, "events of another workspace's tasks stay hidden")
        seen = {str(r["workspace_id"]) for r in connection.execute("SELECT workspace_id FROM invitations UNION SELECT workspace_id FROM audit_log")}
        check(seen == {first}, f"scoped reads return only the scoped workspace: {seen}")


def test_membership_writes_stay_inside_the_scoped_workspace(admin):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Second client"}).json()["id"]
    me = client.get("/api/session").json()["user_id"]
    with database() as connection:
        connection.execute("SELECT set_config('app.user_id', %s, true)", (me,))
        connection.execute("SELECT set_config('app.workspace_id', %s, true)", (second,))
        visible = connection.execute("SELECT count(*) AS n FROM members WHERE user_id=%s", (me,)).fetchone()["n"]
        check(visible == 2, "the caller can read their own memberships everywhere")
        deleted = connection.execute("DELETE FROM members WHERE user_id=%s RETURNING workspace_id", (me,)).fetchall()
        check([str(r["workspace_id"]) for r in deleted] == [second], "a delete reaches only the scoped workspace")
        renamed = connection.execute("UPDATE workspaces SET name='x' RETURNING id").fetchall()
        check([str(r["id"]) for r in renamed] == [second], "workspace updates reach only the scoped workspace")
        connection.rollback()


def test_a_removed_owner_cannot_finish_a_management_action(admin):
    from praxis import api

    _, _, workspace, _ = admin
    with system_database() as connection:
        with pytest.raises(HTTPException) as refused:
            api.lock_owners(connection, workspace, uuid4())
    check(refused.value.status_code == 403, "an owner no longer in the locked owner list is refused")


def test_listing_members_needs_two_step_sign_in(client):
    bootstrap = get_bootstrap_settings()
    sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
    workspace = client.get("/api/session").json()["workspaces"][0]["id"]
    check_status(client.get(f"/api/workspaces/{workspace}/members"), 403)


def test_code_guessing_is_limited_per_account_across_sign_ins(admin):
    bootstrap = get_bootstrap_settings()
    login = {"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()}
    statuses = []
    for _ in range(SETTINGS.mfa_max_attempts + 1):
        with browser() as attempt:
            attempt.post("/api/login", headers=ORIGIN, json=login)
            statuses.append(attempt.post("/api/login/mfa", headers=ORIGIN, json={"code": "999999"}).status_code)
    check(statuses[-1] == 429, f"a fresh pending sign-in does not reset the account's failure count: {statuses}")


def test_digit_only_recovery_codes_still_work(admin):
    _, _, _, _ = admin
    code = "".join(secrets.choice("0123456789") for _ in range(mfa.RECOVERY_CODE_BYTES * 2))
    with system_database() as connection:
        connection.execute("INSERT INTO recovery_codes(user_id,code_hash) SELECT id,%s FROM users WHERE is_admin", (mfa.code_hash(code),))
    bootstrap = get_bootstrap_settings()
    with browser() as fresh:
        fresh.post("/api/login", headers=ORIGIN, json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()})
        check_status(fresh.post("/api/login/mfa", headers=ORIGIN, json={"code": code}), 200)


def wait_for_lock_wait(timeout=5.0):
    """Until some backend is blocked on a lock (the request under test)."""
    url = get_migration_settings().migration_database_url.get_secret_value()
    deadline = time.monotonic() + timeout
    with psycopg.connect(url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            if watcher.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock'").fetchone()[0]:
                return
            time.sleep(0.05)
    raise TimeoutError("request never blocked")


def run_blocked(call):
    result = {}
    worker = threading.Thread(target=lambda: result.update(response=call()))
    worker.start()
    wait_for_lock_wait()
    return worker, result


def test_concurrent_invitation_creation_answers_409(admin):
    client, headers, workspace, _ = admin
    me = client.get("/api/session").json()["user_id"]
    with system_database() as competitor:
        competitor.execute(
            "INSERT INTO invitations(id,workspace_id,email,role,token_hash,invited_by,expires_at) VALUES(%s,%s,'race@example.test','auditor',%s,%s,now()+interval '1 hour')",
            (uuid4(), workspace, secrets.token_hex(16), me),
        )
        worker, result = run_blocked(
            lambda: client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "race@example.test", "role": "auditor"})
        )
        competitor.commit()
    worker.join(10)
    check_status(result["response"], 409)


def test_concurrent_account_creation_answers_409(admin):
    client, headers, workspace, _ = admin
    created = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "twin@example.test", "role": "operator"}).json()
    with system_database() as competitor:
        competitor.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,'twin@example.test','x')", (uuid4(),))
        with browser() as other:
            worker, result = run_blocked(
                lambda: other.post(
                    "/api/invitations/accept",
                    headers=ORIGIN,
                    json={"token": created["token"], "email": "twin@example.test", "password": new_password()},
                )
            )
            competitor.commit()
            worker.join(10)
    check_status(result["response"], 409)


def test_existing_account_accepts_with_its_own_password(admin):
    client, headers, workspace, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Second client"}).json()["id"]
    email, password = invite_and_join(admin, "operator")
    created = client.post(f"/api/workspaces/{second}/invitations", headers=headers, json={"email": email, "role": "auditor"}).json()
    with browser() as other:
        wrong = other.post("/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": email, "password": new_password()})
        check_status(wrong, 401)
        right = other.post("/api/invitations/accept", headers=ORIGIN, json={"token": created["token"], "email": email, "password": password})
        check_status(right, 200)
        own = sign_in(other, email, password)
        roles = {w["id"]: w["role"] for w in other.get("/api/session").json()["workspaces"]}
    check(roles == {workspace: "operator", second: "auditor"}, f"one account, a role per workspace: {roles}")
    check(own["x-csrf-token"], "signed in")


def test_invitation_acceptance_is_rate_limited(admin):
    with browser() as other:
        statuses = [
            other.post(
                "/api/invitations/accept", headers=ORIGIN, json={"token": "x" * 32, "email": "nobody@example.test", "password": new_password()}
            ).status_code
            for _ in range(SETTINGS.login_max_attempts + 1)
        ]
    check(statuses[:-1] == [404] * SETTINGS.login_max_attempts and statuses[-1] == 429, f"bounded guessing: {statuses}")


def test_auditors_and_approvers_cannot_change_work(admin, monkeypatch):
    from test_workflow import proposal

    client, headers, workspace, _ = admin
    task_id, fingerprint = proposal((client, f"/api/workspaces/{workspace}", headers), monkeypatch)
    document = add_document(client, headers, workspace).json()["id"]
    auditor_email, auditor_password = invite_and_join(admin, "auditor")
    approver_email, approver_password = invite_and_join(admin, "approver")
    decision = {"decision": "approve", "payload_hash": fingerprint}
    with browser() as auditor:
        own = sign_in(auditor, auditor_email, auditor_password)
        check_status(auditor.post(f"/api/workspaces/{workspace}/tasks/{task_id}/decision", headers=own, json=decision), 403)
        check_status(auditor.post(f"/api/workspaces/{workspace}/tasks/{task_id}/cancel", headers=own, json={}), 403)
        check_status(auditor.delete(f"/api/workspaces/{workspace}/documents/{document}", headers=own), 403)
    with browser() as approver:
        own = sign_in(approver, approver_email, approver_password)
        check_status(approver.post(f"/api/workspaces/{workspace}/tasks/{task_id}/cancel", headers=own, json={}), 403)
        check_status(add_document(approver, own, workspace), 403)
        # Identifier swapping: a real task ID under a workspace the approver does not belong to.
        other_space = client.post("/api/workspaces", headers=headers, json={"name": "Elsewhere"}).json()["id"]
        check_status(approver.post(f"/api/workspaces/{other_space}/tasks/{task_id}/decision", headers=own, json=decision), 404)
        check_status(approver.get(f"/api/workspaces/{other_space}/tasks/{task_id}"), 404)


def test_approver_cannot_approve_an_expired_proposal(admin, monkeypatch):
    from test_workflow import proposal

    client, headers, workspace, _ = admin
    task_id, fingerprint = proposal((client, f"/api/workspaces/{workspace}", headers), monkeypatch)
    approver_email, approver_password = invite_and_join(admin, "approver")
    # Move the expiry into the past consistently (column, envelope and hash), so only the
    # expiry check itself can refuse the decision.
    with system_database() as connection:
        row = connection.execute(
            "UPDATE approvals SET expires_at=now()-interval '1 minute' WHERE task_id=%s RETURNING expires_at,payload", (task_id,)
        ).fetchone()
        envelope = {**row["payload"], "expires_at": row["expires_at"].isoformat()}
        fingerprint = payload_hash(envelope)
        connection.execute("UPDATE approvals SET payload=%s,payload_hash=%s WHERE task_id=%s", (Jsonb(envelope), fingerprint, task_id))
    with browser() as approver:
        own = sign_in(approver, approver_email, approver_password)
        response = approver.post(
            f"/api/workspaces/{workspace}/tasks/{task_id}/decision", headers=own, json={"decision": "approve", "payload_hash": fingerprint}
        )
    check_status(response, 409)
    check("expired" in response.json()["detail"], "refused because it expired")


def test_non_ascii_emails_are_refused(admin):
    client, headers, workspace, _ = admin
    response = client.post(f"/api/workspaces/{workspace}/invitations", headers=headers, json={"email": "\u0130nfo@example.test", "role": "auditor"})
    check_status(response, 422)


def test_mfa_key_rotation_keeps_authenticators_working(admin, monkeypatch):
    from praxis import api

    _, _, _, secret = admin
    old = api.settings.mfa_key.get_secret_value()
    new = base64.urlsafe_b64encode(os.urandom(32)).decode()
    monkeypatch.setattr(api.settings, "mfa_key", type(api.settings.mfa_key)(new))
    monkeypatch.setattr(api.settings, "mfa_previous_key", type(api.settings.mfa_key)(old))
    bootstrap = get_bootstrap_settings()
    with browser() as fresh:
        fresh.post("/api/login", headers=ORIGIN, json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()})
        check_status(fresh.post("/api/login/mfa", headers=ORIGIN, json={"code": mfa.code_at(secret, mfa.current_step() + 1)}), 200)
    with system_database() as connection:
        stored = connection.execute("SELECT mfa_secret FROM users WHERE is_admin").fetchone()["mfa_secret"]
    check(stored.startswith(mfa.key_id(new) + "."), "re-sealed under the current key at first use")
    monkeypatch.setattr(api.settings, "mfa_previous_key", type(api.settings.mfa_key)(""))
    monkeypatch.setattr(api.settings, "mfa_key", type(api.settings.mfa_key)(base64.urlsafe_b64encode(os.urandom(32)).decode()))
    with browser() as lost:
        lost.post("/api/login", headers=ORIGIN, json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()})
        check_status(lost.post("/api/login/mfa", headers=ORIGIN, json={"code": mfa.code_at(secret, mfa.current_step() + 1)}), 503)
