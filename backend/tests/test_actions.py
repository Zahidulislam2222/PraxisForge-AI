"""Phase 5: exact approvals and safe external action execution (memory/phase5-acceptance.md B1-B12).

Real PostgreSQL with three logins (schema owner, runtime, executor); the provider is the
self-hosted simulator, called in-process. Synthetic data and example.test addresses only.
"""

import ipaddress
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from conftest import executor_url
from fastapi.testclient import TestClient
from helpers import check, check_status
from psycopg import errors, sql
from test_identity import browser, invite_and_join, sign_in

from praxis import actions, egress
from praxis import simulator as simulator_module
from praxis.db import system_database
from praxis.executor import Executor, executor_database
from praxis.settings import ExecutorSettings, SimulatorSettings, get_executor_settings, get_migration_settings, get_settings
from praxis.simulator import create_app

SETTINGS = get_settings()
# Generated per run: the simulator and the executor under test share it, nothing else sees it.
TOKEN = secrets.token_urlsafe(32)
SIMULATOR = "http://simulator:8090"
# Phase 6 executor settings from the public example (connectors off): Phase 5 tests leave them as they are.
PHASE6 = get_executor_settings().model_dump(
    include={
        "connectors_enabled", "connectors_file", "google_client_id", "google_client_secret", "google_redirect_uri",
        "google_endpoints", "token_key", "token_key_id", "gmail_test_subject", "gmail_allowed_recipients",
        "gmail_sync_seconds", "gmail_sync_batch", "drive_folder_id", "telegram_bot_token", "telegram_api_base",
        "telegram_poll_seconds", "telegram_poll_timeout_seconds", "notification_attempts",
        "token_previous_keys", "google_allowed_accounts", "gmail_list_max", "telegram_updates_per_poll",
        "notification_backoff_seconds", "alerts_file", "alert_heartbeat_stale_seconds", "alert_check_seconds",
    }
)
PRIVATE_ADDRESS = ["10.200.20.5"]


class ExplicitExecutorSettings(ExecutorSettings):
    """Executor settings from the given values only: pydantic-settings would otherwise merge the
    environment's connection map into the one a test passes (dict values are deep-merged)."""

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):
        return (init_settings,)


def resolve_private(_host, _port):
    return PRIVATE_ADDRESS


def owner_connection():
    return psycopg.connect(get_migration_settings().migration_database_url.get_secret_value(), autocommit=True)


# -- B1 canonical manifest ----------------------------------------------------------------------


def test_the_digest_ignores_key_order_and_unicode_form_but_not_content():
    one = {"b": "café", "a": {"y": 1, "x": [1, 2]}}
    two = {"a": {"x": [1, 2], "y": 1}, "b": "café"}
    check(actions.digest(one) == actions.digest(two), "same content, other key order and Unicode form, gives one digest")
    check(actions.digest(one) != actions.digest({**one, "b": "cafe"}), "a changed field gives another digest")
    check(actions.canonical(one) == b'{"a":{"x":[1,2],"y":1},"b":"caf\xc3\xa9"}', "canonical bytes are sorted, compact, NFC UTF-8")
    with pytest.raises(actions.PolicyError):
        actions.digest({"amount": 1.5})


def build(**changes):
    values = {
        "workspace_id": str(uuid4()),
        "proposed_by": str(uuid4()),
        "operation": "send_message",
        "connection": "simulator-mail",
        "target": "alex@example.test",
        "fields": {"subject": "Workshop", "body": "Draft agenda attached."},
        "evidence": {str(uuid4()): "a" * 64},
    }
    values.update(changes)
    return actions.build_manifest(actions.load_policies(SETTINGS.action_policies_file), **values)


@pytest.mark.parametrize(
    "changes",
    [
        {"operation": "delete_everything"},
        {"connection": "simulator-crm"},
        {"target": "alex@example.com"},
        {"target": "alex@example.test\nbcc@example.com"},
        {"fields": {"subject": "Workshop"}},
        {"fields": {"subject": "Workshop", "body": "x", "cc": "y"}},
        {"fields": {"subject": " ", "body": "Draft"}},
        {"evidence": {}},
    ],
)
def test_proposals_outside_their_policy_are_refused(changes):
    with pytest.raises(actions.PolicyError):
        build(**changes)


def test_every_material_detail_is_inside_the_digest():
    fixed = {"workspace_id": str(uuid4()), "proposed_by": str(uuid4()), "evidence": {str(uuid4()): "a" * 64}}
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    base, _ = build(**fixed, now=now)
    for changes in (
        {"target": "sam@example.test"},
        {"fields": {"subject": "Workshop", "body": "Different body."}},
        {"operation": "update_crm_record", "connection": "simulator-crm", "target": "crm:deal/D-1", "fields": {"stage": "won", "next_step": "Send"}},
        {"evidence": {str(uuid4()): "b" * 64}},
    ):
        other, _ = build(**{**fixed, **changes}, now=now)
        check(actions.digest(other) != actions.digest(base), "changed " + ",".join(changes) + " must change the digest")
    policies = actions.load_policies(SETTINGS.action_policies_file)
    check(actions.policy_current(policies, base), "made under the current policy")
    policies["operations"]["send_message"]["policyVersion"] = "2"
    check(not actions.policy_current(policies, base), "a new policy version invalidates the manifest")


# -- B8 egress ----------------------------------------------------------------------------------

ALLOW = {"mail": SIMULATOR, "public": "https://provider.example"}


@pytest.mark.parametrize(
    ("base", "answers"),
    [
        ("https://provider.example", ["127.0.0.1"]),
        ("https://provider.example", ["::1"]),
        ("https://provider.example", ["169.254.169.254"]),
        ("https://provider.example", ["169.254.10.1"]),
        ("https://provider.example", ["fe80::1"]),
        ("https://provider.example", ["fd12:3456::1"]),
        ("https://provider.example", ["10.0.0.8"]),
        ("https://provider.example", ["192.168.1.2"]),
        ("https://provider.example", ["::ffff:127.0.0.1"]),
        ("https://provider.example", [str(ipaddress.IPv4Address(0))]),
        ("https://provider.example", ["93.184.216.34", "10.0.0.8"]),
        (SIMULATOR, ["127.0.0.1"]),
        (SIMULATOR, ["169.254.169.254"]),
        ("https://other.example", ["93.184.216.34"]),
    ],
)
def test_egress_refuses_internal_and_unlisted_destinations(base, answers):
    with pytest.raises(egress.EgressRefused):
        egress.destination(base, "/v1/actions", ALLOW, ["simulator"], lambda _h, _p: answers)


def test_egress_pins_the_resolved_address_and_keeps_the_host_name():
    calls = []

    def resolver(host, port):
        calls.append((host, port))
        return ["93.184.216.34"]

    target = egress.destination("https://provider.example", "/v1/actions", ALLOW, ["simulator"], resolver)
    check(target.url == "https://93.184.216.34:443/v1/actions" and target.host == "provider.example", "request goes to the pinned address")
    check(calls == [("provider.example", 443)], "resolved exactly once")
    private = egress.destination(SIMULATOR, "/v1/actions/act-1", ALLOW, ["simulator"], resolve_private)
    check(private.url == "http://10.200.20.5:8090/v1/actions/act-1", "only the named private host may use the actions network")
    for path in ("//evil.example/x", "/v1/../admin", "/v1@evil"):
        with pytest.raises(egress.EgressRefused):
            egress.destination(SIMULATOR, path, ALLOW, ["simulator"], resolve_private)


