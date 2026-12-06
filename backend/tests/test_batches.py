"""Phase 3: accountable batches, dependencies, the failure taxonomy, backoff and dead letters."""

import json
from uuid import uuid4

import pytest
from helpers import check, check_status
from test_identity import browser, invite_and_join, sign_in
from test_workflow import document

from praxis import spend, worker
from praxis.db import system_database
from praxis.settings import get_settings

SETTINGS = get_settings()


def item(source_id, depends_on=None):
    return {
        "request": "Prepare a source-backed client follow-up draft and record the open commitments.",
        "client": "Synthetic batch client",
        "recipient": "morgan@example.test",
        "account": "internal-drafts",
        "document_ids": [source_id],
        "depends_on": depends_on or [],
    }


def submit(owner, items, key=None, title="Synthetic batch"):
    client, path, headers = owner
    return client.post(path + "/batches", headers={**headers, "idempotency-key": key or str(uuid4())}, json={"title": title, "items": items})


def ready_output(source_ids):
    return json.dumps(
        {
            "status": "ready",
            "summary": "Alex owns a revised proposal due Friday; client feedback follows.",
            "subject": "Your revised proposal",
            "body": "Hello Morgan, Alex will prepare the revised proposal on Friday and collect your feedback before the workshop. This is a draft for review.",
            "commitments": ["Alex will prepare the revised proposal on Friday."],
            "source_ids": source_ids,
        }
    )


def succeed(monkeypatch, source_id):
    monkeypatch.setattr(
        worker, "invoke", lambda _task, role, _context: ready_output([source_id]) if role == "operator" else "Plan from permitted evidence."
    )


def fail_with(monkeypatch, error):
    def invoke(_task, _role, _context):
        raise error

    monkeypatch.setattr(worker, "invoke", invoke)


def run_once(monkeypatch=None):
    """Claim and execute one task the way the worker loop does, including its failure handling."""
    task = worker.claim()
    if task is None:
        return None
    try:
        worker.execute(task)
    except InterruptedError:
        return task
    except Exception as error:
        failure_class = worker.classify(error)
        retry = failure_class in worker.RETRYABLE and task["attempt"] < SETTINGS.max_attempts
        worker.settle(task, "queued" if retry else "failed", "Planning failed: " + type(error).__name__, failure_class=failure_class)
    return task


def row(task_id):
    with system_database() as connection:
        return connection.execute("SELECT * FROM tasks WHERE id=%s", (task_id,)).fetchone()


def make_due(task_id):
    with system_database() as connection:
        connection.execute("UPDATE tasks SET next_attempt_at=now()-interval '1 second' WHERE id=%s", (task_id,))


def test_replaying_a_batch_never_creates_more_tasks(owner):
    source = document(owner)
    items = [item(source) for _ in range(3)]
    first = submit(owner, items, key="batch-key-0001")
    check_status(first, 202)
    again = submit(owner, items, key="batch-key-0001")
    check(again.json() == {"id": first.json()["id"], "replayed": True, "items": 3}, f"replay returns the same batch: {again.json()}")
    check_status(submit(owner, items[:2], key="batch-key-0001"), 409)
    with system_database() as connection:
        count = connection.execute("SELECT count(*) AS n FROM tasks WHERE batch_id=%s", (first.json()["id"],)).fetchone()["n"]
    check(count == 3, "exactly one business task per item")


def test_dependencies_must_point_backwards_and_batches_are_bounded(owner, monkeypatch):
    source = document(owner)
    check_status(submit(owner, [item(source, [1]), item(source)]), 422)
    check_status(submit(owner, [item(source, [0])]), 422)
    check_status(submit(owner, [item(source), item(source, [0, 0])]), 422)
    from praxis import api

    monkeypatch.setattr(api.settings, "batch_max_items", 2)
    check_status(submit(owner, [item(source)] * 3), 422)
    # The console reads the same limit instead of hard-coding it.
    client, _, headers = owner
    limits = client.get(SETTINGS.api_prefix + "/capabilities", headers=headers).json()["limits"]
    check(limits["batchItems"] == 2, f"capabilities publish the configured batch limit: {limits}")
    # A batch can never exceed the workspace queue either; the published limit is the smaller one.
    monkeypatch.setattr(api.settings, "batch_max_items", 50)
    monkeypatch.setattr(api.settings, "queue_limit", 2)
    check_status(submit(owner, [item(source)] * 3), 422)
    limits = client.get(SETTINGS.api_prefix + "/capabilities", headers=headers).json()["limits"]
    check(
        limits["batchItems"] == 2
        and limits["bodyBytes"] == api.settings.max_http_body_bytes
        and limits["requestMinChars"] == 10
        and limits["evidenceItems"] == 10,
        f"published limit is the queue-bounded one: {limits}",
    )