def test_executor_settings_refuse_unsafe_destinations():
    common = dict(
        **PHASE6,
        executor_database_url="postgresql://x:y@db/praxis_qa",
        db_statement_timeout_ms=1000,
        db_lock_timeout_ms=1000,
        db_connect_timeout_seconds=5,
        executor_id="executor-test",
        executor_paused=False,
        executor_poll_seconds=1,
        executor_lease_seconds=60,
        executor_provider_timeout_seconds=10,
        executor_reconcile_attempts=3,
        executor_reconcile_seconds=30,
        executor_private_hosts=["simulator"],
        connector_token=TOKEN,
        action_policies_file=SETTINGS.action_policies_file,
    )
    for connections in ({"mail": "http://provider.example"}, {"mail": "https://u:p@provider.example"}, {"mail": "ftp://simulator"}):
        with pytest.raises(ValueError):
            ExplicitExecutorSettings(**{**common, "executor_connections": connections})
    with pytest.raises(ValueError):
        ExplicitExecutorSettings(**{**common, "executor_lease_seconds": 15, "executor_connections": {"mail": SIMULATOR}})


# -- fixtures for the API, the database and the executor ----------------------------------------


class Wire:
    """The executor's HTTP client, wired to the in-process simulator. A call slower than the
    executor's timeout raises ReadTimeout after the simulator has acted, like a lost reply."""

    def __init__(self, simulator: TestClient) -> None:
        self.simulator = simulator
        self.calls: list[tuple[str, str]] = []
        self.down = False
        # Answers to return instead of the simulator's, in order; None lets that call through.
        self.canned: list[httpx.Response | None] = []
        self.headers: list[dict[str, str]] = []

    def request(self, method, url, headers=None, timeout=None, follow_redirects=None, extensions=None, content=None):
        check(follow_redirects is False, "the executor never follows redirects")
        parts = urlsplit(url)
        check(parts.hostname == PRIVATE_ADDRESS[0], "the executor calls the pinned address")
        check(headers["host"] == "simulator", "the Host header keeps the allowlisted name")
        self.calls.append((method, parts.path))
        self.headers.append(dict(headers))
        if self.down:
            raise httpx.ConnectError("simulator unreachable")
        if self.canned:
            answer = self.canned.pop(0)
            if answer is not None:
                return answer
        started = time.monotonic()
        response = self.simulator.request(method, parts.path, headers=headers, content=content)
        # The executor gives each phase a share of its deadline (httpx.Timeout).
        if time.monotonic() - started > (timeout.read if isinstance(timeout, httpx.Timeout) else timeout):
            raise httpx.ReadTimeout("no reply in time")
        return response

    @contextmanager
    def stream(self, method, url, **kwargs):
        yield self.request(method, url, **kwargs)


@pytest.fixture
def provider(tmp_path):
    settings = SimulatorSettings(
        connector_token=TOKEN,
        simulator_journal=tmp_path / "journal.jsonl",
        simulator_hang_seconds=0.8,
        simulator_slow_seconds=0.05,
        simulator_host="127.0.0.1",
        simulator_port=8090,
    )
    with TestClient(create_app(settings)) as simulator:
        yield simulator, settings


def executor_settings(**changes) -> ExecutorSettings:
    migration = get_migration_settings()
    values = dict(
        **PHASE6,
        executor_database_url=executor_url(SETTINGS.database_url.get_secret_value(), migration.db_executor_role),
        db_statement_timeout_ms=SETTINGS.db_statement_timeout_ms,
        db_lock_timeout_ms=SETTINGS.db_lock_timeout_ms,
        db_connect_timeout_seconds=SETTINGS.db_connect_timeout_seconds,
        executor_id="executor-test",
        executor_paused=False,
        executor_poll_seconds=0.2,
        executor_lease_seconds=10,
        executor_provider_timeout_seconds=0.5,
        executor_reconcile_attempts=2,
        executor_reconcile_seconds=1,
        executor_connections={"simulator-mail": SIMULATOR, "simulator-crm": SIMULATOR},
        executor_private_hosts=["simulator"],
        connector_token=TOKEN,
        action_policies_file=SETTINGS.action_policies_file,
    )
    values.update(changes)
    return ExplicitExecutorSettings(**values)


@pytest.fixture(autouse=True)
def settle_leftovers(request):
    """Tests share one database: work a test leaves in flight (a claim, an approval) must not be
    picked up by the executor in a later test. Settled through the executor's own transitions."""
    yield
    if not {"admin", "owner"} & set(request.fixturenames):
        return  # a unit test: no database work, and the executor login may not exist yet
    with executor_database(executor_settings()) as connection:
        connection.execute("UPDATE actions SET state='failed',reason='Test cleanup' WHERE state IN ('executing','outcome_unknown')")
        connection.execute("UPDATE actions SET state='expired',reason='Test cleanup' WHERE state='approved'")
        connection.execute("UPDATE action_executions SET next_check_at=NULL WHERE action_id IN (SELECT id FROM actions WHERE state='accepted')")


@pytest.fixture
def runner(admin, provider):
    simulator, _ = provider
    wire = Wire(simulator)
    return Executor(executor_settings(), wire, resolve=resolve_private), wire, simulator


def evidence(client, headers, workspace) -> str:
    created = client.post(
        f"/api/workspaces/{workspace}/documents",
        headers=headers,
        json={"title": "Notes " + uuid4().hex[:6], "content": "Synthetic notes: Alex will send the revised agenda.", "source": "Synthetic"},
    )
    check_status(created, 201)
    return created.json()["id"]


def propose(admin, target="alex@example.test", **changes):
    client, headers, workspace, _ = admin
    body = {
        "operation": "send_message",
        "connection": "simulator-mail",
        "target": target,
        "fields": {"subject": "Revised agenda", "body": "Here is the revised agenda for Friday."},
        "evidence_ids": [evidence(client, headers, workspace)],
    }
    body.update(changes)
    response = client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json=body)
    check_status(response, 201)
    return response.json()


def approve(admin, action):
    client, headers, workspace, _ = admin
    response = client.post(
        f"/api/workspaces/{workspace}/actions/{action['id']}/approve", headers=headers, json={"manifest_digest": action["manifest_digest"]}
    )
    check_status(response, 200)


def state(action_id) -> str:
    with system_database() as connection:
        return connection.execute("SELECT state FROM actions WHERE id=%s", (action_id,)).fetchone()["state"]


def due(action_id, lease=False) -> None:
    """Fast-forward the reconcile timer (and, for a crash, the claim lease)."""
    with owner_connection() as connection:
        connection.execute("UPDATE action_executions SET next_check_at=now()-interval '1 second' WHERE action_id=%s", (action_id,))
        if lease:
            connection.execute("UPDATE action_executions SET lease_until=now()-interval '1 second' WHERE action_id=%s", (action_id,))


def effects(simulator, key=None):
    report = simulator.get("/v1/deliveries", headers={"authorization": "Bearer " + TOKEN}).json()
    if key is None:
        return report
    return report["effects"].get(key, 0), report["deliveries"].get(key, 0)


# -- B2/B3 state machine and approval binding in the database -----------------------------------


def test_the_database_refuses_every_move_outside_the_state_machine(admin):
    action = propose(admin)
    action_id = action["id"]
    refused = [
        ("UPDATE actions SET state='executing' WHERE id=%s", "the app cannot start execution"),
        ("UPDATE actions SET state='approved' WHERE id=%s", "approval must name the approver and digest"),
        ("UPDATE actions SET state='verified' WHERE id=%s", "no skipping to verified"),
        ("UPDATE actions SET reason='edited' WHERE id=%s", "a row changes only by moving state"),
        ('UPDATE actions SET manifest=manifest||\'{"recipient":"eve@example.test"}\' WHERE id=%s', "the manifest is immutable"),
        ("UPDATE actions SET manifest_digest=repeat('0',64) WHERE id=%s", "the digest is immutable"),
        ("DELETE FROM actions WHERE id=%s", "actions are never deleted"),
    ]
    for statement, reason in refused:
        with system_database() as connection, pytest.raises(errors.CheckViolation):
            connection.execute(statement, (action_id,))
        check(state(action_id) == "awaiting_approval", reason)
    with system_database() as connection, pytest.raises(errors.CheckViolation):
        user = connection.execute("SELECT proposed_by FROM actions WHERE id=%s", (action_id,)).fetchone()["proposed_by"]
        connection.execute(
            "UPDATE actions SET state='approved',approved_by=%s,approved_digest=repeat('f',64),approved_at=now() WHERE id=%s", (user, action_id)
        )
    with system_database() as connection, pytest.raises(errors.CheckViolation):
        connection.execute(
            """INSERT INTO actions(id,workspace_id,proposed_by,operation,connection,manifest,manifest_digest,policy_id,policy_version,expires_at,state)
               SELECT gen_random_uuid(),workspace_id,proposed_by,operation,connection,manifest,repeat('1',64),policy_id,policy_version,expires_at,'approved'
               FROM actions WHERE id=%s""",
            (action_id,),
        )
    with system_database() as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute("SELECT * FROM action_executions")
    with system_database() as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute(
            "INSERT INTO action_events(action_id,workspace_id,to_state,actor) SELECT id,workspace_id,'verified','executor' FROM actions LIMIT 1"
        )
    with executor_database(executor_settings()) as connection, pytest.raises(errors.CheckViolation):
        user = connection.execute("SELECT proposed_by FROM actions WHERE id=%s", (action_id,)).fetchone()["proposed_by"]
        connection.execute(
            "UPDATE actions SET state='approved',approved_by=%s,approved_digest=manifest_digest,approved_at=now() WHERE id=%s", (user, action_id)
        )
    with executor_database(executor_settings()) as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute(
            "INSERT INTO action_events(action_id,workspace_id,to_state,actor) SELECT id,workspace_id,'verified','executor' FROM actions LIMIT 1"
        )
    with executor_database(executor_settings()) as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute("SELECT * FROM documents")
    client, headers, workspace, _ = admin
    check_status(client.post(f"/api/workspaces/{workspace}/actions/{action_id}/reject", headers=headers, json={"reason": "Not now"}), 200)
    with system_database() as connection, pytest.raises(errors.CheckViolation):
        connection.execute("UPDATE actions SET state='awaiting_approval' WHERE id=%s", (action_id,))
    events = client.get(f"/api/workspaces/{workspace}/actions/{action_id}").json()["events"]
    check(
        [(e["from_state"], e["to_state"], e["actor"]) for e in events]
        == [
            (None, "proposed", "app"),
            ("proposed", "policy_validated", "app"),
            ("policy_validated", "awaiting_approval", "app"),
            ("awaiting_approval", "rejected", "app"),
        ],
        "every transition is logged by the database",
    )