def test_a_dependent_waits_for_its_prerequisite_to_complete(owner, monkeypatch):
    client, path, headers = owner
    source = document(owner)
    batch = submit(owner, [item(source), item(source, [0])]).json()["id"]
    detail = client.get(path + "/batches/" + batch).json()
    first, second = (entry["id"] for entry in detail["items"])
    check(detail["items"][1]["depends_on"] == [0], "dependency recorded by position")
    succeed(monkeypatch, source)
    check(str(run_once()["id"]) == first, "the prerequisite runs first")
    check(worker.claim() is None, "the dependent is not claimable while its prerequisite awaits approval")
    fingerprint = client.get(path + "/tasks/" + first).json()["approval"]["payload_hash"]
    check_status(client.post(path + "/tasks/" + first + "/decision", headers=headers, json={"decision": "approve", "payload_hash": fingerprint}), 200)
    check(str(run_once()["id"]) == second, "the dependent runs once its prerequisite completed")


def test_a_failed_prerequisite_blocks_its_dependents(owner, monkeypatch):
    client, path, headers = owner
    source = document(owner)
    batch = submit(owner, [item(source), item(source, [0]), item(source, [1])]).json()["id"]
    ids = [entry["id"] for entry in client.get(path + "/batches/" + batch).json()["items"]]
    check_status(client.post(path + "/tasks/" + ids[0] + "/cancel", headers=headers, json={}), 200)
    check(worker.claim() is None, "nothing is runnable")
    worker.claim()  # second pass propagates the block one level further
    statuses = {entry["id"]: (entry["status"], entry["failure_class"]) for entry in client.get(path + "/batches/" + batch).json()["items"]}
    check(statuses[ids[1]] == ("blocked", "dependency") and statuses[ids[2]] == ("blocked", "dependency"), f"dependents blocked: {statuses}")


def test_transient_failures_back_off_then_dead_letter(owner, monkeypatch):
    source = document(owner)
    batch = submit(owner, [item(source)]).json()["id"]
    task_id = row_for_batch(batch)
    fail_with(monkeypatch, TimeoutError("slow provider"))
    run_once()
    first = row(task_id)
    check(
        first["status"] == "queued" and first["failure_class"] == "transient" and first["next_attempt_at"] is not None, "retried later, not at once"
    )
    check(worker.claim() is None, "a backed-off task is not claimable before its time")
    for _ in range(SETTINGS.max_attempts - 1):
        make_due(task_id)
        run_once()
    last = row(task_id)
    check(
        last["status"] == "failed" and last["dead_lettered_at"] is not None and last["attempt"] == SETTINGS.max_attempts,
        "exhausted retries dead-letter the task",
    )


def row_for_batch(batch_id):
    with system_database() as connection:
        return str(connection.execute("SELECT id FROM tasks WHERE batch_id=%s ORDER BY batch_position LIMIT 1", (batch_id,)).fetchone()["id"])


@pytest.mark.parametrize(
    ("error", "failure_class", "retried"),
    [(KeyError("bad"), "poison", False), (ValueError("schema"), "invalid_output", True), (worker.ProviderFailure("down"), "transient", True)],
)
def test_failure_taxonomy(owner, monkeypatch, error, failure_class, retried):
    source = document(owner)
    task_id = row_for_batch(submit(owner, [item(source)]).json()["id"])
    fail_with(monkeypatch, error)
    run_once()
    current = row(task_id)
    check(current["failure_class"] == failure_class, f"classified as {current['failure_class']}")
    check((current["status"] == "queued") == retried, f"retry decision for {failure_class}")
    check((current["dead_lettered_at"] is not None) == (not retried), "only unretried failures are dead-lettered")


def test_budget_exhaustion_is_dead_lettered_without_retry(owner, monkeypatch):
    source = document(owner)
    task_id = row_for_batch(submit(owner, [item(source)]).json()["id"])
    fail_with(monkeypatch, spend.BudgetExhausted("cap"))
    run_once()
    current = row(task_id)
    check(
        (current["status"], current["failure_class"]) == ("failed", "budget") and current["dead_lettered_at"] is not None,
        "budget stops are dead-lettered",
    )