def test_approval_names_the_exact_digest_and_is_consumed_once(admin):
    client, headers, workspace, _ = admin
    action = propose(admin)
    path = f"/api/workspaces/{workspace}/actions/{action['id']}"
    check_status(client.post(path + "/approve", headers=headers, json={"manifest_digest": "0" * 64}), 409)
    results = []

    def decide():
        # A second browser holding the same signed-in session: two concurrent approvals.
        with browser() as other:
            other.cookies.update(client.cookies)
            results.append(other.post(path + "/approve", headers=headers, json={"manifest_digest": action["manifest_digest"]}).status_code)

    threads = [threading.Thread(target=decide) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(sorted(results) == [200, 409], f"exactly one concurrent approval wins: {results}")
    check_status(client.post(path + "/approve", headers=headers, json={"manifest_digest": action["manifest_digest"]}), 409)
    detail = client.get(path).json()
    check(detail["state"] == "approved", "approved once")


def test_deciding_external_actions_needs_two_step_sign_in(owner):
    client, path, headers = owner
    document = client.post(path + "/documents", headers=headers, json={"title": "N", "content": "Synthetic notes for the agenda.", "source": "S"})
    proposal = client.post(
        path + "/actions",
        headers=headers,
        json={
            "operation": "send_message",
            "connection": "simulator-mail",
            "target": "alex@example.test",
            "fields": {"subject": "Agenda", "body": "Agenda attached."},
            "evidence_ids": [document.json()["id"]],
        },
    )
    check_status(proposal, 201)
    approval = client.post(
        path + f"/actions/{proposal.json()['id']}/approve", headers=headers, json={"manifest_digest": proposal.json()["manifest_digest"]}
    )
    check_status(approval, 403)


def test_a_changed_proposal_supersedes_the_old_one_and_its_approval(admin):
    client, headers, workspace, _ = admin
    first = propose(admin)
    approve(admin, first)
    changed = propose(admin, target="sam@example.test", supersedes=first["id"])
    check(changed["manifest_digest"] != first["manifest_digest"], "a new digest")
    check(state(first["id"]) == "revoked" and changed["state"] == "awaiting_approval", "the old approval does not carry over")
    detail = client.get(f"/api/workspaces/{workspace}/actions/{changed['id']}").json()
    check(detail["previous"]["manifest"]["recipient"] == "alex@example.test", "the console can show what changed")
    check_status(
        client.post(
            f"/api/workspaces/{workspace}/actions", headers=headers, json={**base_body(client, headers, workspace), "supersedes": first["id"]}
        ),
        409,
    )


def base_body(client, headers, workspace):
    return {
        "operation": "send_message",
        "connection": "simulator-mail",
        "target": "alex@example.test",
        "fields": {"subject": "Agenda", "body": "Agenda attached."},
        "evidence_ids": [evidence(client, headers, workspace)],
    }


def test_expiry_policy_and_evidence_are_checked_when_approving(admin):
    client, headers, workspace, _ = admin
    expired = propose(admin)
    with owner_connection() as connection:
        connection.execute("ALTER TABLE actions DISABLE TRIGGER action_guard")
        try:
            connection.execute("UPDATE actions SET expires_at=now()-interval '1 minute' WHERE id=%s", (expired["id"],))
        finally:
            connection.execute("ALTER TABLE actions ENABLE TRIGGER action_guard")
    response = client.post(
        f"/api/workspaces/{workspace}/actions/{expired['id']}/approve", headers=headers, json={"manifest_digest": expired["manifest_digest"]}
    )
    check_status(response, 409)
    check(state(expired["id"]) == "expired", "an expired proposal is closed, not approved")
    changed = propose(admin)
    document = next(iter(changed["manifest"]["evidence"]))
    check_status(client.delete(f"/api/workspaces/{workspace}/documents/{document}", headers=headers), 200)
    response = client.post(
        f"/api/workspaces/{workspace}/actions/{changed['id']}/approve", headers=headers, json={"manifest_digest": changed["manifest_digest"]}
    )
    check_status(response, 409)


def test_revoke_works_until_execution_starts(admin, runner):
    client, headers, workspace, _ = admin
    executor, _wire, _sim = runner
    waiting = propose(admin)
    check_status(client.post(f"/api/workspaces/{workspace}/actions/{waiting['id']}/revoke", headers=headers, json={}), 200)
    approved = propose(admin)
    approve(admin, approved)
    check_status(client.post(f"/api/workspaces/{workspace}/actions/{approved['id']}/revoke", headers=headers, json={}), 200)
    started = propose(admin)
    approve(admin, started)
    job = executor.claim()
    check(job and job["outcome"] == "claimed", "claimed")
    check_status(client.post(f"/api/workspaces/{workspace}/actions/{started['id']}/revoke", headers=headers, json={}), 409)


# -- B4-B7 executor, simulator and the failure matrix --------------------------------------------


def run_until_idle(executor, limit=10):
    outcomes = []
    for _ in range(limit):
        outcome = executor.run_once()
        if outcome is None:
            break
        outcomes.append(outcome)
    return outcomes


def key(action) -> str:
    return "act-" + action["id"]


def test_an_approved_action_is_sent_once_and_verified(admin, runner):
    executor, wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    check(run_until_idle(executor) == ["verified"], "sent and confirmed")
    check(state(action["id"]) == "verified", "verified")
    check(effects(simulator, key(action)) == (1, 1), "one effect, one delivery")
    check(wire.calls == [("POST", "/v1/actions"), ("GET", "/v1/actions/" + key(action))], "send, then confirm")
    with owner_connection() as connection:
        row = connection.execute(
            "SELECT idempotency_key,provider_reference,provider_digest FROM action_executions WHERE action_id=%s", (action["id"],)
        ).fetchone()
    check(row[0] == key(action) and row[1].startswith("sim-") and row[2] == action["manifest_digest"], "the receipt is recorded")


def test_a_refusal_before_acceptance_fails_without_an_effect(admin, runner):
    executor, _wire, simulator = runner
    action = propose(admin, target="fail-before@example.test")
    approve(admin, action)
    check(run_until_idle(executor) == ["failed"], "the provider refused")
    check(effects(simulator, key(action))[0] == 0, "nothing happened at the provider")


@pytest.mark.parametrize("target", ["timeout-after@example.test", "error-after@example.test"])
def test_an_unanswered_send_is_reconciled_never_resent(admin, runner, target):
    executor, wire, simulator = runner
    action = propose(admin, target=target)
    approve(admin, action)
    check(run_until_idle(executor) == ["outcome_unknown"], "no reply: outcome unknown")
    check(state(action["id"]) == "outcome_unknown", "waiting for reconciliation")
    due(action["id"])
    check(run_until_idle(executor) == ["verified"], "the provider confirmed the key")
    check(effects(simulator, key(action)) == (1, 1), "one effect and one delivery: no blind retry")
    check([call for call in wire.calls if call[0] == "POST"] == [("POST", "/v1/actions")], "posted exactly once")


def test_when_the_provider_cannot_answer_a_person_decides(admin, runner):
    client, headers, workspace, _ = admin
    executor, _wire, simulator = runner
    action = propose(admin, target="no-status@example.test")
    approve(admin, action)
    check(run_until_idle(executor) == ["outcome_unknown"], "provider failed after accepting")
    due(action["id"])
    check(run_until_idle(executor) == ["outcome_unknown"], "first status check unanswered")
    due(action["id"])
    check(run_until_idle(executor) == ["referred"], "after the configured attempts it goes to a person")
    queue = client.get(f"/api/workspaces/{workspace}/actions?view=uncertain", headers=headers).json()
    check([row["id"] for row in queue] == [action["id"]], "it is in the reconciliation queue")
    check_status(
        client.post(
            f"/api/workspaces/{workspace}/actions/{action['id']}/resolve",
            headers=headers,
            json={"outcome": "accepted", "reason": "Confirmed in the provider console"},
        ),
        200,
    )
    check(state(action["id"]) == "accepted", "a person recorded the outcome")
    check(effects(simulator, key(action))[1] == 1, "never resent")


def test_a_crash_after_the_reservation_is_recovered_without_a_send(admin, runner):
    executor, _wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    check(executor.claim()["outcome"] == "claimed", "reserved, then the executor stops before sending")
    due(action["id"], lease=True)
    check(run_until_idle(executor) == ["recovered"], "recovered to outcome unknown; asked only after the reconcile interval")
    due(action["id"])
    check(run_until_idle(executor) == ["failed"], "the provider has no record")
    check(effects(simulator, key(action)) == (0, 0), "nothing was sent, and nothing is sent later")


def test_a_crash_after_provider_acceptance_is_recovered_without_a_duplicate(admin, runner):
    executor, _wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    job = executor.claim()
    # The request reached the provider; the executor died before writing what it said.
    delivered = simulator.post(
        "/v1/actions",
        content=actions.canonical(job["manifest"]),
        headers={"authorization": "Bearer " + TOKEN, "idempotency-key": job["idempotency_key"]},
    )
    check_status(delivered, 200)
    due(action["id"], lease=True)
    check(run_until_idle(executor) == ["recovered"], "recovered; the provider may still be working on it")
    due(action["id"])
    check(run_until_idle(executor) == ["verified"], "the provider's record settles it")
    check(effects(simulator, key(action)) == (1, 1), "one effect")


def test_a_crash_after_the_receipt_write_is_verified_later(admin, runner):
    executor, wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    wire_status = executor.verify_one
    executor.verify_one = lambda action_id=None: None  # the executor stops right after recording "accepted"
    try:
        check(executor.send(executor.claim()) == "accepted", "accepted and recorded")
    finally:
        executor.verify_one = wire_status
    due(action["id"])
    check(run_until_idle(executor) == ["verified"], "confirmed on the next pass")
    check(effects(simulator, key(action)) == (1, 1), "one effect")


def test_duplicate_delivery_records_one_effect_and_a_reused_key_is_refused(provider):
    simulator, settings = provider
    body = actions.canonical({"operation": "send_message", "recipient": "alex@example.test"})
    headers = {"authorization": "Bearer " + TOKEN, "idempotency-key": "act-duplicate-0001"}
    first = simulator.post("/v1/actions", content=body, headers=headers).json()
    second = simulator.post("/v1/actions", content=body, headers=headers).json()
    check(first["reference"] == second["reference"] and second["duplicate"], "the repeat gets the original answer")
    check(effects(simulator, "act-duplicate-0001") == (1, 2), "two deliveries, one effect")
    other = actions.canonical({"operation": "send_message", "recipient": "eve@example.test"})
    check_status(simulator.post("/v1/actions", content=other, headers=headers), 409)
    check_status(simulator.post("/v1/actions", content=body, headers={"idempotency-key": "act-duplicate-0002"}), 401)
    with TestClient(create_app(settings)) as restarted:
        check_status(restarted.get("/v1/actions/act-duplicate-0001", headers={"authorization": "Bearer " + TOKEN}), 200)


def test_the_executor_rechecks_everything_just_before_sending(admin, provider):
    client, headers, workspace, _ = admin
    simulator, _ = provider
    wire = Wire(simulator)
    executor = Executor(executor_settings(), wire, resolve=resolve_private)
    # The requester lost their role after approval.
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        operator_headers = sign_in(operator, email, password)
        body = base_body(client, headers, workspace)
        proposal = operator.post(f"/api/workspaces/{workspace}/actions", headers=operator_headers, json=body)
        check_status(proposal, 201)
    approve(admin, proposal.json())
    listed = client.get(f"/api/workspaces/{workspace}/members", headers=headers).json()["members"]
    operator_id = next(row["user_id"] for row in listed if row["email"] == email)
    check_status(client.patch(f"/api/workspaces/{workspace}/members/{operator_id}", headers=headers, json={"role": "auditor"}), 200)
    check(run_until_idle(executor) == ["failed"], "the requester's role is rechecked")
    # The policy version changed after approval.
    changed = propose(admin)
    approve(admin, changed)
    policies = actions.load_policies(SETTINGS.action_policies_file)
    policies["operations"]["send_message"]["policyVersion"] = "2"
    check(Executor(executor_settings(), wire, policies=policies, resolve=resolve_private).run_once() == "failed", "policy rechecked")
    # The connection was switched off.
    inactive = propose(admin)
    approve(admin, inactive)
    off = Executor(executor_settings(executor_connections={"simulator-crm": SIMULATOR}), wire, resolve=resolve_private)
    outcome = off.run_once()
    check(outcome == "failed" and state(inactive["id"]) == "failed", f"connection rechecked: {outcome}")
    # The approval expired before the executor reached it.
    late = propose(admin)
    approve(admin, late)
    with owner_connection() as connection:
        connection.execute("ALTER TABLE actions DISABLE TRIGGER action_guard")
        try:
            connection.execute("UPDATE actions SET expires_at=now()-interval '1 minute' WHERE id=%s", (late["id"],))
        finally:
            connection.execute("ALTER TABLE actions ENABLE TRIGGER action_guard")
    check(executor.run_once() == "expired" and state(late["id"]) == "expired", "expiry rechecked")
    check(wire.calls == [], "nothing was sent for any of them")
    check(effects(simulator)["effects"] == {}, "no provider effects")


def test_concurrent_executors_claim_an_action_once(admin, provider):
    simulator, _ = provider
    action = propose(admin)
    approve(admin, action)
    claims = []

    def claim():
        claims.append(Executor(executor_settings(), Wire(simulator), resolve=resolve_private).claim())

    threads = [threading.Thread(target=claim) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(sum(1 for job in claims if job and job["outcome"] == "claimed") == 1, f"one claim: {claims}")


def test_pausing_stops_claims_and_keeps_everything(admin, provider):
    simulator, _ = provider
    action = propose(admin)
    approve(admin, action)
    paused = Executor(executor_settings(executor_paused=True), Wire(simulator), resolve=resolve_private)
    check(paused.run_once() is None and state(action["id"]) == "approved", "paused: no claim, approval kept")
    resumed = Executor(executor_settings(), Wire(simulator), resolve=resolve_private)
    check(run_until_idle(resumed) == ["verified"], "resumed")


def test_an_unreachable_provider_is_referred_not_retried(admin, runner):
    executor, wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    wire.down = True
    check(run_until_idle(executor) == ["outcome_unknown"], "connection failed")
    for expected in ("outcome_unknown", "referred"):
        due(action["id"])
        check(run_until_idle(executor) == [expected], "status unavailable")
    check(len([call for call in wire.calls if call[0] == "POST"]) == 1, "never resent")
    check(effects(simulator)["deliveries"] == {}, "nothing arrived")


def test_the_executor_login_cannot_read_business_content(admin):
    with executor_database(executor_settings()) as connection:
        for table in ("documents", "tasks", "approvals", "sessions", "audit_log"):
            with pytest.raises(errors.InsufficientPrivilege):
                connection.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table)))
            connection.rollback()


def test_proposals_are_refused_outside_policy_and_limits(admin):
    client, headers, workspace, _ = admin
    body = base_body(client, headers, workspace)
    for changes in ({"target": "alex@gmail.com"}, {"operation": "wire_money"}, {"fields": {"subject": "x"}}):
        check_status(client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json={**body, **changes}), 422)
    check_status(client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json={**body, "evidence_ids": [str(uuid4())]}), 404)


# -- B9 the assistant only proposes -------------------------------------------------------------


def test_the_assistant_draft_becomes_a_proposal_that_waits_for_a_person(owner, monkeypatch):
    from test_workflow import proposal

    client, path, headers = owner
    task_id, _payload_hash = proposal(owner, monkeypatch)
    created = client.post(path + f"/tasks/{task_id}/propose-action", headers=headers, json={})
    check_status(created, 201)
    action = created.json()
    draft = client.get(path + "/tasks/" + task_id).json()["approval"]["payload"]
    check(action["state"] == "awaiting_approval" and action["manifest"]["origin"] == "assistant", "a proposal, marked as drafted by the assistant")
    check(
        action["manifest"]["recipient"] == draft["recipient"]
        and action["manifest"]["fields"] == {"subject": draft["subject"], "body": draft["body"]},
        "the preview is exactly the agent's draft",
    )
    check(action["task_id"] == task_id, "linked to its task")
    # Proposing is all the draft can do: approval stays a person's decision (two-step sign-in, exact digest).
    check_status(client.post(path + f"/actions/{action['id']}/approve", headers=headers, json={"manifest_digest": action["manifest_digest"]}), 403)
    check_status(client.post(path + f"/tasks/{uuid4()}/propose-action", headers=headers, json={}), 404)
    # A second click or a second tab cannot propose the same draft again while one is open.
    check_status(client.post(path + f"/tasks/{task_id}/propose-action", headers=headers, json={}), 409)
    # Only the server marks a proposal as the assistant's.
    body = {
        "operation": "send_message",
        "connection": "simulator-mail",
        "target": "alex@example.test",
        "fields": {"subject": "Agenda", "body": "Agenda attached."},
        "evidence_ids": list(action["manifest"]["evidence"]),
        "origin": "assistant",
    }
    check_status(client.post(path + "/actions", headers=headers, json=body), 422)


# -- review follow-ups: hidden characters, policy file, egress forms, robustness ----------------


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "alex@example.test\u202e"},
        {"fields": {"subject": "Workshop\u200b", "body": "Draft agenda attached."}},
        {"fields": {"subject": "Workshop", "body": "Pay \u202eNOW\u202c please"}},
        {"fields": {"subject": "Workshop", "body": "Bell\x07"}},
    ],
)
def test_hidden_control_and_direction_characters_are_refused(changes):
    with pytest.raises(actions.PolicyError):
        build(**changes)