def test_exhausted_leases_are_dead_lettered(owner):
    source = document(owner)
    task_id = row_for_batch(submit(owner, [item(source)]).json()["id"])
    for _ in range(SETTINGS.max_attempts):
        claimed = worker.claim()
        check(str(claimed["id"]) == task_id, "the interrupted task is recovered at once")
        with system_database() as connection:
            connection.execute("UPDATE tasks SET lease_until=now()-interval '1 second' WHERE id=%s", (task_id,))
    worker.claim()
    current = row(task_id)
    check(
        (current["status"], current["failure_class"]) == ("failed", "lease_exhausted") and current["dead_lettered_at"] is not None,
        "repeated interruption ends in the dead-letter queue",
    )


def test_dead_letters_are_listed_and_requeued_by_editors_only(admin, monkeypatch):
    client, headers, workspace, _ = admin
    path = f"/api/workspaces/{workspace}"
    owner = (client, path, headers)
    source = document(owner)
    task_id = row_for_batch(submit(owner, [item(source)]).json()["id"])
    fail_with(monkeypatch, KeyError("poison"))
    run_once()
    listed = client.get(path + "/dead-letters").json()
    check([entry["id"] for entry in listed] == [task_id], "the poison item is in the dead-letter queue")
    email, password = invite_and_join(admin, "auditor")
    with browser() as auditor:
        own = sign_in(auditor, email, password)
        check_status(auditor.post(path + "/tasks/" + task_id + "/requeue", headers=own, json={}), 403)
    check_status(client.post(path + "/tasks/" + task_id + "/requeue", headers=headers, json={}), 200)
    current = row(task_id)
    check(current["status"] == "queued" and current["attempt"] == 0 and current["dead_lettered_at"] is None, "requeue gives a fresh attempt budget")
    check(client.get(path + "/dead-letters").json() == [], "requeued items leave the queue")
    check_status(client.post(path + "/tasks/" + task_id + "/requeue", headers=headers, json={}), 409)


def test_cancelling_a_batch_stops_every_open_item(owner, monkeypatch):
    client, path, headers = owner
    source = document(owner)
    batch = submit(owner, [item(source) for _ in range(3)]).json()["id"]
    claimed = worker.claim()
    check_status(client.post(path + "/batches/" + batch + "/cancel", headers=headers, json={}), 200)
    check(not worker.heartbeat(claimed), "the running item loses its lease")
    worker.settle(claimed, "approval", "late result")
    statuses = client.get(path + "/batches/" + batch).json()["statuses"]
    check(statuses == {"cancelled": 3}, f"all items cancelled and the late result ignored: {statuses}")


def test_only_the_requester_or_an_owner_cancels_a_batch(admin):
    client, headers, workspace, _ = admin
    path = f"/api/workspaces/{workspace}"
    owner = (client, path, headers)
    batch = submit(owner, [item(document(owner))]).json()["id"]
    email, password = invite_and_join(admin, "operator")
    with browser() as operator:
        own = sign_in(operator, email, password)
        check_status(operator.post(path + "/batches/" + batch + "/cancel", headers=own, json={}), 403)
    check(client.get(path + "/batches/" + batch).json()["statuses"] == {"queued": 1}, "a refused cancel changes nothing")
    check_status(client.post(path + "/batches/" + batch + "/cancel", headers=headers, json={}), 200)


def test_a_batch_that_fits_but_finds_the_queue_full_waits(owner, monkeypatch):
    from praxis import api

    source = document(owner)
    monkeypatch.setattr(api.settings, "queue_limit", 2)
    monkeypatch.setattr(api.settings, "batch_max_items", 2)
    check_status(submit(owner, [item(source)]), 202)
    # Two items fit the limit, but one queue slot is taken: try later (429), not invalid (422).
    check_status(submit(owner, [item(source), item(source)]), 429)
    check_status(submit(owner, [item(source)]), 202)


def test_batches_stay_inside_their_workspace(admin):
    client, headers, first, _ = admin
    second = client.post("/api/workspaces", headers=headers, json={"name": "Other client"}).json()["id"]
    owner = (client, f"/api/workspaces/{first}", headers)
    batch = submit(owner, [item(document(owner))]).json()["id"]
    check_status(client.get(f"/api/workspaces/{second}/batches/{batch}"), 404)
    check(client.get(f"/api/workspaces/{second}/batches").json() == [], "the other workspace lists no batches")