def test_line_breaks_and_tabs_stay_allowed():
    manifest, _ = build(fields={"subject": "Workshop", "body": "Line one\n\tLine two"})
    check(manifest["fields"]["body"] == "Line one\n\tLine two", "ordinary layout characters are kept")


@pytest.mark.parametrize(
    "damage",
    [
        lambda p: p.pop("operations"),
        lambda p: p["operations"]["send_message"].pop("policyVersion"),
        lambda p: p["operations"]["send_message"].update(target="cc"),
        lambda p: p["operations"]["send_message"].update(connections=[]),
        lambda p: p["operations"]["send_message"]["fields"]["body"].update(max=1.5),
        lambda p: p["operations"]["send_message"]["evidence"].update(min=9, max=1),
        lambda p: p["operations"]["send_message"].update(approvalMinutes=0),
        lambda p: p["operations"]["send_message"].update(targetPattern="("),
    ],
)
def test_a_malformed_policy_file_is_refused_at_load(damage):
    policies = actions.load_policies(SETTINGS.action_policies_file)
    damage(policies)
    with pytest.raises(ValueError):
        actions.validate_policies(policies)


@pytest.mark.parametrize(
    "answer",
    [
        "2002:7f00:1::1",  # 6to4 around 127.0.0.1
        "2002:a9fe:a9fe::1",  # 6to4 around the metadata address
        "2001:0:4136:e378:8000:63bf:80ff:fffe",  # Teredo around 127.0.0.1
        "0.1.2.3",  # "this network"
    ],
)
def test_egress_judges_embedded_and_this_network_addresses(answer):
    with pytest.raises(egress.EgressRefused):
        egress.destination("https://provider.example", "/v1/actions", ALLOW, ["simulator"], lambda _h, _p: [answer])


def canned(status: int, body: bytes = b"", chunks=None) -> httpx.Response:
    return httpx.Response(status, content=chunks if chunks is not None else body)


def drip(parts: int, pause: float):
    for _ in range(parts):
        time.sleep(pause)
        yield b" "


@pytest.mark.parametrize(
    "reply",
    [
        lambda: canned(200, b"not json"),
        lambda: canned(200, b"[1, 2]"),
        lambda: canned(200, b'{"status": "accepted"}'),
        lambda: canned(302, b""),
        lambda: canned(429, b""),
        lambda: canned(200, chunks=drip(4, 0.2)),
        lambda: canned(200, b"x" * 70000),
    ],
)
def test_an_unusable_provider_answer_is_unknown_never_a_crash(admin, runner, reply):
    executor, wire, simulator = runner
    action = propose(admin)
    approve(admin, action)
    # The provider's final word is canned too: a real call through the 0.5 s test deadline (0.125 s
    # per phase) can time out on a busy host and turn "no record" into "referred" (was flaky).
    wire.canned = [reply(), reply(), canned(404, b'{"status": "unknown"}')]
    check(run_until_idle(executor) == ["outcome_unknown"], "no usable answer: the outcome is unknown")
    due(action["id"])
    check(run_until_idle(executor) == ["outcome_unknown"], "an unusable status answer is not a crash")
    due(action["id"])
    check(run_until_idle(executor) == ["failed"], "the real provider has no record: nothing was sent")
    check(len([call for call in wire.calls if call[0] == "POST"]) == 1, "never resent")


def test_a_slow_provider_within_the_deadline_is_verified(admin, provider):
    # Each phase gets a quarter of the provider deadline. The fixture's 0.5 s leaves 0.125 s for a
    # 0.05 s reply, which a loaded test machine overran once; 2 s leaves a 0.5 s share, 10x the delay.
    simulator, _ = provider
    executor = Executor(executor_settings(executor_provider_timeout_seconds=2, executor_reconcile_seconds=4), Wire(simulator), resolve=resolve_private)
    action = propose(admin, target="slow@example.test")
    approve(admin, action)
    check(run_until_idle(executor) == ["verified"], "slow but in time")
    check(effects(simulator, key(action)) == (1, 1), "one effect")


def test_verification_stops_after_the_configured_attempts(admin, runner):
    executor, wire, _simulator = runner
    action = propose(admin)
    approve(admin, action)
    wire.canned = [None, canned(503), canned(503)]  # None: the send itself reaches the simulator
    executor_verify = executor.verify_one
    executor.verify_one = lambda action_id=None: None
    try:
        check(executor.send(executor.claim()) == "accepted", "accepted")
    finally:
        executor.verify_one = executor_verify
    for expected in ("accepted", "unconfirmed"):
        due(action["id"])
        check(run_until_idle(executor) == [expected], "unconfirmed checks are counted")
    check(run_until_idle(executor) == [], "no further automatic checks")
    with owner_connection() as connection:
        row = connection.execute("SELECT next_check_at,verify_attempts FROM action_executions WHERE action_id=%s", (action["id"],)).fetchone()
    check(row[0] is None and row[1] == 2 and state(action["id"]) == "accepted", "stays accepted, visibly unconfirmed")


# -- C9: the CRM fixture keeps record state, and a record update is verified by reading it back --


def crm_proposal(record_id, stage="won"):
    return {
        "operation": "update_crm_record",
        "connection": "simulator-crm",
        "target": "crm:deal/" + record_id,
        "fields": {"stage": stage, "next_step": "Send the signed order form"},
    }


def read_record(simulator, record_id):
    return simulator.get("/v1/records/deal/" + record_id, headers={"authorization": "Bearer " + TOKEN})


def send_without_verifying(executor):
    executor_verify = executor.verify_one
    executor.verify_one = lambda action_id=None: None
    try:
        check(executor.send(executor.claim()) == "accepted", "accepted")
    finally:
        executor.verify_one = executor_verify


def test_a_crm_update_changes_the_record_and_is_verified_by_reading_it_back(admin, runner):
    executor, wire, simulator = runner
    record_id = "D-" + uuid4().hex[:8]
    check_status(read_record(simulator, record_id), 404)
    action = propose(admin, **crm_proposal(record_id))
    approve(admin, action)
    check(run_until_idle(executor) == ["verified"], "updated and read back")
    check(("GET", "/v1/records/deal/" + record_id) in wire.calls, "the executor read the record back")
    record = read_record(simulator, record_id).json()
    check(record["fields"] == {"stage": "won", "next_step": "Send the signed order form"}, "the record holds the approved fields")
    check(record["version"] == key(action) and record["history"][-1]["key"] == key(action), "this key changed it last")
    later = propose(admin, **crm_proposal(record_id, stage="closed"))
    approve(admin, later)
    check(run_until_idle(executor) == ["verified"], "a second update")
    record = read_record(simulator, record_id).json()
    check(record["fields"]["stage"] == "closed" and [item["key"] for item in record["history"]] == [key(action), key(later)], "history keeps both")


def test_a_record_showing_other_fields_for_the_key_goes_to_a_person(admin, runner):
    executor, _wire, simulator = runner
    record_id = "D-" + uuid4().hex[:8]
    action = propose(admin, **crm_proposal(record_id))
    approve(admin, action)
    send_without_verifying(executor)
    ledger = simulator.app.state.ledger
    ledger.records["crm:deal/" + record_id]["history"][-1]["fields"] = {"stage": "lost", "next_step": "None"}
    due(action["id"])
    check(run_until_idle(executor) == ["referred"], "a mismatching record is never verified")
    check(state(action["id"]) == "referred", "a person checks it")


def test_an_unreadable_record_is_checked_again_then_left_unconfirmed(admin, runner):
    executor, _wire, simulator = runner
    record_id = "D-" + uuid4().hex[:8]
    action = propose(admin, **crm_proposal(record_id))
    approve(admin, action)
    send_without_verifying(executor)
    simulator.app.state.ledger.records.pop("crm:deal/" + record_id)
    for expected in ("accepted", "unconfirmed"):
        due(action["id"])
        check(run_until_idle(executor) == [expected], "bounded read-back attempts")
    check(state(action["id"]) == "accepted", "stays accepted, visibly unconfirmed")


def test_a_crm_update_with_either_form_of_an_accent_is_verified(admin, runner):
    executor, _wire, _simulator = runner
    record_id = "D-" + uuid4().hex[:8]
    action = propose(admin, **{**crm_proposal(record_id), "fields": {"stage": "won", "next_step": "Send the re\u0301sume\u0301 to the client"}})
    approve(admin, action)
    check(run_until_idle(executor) == ["verified"], "the same text in another Unicode form still matches")


def test_the_crm_fixture_rebuilds_records_from_its_journal(tmp_path):
    journal = tmp_path / "journal.jsonl"
    first = simulator_module.Ledger(journal)
    manifest = {"operation": "update_crm_record", "resource": "crm:deal/R-1", "fields": {"stage": "won", "next_step": "Call"}}
    first.deliver("k" * 20, "d" * 64, manifest)
    first.deliver("m" * 20, "e" * 64, {**manifest, "fields": {"stage": "closed", "next_step": "Call"}})
    first.deliver("n" * 20, "f" * 64, {"operation": "send_message", "recipient": "a@example.test", "fields": {"subject": "x"}})
    again = simulator_module.Ledger(journal)
    check(again.records == first.records and set(again.records) == {"crm:deal/R-1"}, "records survive a restart")
    check(again.records["crm:deal/R-1"]["fields"]["stage"] == "closed", "the latest update wins")
    check(simulator_module.record_update({**manifest, "resource": "crm:deal/../x"}) is None, "only well-formed record ids")


# -- round-2 review follow-ups ------------------------------------------------------------------


def test_policy_names_must_fit_the_database_formats():
    for damage in (
        lambda p: p["operations"].update({"send-message": p["operations"].pop("send_message")}),
        lambda p: p["operations"]["send_message"].update(connections=["Simulator Mail"]),
    ):
        policies = actions.load_policies(SETTINGS.action_policies_file)
        damage(policies)
        with pytest.raises(ValueError):
            actions.validate_policies(policies)


def test_a_compressed_provider_answer_is_not_unpacked(admin, runner):
    executor, wire, _simulator = runner
    action = propose(admin)
    approve(admin, action)
    wire.canned = [httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"\x1f\x8b")]
    check(run_until_idle(executor) == ["outcome_unknown"], "a compressed answer is not an answer")
    sent = [call for call in wire.calls if call[0] == "POST"]
    check(len(sent) == 1 and wire.headers[-1].get("accept-encoding") == "identity", "the executor asks for an uncompressed answer")


def test_verification_that_finds_other_content_goes_to_a_person(admin, runner):
    executor, wire, _simulator = runner
    action = propose(admin)
    approve(admin, action)
    wire.canned = [None, canned(200, b'{"digest": "' + b"0" * 64 + b'"}')]
    executor_verify = executor.verify_one
    executor.verify_one = lambda action_id=None: None
    try:
        check(executor.send(executor.claim()) == "accepted", "accepted")
    finally:
        executor.verify_one = executor_verify
    due(action["id"])
    check(run_until_idle(executor) == ["referred"], "other content for the key is never settled automatically")


def test_proposals_from_one_task_are_not_duplicated_even_at_once(owner, monkeypatch):
    from test_workflow import proposal

    client, path, headers = owner
    task_id, _ = proposal(owner, monkeypatch)
    results = []

    def propose_draft():
        with browser() as other:
            other.cookies.update(client.cookies)
            results.append(other.post(path + f"/tasks/{task_id}/propose-action", headers=headers, json={}).status_code)

    threads = [threading.Thread(target=propose_draft) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(sorted(results) == [201, 409, 409], f"one proposal per task: {results}")
    listed = client.get(path + "/actions", headers=headers).json()
    first = next(row for row in listed if row["task_id"] == task_id)
    body = {
        "operation": "send_message",
        "connection": "simulator-mail",
        "target": "sam@example.test",
        "fields": first["manifest"]["fields"],
        "evidence_ids": list(first["manifest"]["evidence"]),
        "supersedes": first["id"],
    }
    check_status(client.post(path + "/actions", headers=headers, json={**body, "task_id": str(uuid4())}), 422)
    changed = client.post(path + "/actions", headers=headers, json=body)
    check_status(changed, 201)
    check(changed.json()["task_id"] == task_id, "a change keeps the task of the action it replaces")
    check_status(client.post(path + f"/tasks/{task_id}/propose-action", headers=headers, json={}), 409)


def test_a_rejected_draft_cannot_become_an_external_action(owner, monkeypatch):
    from test_workflow import proposal

    client, path, headers = owner
    task_id, fingerprint = proposal(owner, monkeypatch)
    check_status(client.post(path + f"/tasks/{task_id}/decision", headers=headers, json={"decision": "reject", "payload_hash": fingerprint}), 200)
    check_status(client.post(path + f"/tasks/{task_id}/propose-action", headers=headers, json={}), 409)


def test_expired_actions_stop_counting_toward_the_open_limit(admin):
    client, headers, workspace, _ = admin
    body = base_body(client, headers, workspace)
    with owner_connection() as connection:
        open_now = connection.execute(
            "SELECT count(*) FROM actions WHERE workspace_id=%s AND state=ANY(%s)", (workspace, ["proposed", "policy_validated", "awaiting_approval"])
        ).fetchone()[0]
    created = []
    for _ in range(SETTINGS.actions_open_limit - open_now):
        response = client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json=body)
        check_status(response, 201)
        created.append(response.json()["id"])
    check_status(client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json=body), 429)
    with owner_connection() as connection:
        connection.execute("ALTER TABLE actions DISABLE TRIGGER action_guard")
        try:
            connection.execute("UPDATE actions SET expires_at=now()-interval '1 minute' WHERE id=%s", (created[0],))
        finally:
            connection.execute("ALTER TABLE actions ENABLE TRIGGER action_guard")
    check_status(client.post(f"/api/workspaces/{workspace}/actions", headers=headers, json=body), 201)
    check(state(created[0]) == "expired", "the overdue one was closed and freed its place")


def test_the_executor_reports_its_liveness(admin, provider):
    simulator, _ = provider
    executor = Executor(executor_settings(executor_id="executor-health"), Wire(simulator), resolve=resolve_private)
    executor.beat()
    with executor_database(executor_settings()) as connection:
        row = connection.execute(
            "SELECT updated_at>now()-interval '1 minute' AS fresh FROM executor_heartbeats WHERE executor_id='executor-health'"
        ).fetchone()
    check(row["fresh"], "the heartbeat is recorded")
    with system_database() as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute("UPDATE executor_heartbeats SET updated_at=now()")


def test_a_journal_line_missing_only_its_newline_is_kept(tmp_path):
    journal = tmp_path / "journal.jsonl"
    record = b'{"digest": "' + b"a" * 64 + b'", "key": "act-journal-00002", "kind": "effect", "mode": null, "reference": "sim-1"}'
    journal.write_bytes(record)
    settings = SimulatorSettings(
        connector_token=TOKEN,
        simulator_journal=journal,
        simulator_hang_seconds=0.8,
        simulator_slow_seconds=0.05,
        simulator_host="127.0.0.1",
        simulator_port=8090,
    )
    with TestClient(create_app(settings)) as simulator:
        check_status(simulator.get("/v1/actions/act-journal-00002", headers={"authorization": "Bearer " + TOKEN}), 200)
        body = actions.canonical({"operation": "send_message", "recipient": "alex@example.test"})
        check_status(
            simulator.post("/v1/actions", content=body, headers={"authorization": "Bearer " + TOKEN, "idempotency-key": "act-journal-00003"}), 200
        )
    with TestClient(create_app(settings)) as restarted:
        for key in ("act-journal-00002", "act-journal-00003"):
            check_status(restarted.get("/v1/actions/" + key, headers={"authorization": "Bearer " + TOKEN}), 200)
    check(b"\r" not in journal.read_bytes(), "the journal is byte-exact on every platform")


def test_an_outcome_a_person_recorded_is_not_rechecked(admin, runner):
    client, headers, workspace, _ = admin
    executor, wire, _simulator = runner
    action = propose(admin, target="no-status@example.test")
    approve(admin, action)
    run_until_idle(executor)
    for _ in range(2):
        due(action["id"])
        run_until_idle(executor)
    check(state(action["id"]) == "referred", "referred to a person")
    check_status(
        client.post(
            f"/api/workspaces/{workspace}/actions/{action['id']}/resolve",
            headers=headers,
            json={"outcome": "accepted", "reason": "Confirmed in the provider console"},
        ),
        200,
    )
    calls = len(wire.calls)
    due(action["id"])
    check(run_until_idle(executor) == [] and len(wire.calls) == calls, "the person's record is final")


STATES = (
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


def test_each_actor_may_make_only_its_listed_moves(admin):
    client, headers, workspace, _ = admin
    waiting = propose(admin)
    ended = propose(admin)
    check_status(client.post(f"/api/workspaces/{workspace}/actions/{ended['id']}/reject", headers=headers, json={}), 200)
    with owner_connection() as connection:
        allowed = {(row[0], row[1], row[2]) for row in connection.execute("SELECT from_state,to_state,actor FROM action_transitions")}
    actors = {"app": system_database, "executor": lambda: executor_database(executor_settings())}
    for action, current in ((waiting, "awaiting_approval"), (ended, "rejected")):
        for actor, opened in actors.items():
            for target in STATES:
                if target == current or (current, target, actor) in allowed:
                    continue
                with opened() as connection, pytest.raises(errors.CheckViolation):
                    connection.execute("UPDATE actions SET state=%s WHERE id=%s", (target, action["id"]))
                check(state(action["id"]) == current, f"{actor} cannot move {current} to {target}")
    with system_database() as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute("INSERT INTO action_transitions(from_state,to_state,actor) VALUES('approved','verified','app')")


def test_the_executor_login_reads_no_people_or_workspaces(admin):
    with executor_database(executor_settings()) as connection:
        for table in ("users", "workspaces", "invitations", "assistant_requests"):
            with pytest.raises(errors.InsufficientPrivilege):
                connection.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table)))
            connection.rollback()


def test_revoke_and_claim_racing_end_in_one_consistent_state(admin, provider):
    client, headers, workspace, _ = admin
    simulator, _ = provider
    for _ in range(4):
        action = propose(admin)
        approve(admin, action)
        results = {}

        def revoke():
            results["revoke"] = client.post(f"/api/workspaces/{workspace}/actions/{action['id']}/revoke", headers=headers, json={}).status_code

        def claim():
            results["claim"] = Executor(executor_settings(), Wire(simulator), resolve=resolve_private).claim()

        threads = [threading.Thread(target=revoke), threading.Thread(target=claim)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with owner_connection() as connection:
            reserved = connection.execute("SELECT count(*) FROM action_executions WHERE action_id=%s", (action["id"],)).fetchone()[0]
        final = state(action["id"])
        if final == "revoked":
            check(results["revoke"] == 200 and reserved == 0, f"revoked first: nothing reserved {results}")
        else:
            check(final == "executing" and results["revoke"] == 409 and reserved == 1, f"claimed first: revoke refused {results}")


def test_overdue_actions_expire_and_stop_counting_as_open(admin):
    client, headers, workspace, _ = admin
    overdue = propose(admin)
    with owner_connection() as connection:
        connection.execute("ALTER TABLE actions DISABLE TRIGGER action_guard")
        try:
            connection.execute("UPDATE actions SET expires_at=now()-interval '1 minute' WHERE id=%s", (overdue["id"],))
        finally:
            connection.execute("ALTER TABLE actions ENABLE TRIGGER action_guard")
    listed = client.get(f"/api/workspaces/{workspace}/actions", headers=headers).json()
    check(next(row for row in listed if row["id"] == overdue["id"])["state"] == "expired", "listing closes overdue actions")
    capabilities = client.get("/api/capabilities", headers=headers).json()
    check(capabilities["actionsRequireMfa"] == SETTINGS.mfa_required_for_owners, "the console learns the two-step rule from the server")
    limits = capabilities["actionLimits"]
    check(
        limits["draftOperation"] in capabilities["actions"] and limits["listLimit"] == SETTINGS.history_limit and limits["reasonChars"] > 0,
        "the console learns the action limits from the server",
    )


def test_a_cut_off_journal_line_is_dropped_and_damage_elsewhere_is_refused(tmp_path):
    journal = tmp_path / "journal.jsonl"
    settings = SimulatorSettings(
        connector_token=TOKEN,
        simulator_journal=journal,
        simulator_hang_seconds=0.8,
        simulator_slow_seconds=0.05,
        simulator_host="127.0.0.1",
        simulator_port=8090,
    )
    with TestClient(create_app(settings)) as simulator:
        body = actions.canonical({"operation": "send_message", "recipient": "alex@example.test"})
        check_status(
            simulator.post("/v1/actions", content=body, headers={"authorization": "Bearer " + TOKEN, "idempotency-key": "act-journal-00001"}), 200
        )
    journal.write_bytes(journal.read_bytes() + b'{"kind": "eff')
    with TestClient(create_app(settings)) as restarted:
        check_status(restarted.get("/v1/actions/act-journal-00001", headers={"authorization": "Bearer " + TOKEN}), 200)
    check(journal.read_bytes().endswith(b"\n"), "the cut-off line was removed")
    journal.write_bytes(b"damaged\n" + journal.read_bytes())
    with pytest.raises(ValueError):
        create_app(settings)
