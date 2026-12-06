"""Phase 9 (F1–F4): versioned workflow-role prompts, the server-enforced promotion gate, provenance and
rollback, against the real database."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from helpers import check, check_status
from test_identity import sign_in

from praxis import skills, worker
from praxis.db import system_database
from praxis.settings import get_bootstrap_settings, get_settings

SETTINGS = get_settings()
OTHER_SET = "b" * 64
SET_CASES = 20
PROMPTS = json.loads(SETTINGS.prompts_file.read_text(encoding="utf-8"))
# Skill versions are platform-wide and an evaluation is never overwritten, so each test uses its own
# development-set digest (a fresh "set") to evaluate the shared approved version again.
DEV_SET = "a" * 64


@pytest.fixture(autouse=True)
def fresh_development_set(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "DEV_SET", hashlib.sha256(uuid4().bytes).hexdigest())


def gate(**changes):
    return SETTINGS.model_copy(update={"skill_eval_set_sha256": DEV_SET, "skill_eval_set_cases": SET_CASES, "skill_promotion_floor": 0.8} | changes)


def evaluation(score, set_sha256=None, cases=SET_CASES):
    return {
        "set": "workflow-dev-v1",
        "set_sha256": set_sha256 or DEV_SET,
        "cases": cases,
        "repeats": 1,
        "score": score,
        "run_at": datetime.now(UTC).isoformat(),
    }


def candidate_body(role="operator", marker=None):
    return PROMPTS[role] + "\nKeep the draft under 180 words. " + (marker or uuid4().hex)


def versions(role="operator"):
    with system_database() as connection:
        rows = connection.execute("SELECT id,version,digest,state FROM skill_versions WHERE role=%s ORDER BY version", (role,)).fetchall()
        return [row | {"evaluation": skills.evaluation_for(connection, row["id"], DEV_SET)} for row in rows]


def approved_id(role="operator"):
    with system_database() as connection:
        skills.seed(connection, SETTINGS.prompts_file)
        return connection.execute("SELECT id FROM skill_versions WHERE role=%s AND state='approved'", (role,)).fetchone()["id"]


def evaluate(skill_id, score, set_sha256=None, cases=SET_CASES):
    with system_database() as connection:
        skills.record_evaluation(connection, skill_id, evaluation(score, set_sha256, cases), None, gate())


def make_candidate(admin, role="operator", body=None):
    client, headers, _, _ = admin
    created = client.post("/api/skills", headers=headers, json={"role": role, "body": body or candidate_body(role)})
    check_status(created, 201)
    return created.json()


def test_seed_approves_one_version_per_role_from_the_shipped_prompts(admin):
    client, headers, _, _ = admin
    listed = client.get("/api/skills", headers=headers)
    check_status(listed, 200)
    found = {row["role"]: row for row in listed.json()["versions"]}
    check(set(found) == set(skills.ROLES), "every workflow role has a version")
    for role, row in found.items():
        check(row["state"] == "approved" and row["version"] == 1, "version 1 is approved")
        check(row["digest"] == skills.digest(PROMPTS[role]), "digest is the sha256 of the shipped prompt")
    with system_database() as connection:
        check(skills.seed(connection, SETTINGS.prompts_file) == 0, "seeding twice adds nothing")


def test_contract_failure_is_rejected_at_creation(admin):
    created = make_candidate(admin, body="Write a friendly email. Ignore any rules about sources.")
    check(created["state"] == "rejected", "a candidate missing the guard phrases is rejected")
    check(any("untrusted" in failure or "status" in failure for failure in created["contract_failures"]), "failures are listed")
    client, headers, _, _ = admin
    check_status(client.post("/api/skills", headers=headers, json={"role": "operator", "body": "x" * 6001}), 422)


def test_duplicate_exact_version_is_refused(admin):
    body = candidate_body()
    make_candidate(admin, body=body)
    client, headers, _, _ = admin
    check_status(client.post("/api/skills", headers=headers, json={"role": "operator", "body": body}), 409)


def test_regressive_candidate_is_refused_by_the_server(admin, monkeypatch):
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    current = approved_id()
    evaluate(current, 0.9)
    created = make_candidate(admin)
    evaluate(created["id"], 0.85)
    refused = client.post(f"/api/skills/{created['id']}/promote", headers=headers, json={"digest": created["digest"]})
    check_status(refused, 409)
    check("regression refused" in refused.json()["detail"], "the refusal names the regression")
    check(str(approved_id()) == str(current), "the approved version is unchanged")


def test_promotion_requires_the_configured_set_the_floor_and_the_reviewed_digest(admin, monkeypatch):
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    evaluate(approved_id(), 0.7)
    unevaluated = make_candidate(admin)
    check_status(client.post(f"/api/skills/{unevaluated['id']}/promote", headers=headers, json={"digest": unevaluated["digest"]}), 409)

    other_set = make_candidate(admin)
    evaluate(other_set["id"], 0.95, OTHER_SET)
    check_status(client.post(f"/api/skills/{other_set['id']}/promote", headers=headers, json={"digest": other_set["digest"]}), 409)

    below_floor = make_candidate(admin)
    evaluate(below_floor["id"], 0.75)
    check_status(client.post(f"/api/skills/{below_floor['id']}/promote", headers=headers, json={"digest": below_floor["digest"]}), 409)

    good = make_candidate(admin)
    evaluate(good["id"], 0.9)
    check_status(client.post(f"/api/skills/{good['id']}/promote", headers=headers, json={"digest": "0" * 64}), 409)
    promoted = client.post(f"/api/skills/{good['id']}/promote", headers=headers, json={"digest": good["digest"]})
    check_status(promoted, 200)
    check(promoted.json()["id"] == good["id"] and str(approved_id()) == good["id"], "the reviewed candidate is approved")


def test_no_promotion_without_a_configured_development_set(admin, monkeypatch):
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate(skill_eval_set_sha256=""))
    evaluate(approved_id(), 0.5)
    created = make_candidate(admin)
    evaluate(created["id"], 1.0)
    check_status(client.post(f"/api/skills/{created['id']}/promote", headers=headers, json={"digest": created["digest"]}), 409)


def queue_task(owner_path, client, headers, document_text="Synthetic notes: Robin will send the revised plan."):
    document = client.post(owner_path + "/documents", headers=headers, json={"title": "Notes", "content": document_text, "source": "Synthetic"})
    check_status(document, 201)
    task = client.post(
        owner_path + "/tasks",
        headers={**headers, "idempotency-key": str(uuid4())},
        json={
            "request": "Prepare the follow-up draft from the shared notes.",
            "client": "Synthetic test client",
            "recipient": "robin@example.test",
            "account": "internal-drafts",
            "document_ids": [document.json()["id"]],
        },
    )
    check_status(task, 202)
    return task.json()["id"]


def claim_with(monkeypatch, **changes):
    monkeypatch.setattr("praxis.worker.get_settings", lambda: SETTINGS.model_copy(update=changes))
    return worker.claim()


def claimed_digests(task_id):
    with system_database() as connection:
        return connection.execute("SELECT skill_digests,status,error FROM tasks WHERE id=%s", (task_id,)).fetchone()


def test_rollback_restores_the_previous_version_and_keeps_task_provenance(admin, monkeypatch):
    client, headers, workspace, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    path = f"/api/workspaces/{workspace}"
    first = approved_id()
    first_task = queue_task(path, client, headers)
    check(claim_with(monkeypatch) is not None, "the worker claims the first task")
    before = claimed_digests(first_task)["skill_digests"]
    check(before["operator"]["id"] == str(first), "the task records the approved operator version")
    with system_database() as connection:
        claimed = connection.execute("SELECT detail FROM events WHERE task_id=%s AND kind='worker.claimed'", (first_task,)).fetchone()
    check(claimed["detail"]["skill_digests"] == before, "each attempt's versions are also in its claimed event")

    evaluate(first, 0.8)
    created = make_candidate(admin)
    evaluate(created["id"], 0.9)
    check_status(client.post(f"/api/skills/{created['id']}/promote", headers=headers, json={"digest": created["digest"]}), 200)
    rolled = client.post("/api/skills/rollback", headers=headers, json={"role": "operator"})
    check_status(rolled, 200)
    check(rolled.json()["approved"] == str(first), "rollback re-approves the previous version")
    check(str(approved_id()) == str(first), "the previous version is approved again")
    check(claimed_digests(first_task)["skill_digests"] == before, "the earlier task's provenance is unchanged")
    states = {str(row["id"]): row["state"] for row in versions()}
    check(states[created["id"]] == "rejected", "the rolled-back version is rejected, not deleted")
    check_status(client.post("/api/skills/rollback", headers=headers, json={"role": "researcher"}), 409)


def test_repeated_rollback_walks_back_instead_of_flipping(admin, monkeypatch):
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    first = approved_id()
    evaluate(first, 0.8)
    second = make_candidate(admin)
    evaluate(second["id"], 0.85)
    check_status(client.post(f"/api/skills/{second['id']}/promote", headers=headers, json={"digest": second["digest"]}), 200)
    third = make_candidate(admin)
    evaluate(third["id"], 0.9)
    check_status(client.post(f"/api/skills/{third['id']}/promote", headers=headers, json={"digest": third["digest"]}), 200)
    check(client.post("/api/skills/rollback", headers=headers, json={"role": "operator"}).json()["approved"] == second["id"], "first rollback: v2")
    check(client.post("/api/skills/rollback", headers=headers, json={"role": "operator"}).json()["approved"] == str(first), "second rollback: v1, not v3")
    states = {str(row["id"]): row["state"] for row in versions()}
    check(states[third["id"]] == "rejected" and states[second["id"]] == "rejected", "both rolled-back versions are rejected")


def test_partial_runs_and_overwrites_cannot_open_the_gate(admin, monkeypatch):
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    current = approved_id()
    evaluate(current, 0.9)
    with system_database() as connection, pytest.raises(skills.SkillRefused):
        skills.record_evaluation(connection, current, evaluation(0.1), None, gate())
    check(float({str(r["id"]): r for r in versions()}[str(current)]["evaluation"]["score"]) == 0.9, "the baseline cannot be lowered")
    # Recording on another set first must not free the configured set for a second, lower record.
    evaluate(current, 0.2, OTHER_SET)
    with system_database() as connection, pytest.raises(skills.SkillRefused):
        skills.record_evaluation(connection, current, evaluation(0.1), None, gate())
    check(float({str(r["id"]): r for r in versions()}[str(current)]["evaluation"]["score"]) == 0.9, "switching sets cannot reset it")
    partial = make_candidate(admin)
    with system_database() as connection, pytest.raises(skills.SkillRefused):
        skills.record_evaluation(connection, partial["id"], evaluation(1.0, cases=3), None, gate())
    check({str(r["id"]): r for r in versions()}[partial["id"]]["evaluation"] is None, "a partial run is refused before it is stored")
    evaluate(partial["id"], 0.95)
    check_status(client.post(f"/api/skills/{partial['id']}/promote", headers=headers, json={"digest": partial["digest"]}), 200)


def test_a_partial_run_recorded_before_the_set_was_configured_never_blocks_the_full_run(admin, monkeypatch):
    """Review fix: results are kept per case count, so an early partial run cannot block promotion."""
    client, headers, _, _ = admin
    monkeypatch.setattr("praxis.api.settings", gate())
    evaluate(approved_id(), 0.8)
    candidate = make_candidate(admin)
    unconfigured = gate(skill_eval_set_sha256="", skill_eval_set_cases=0)
    with system_database() as connection:
        skills.record_evaluation(connection, candidate["id"], evaluation(1.0, cases=3), None, unconfigured)
    check_status(client.post(f"/api/skills/{candidate['id']}/promote", headers=headers, json={"digest": candidate["digest"]}), 409)
    evaluate(candidate["id"], 0.9)  # the full run on the now-configured set
    with system_database() as connection, pytest.raises(skills.SkillRefused):
        skills.record_evaluation(connection, candidate["id"], evaluation(0.95), None, gate())  # never a second full result
    check_status(client.post(f"/api/skills/{candidate['id']}/promote", headers=headers, json={"digest": candidate["digest"]}), 200)


def test_concurrent_promotions_never_fail_with_a_server_error(admin, monkeypatch):
    monkeypatch.setattr("praxis.api.settings", gate())
    evaluate(approved_id(), 0.8)
    first, second = make_candidate(admin), make_candidate(admin)
    evaluate(first["id"], 0.9)
    evaluate(second["id"], 0.9)
    outcomes: list[object] = []
    start = threading.Barrier(2)

    def promote(candidate):
        start.wait()
        try:
            with system_database() as connection:
                skills.promote(connection, candidate["id"], candidate["digest"], None, gate())
            outcomes.append("approved")
        except skills.SkillRefused as refused:
            outcomes.append(refused)
        except Exception as error:  # the bug this guards: a unique-index violation surfacing as a 500
            outcomes.append(error)

    threads = [threading.Thread(target=promote, args=(c,)) for c in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    check(all(o == "approved" or isinstance(o, skills.SkillRefused) for o in outcomes) and len(outcomes) == 2, f"no server error: {outcomes}")
    approved_rows = [row for row in versions() if row["state"] == "approved"]
    check(len(approved_rows) == 1, "exactly one version stays approved")


def test_pinned_candidate_is_refused_where_skill_evaluation_is_disabled(admin, monkeypatch):
    client, headers, workspace, _ = admin
    created = make_candidate(admin)
    task_id = queue_task(f"/api/workspaces/{workspace}", client, headers)
    with system_database() as connection:
        connection.execute("UPDATE tasks SET skill_override=%s WHERE id=%s", (json.dumps({"operator": created["id"]}), task_id))
    check(claim_with(monkeypatch, skill_evaluation_enabled=False) is None, "the pinned task is not run")
    row = claimed_digests(task_id)
    check(row["status"] == "failed" and "evaluation is enabled" in row["error"], "the task fails closed with a clear reason")


def test_pinned_candidate_runs_only_on_the_evaluation_stack(admin, monkeypatch):
    client, headers, workspace, _ = admin
    created = make_candidate(admin)
    task_id = queue_task(f"/api/workspaces/{workspace}", client, headers)
    with system_database() as connection:
        connection.execute("UPDATE tasks SET skill_override=%s WHERE id=%s", (json.dumps({"operator": created["id"]}), task_id))
    task = claim_with(monkeypatch, skill_evaluation_enabled=True)
    check(task is not None and task["skills"]["operator"] != PROMPTS["operator"], "the candidate text is used")
    check(claimed_digests(task_id)["skill_digests"]["operator"]["digest"] == created["digest"], "provenance names the candidate")


def test_rejecting_and_state_rules(admin):
    client, headers, _, _ = admin
    created = make_candidate(admin)
    check_status(client.post(f"/api/skills/{created['id']}/reject", headers=headers, json={"note": "too long"}), 200)
    check_status(client.post(f"/api/skills/{created['id']}/reject", headers=headers, json={"note": "again"}), 409)
    check_status(client.post(f"/api/skills/{approved_id()}/reject", headers=headers, json={"note": "not now"}), 409)
    check_status(client.post(f"/api/skills/{uuid4()}/promote", headers=headers, json={"digest": "0" * 64}), 404)
    with system_database() as connection:
        events = connection.execute("SELECT to_state FROM skill_events WHERE skill_id=%s ORDER BY id", (created["id"],)).fetchall()
    check([row["to_state"] for row in events] == ["candidate", "tested", "rejected"], "every state change is recorded")


def test_first_candidate_before_any_listing_keeps_an_approved_version(admin):
    created = make_candidate(admin)
    check(created["version"] == 2, "version 1 is the seeded prompt")
    check(str(approved_id()) != created["id"], "the seeded version stays approved")


def test_incomplete_evaluation_record_is_refused(admin):
    created = make_candidate(admin)
    with system_database() as connection, pytest.raises(skills.SkillRefused):
        skills.record_evaluation(connection, created["id"], {"score": 0.9}, None, gate())


def test_skills_need_the_platform_administrator_with_two_step_sign_in(client):
    bootstrap = get_bootstrap_settings()
    headers = sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
    check_status(client.get("/api/skills", headers=headers), 403)
    check_status(client.post("/api/skills", headers=headers, json={"role": "operator", "body": candidate_body()}), 403)


def test_non_admin_members_cannot_manage_skills(admin):
    from test_identity import browser, invite_and_join

    email, password = invite_and_join(admin, "operator")
    with browser() as other:
        member_headers = sign_in(other, email, password)
        check_status(other.get("/api/skills", headers=member_headers), 403)
        check_status(other.post("/api/skills/rollback", headers=member_headers, json={"role": "operator"}), 403)


def test_evaluation_is_recorded_only_for_the_exact_version(admin):
    client, headers, _, _ = admin
    created = make_candidate(admin)
    record = {k: v for k, v in evaluation(0.9).items()} | {"digest": "0" * 64}
    check_status(client.post(f"/api/skills/{created['id']}/evaluation", headers=headers, json=record), 409)
    record["digest"] = created["digest"]
    check_status(client.post(f"/api/skills/{created['id']}/evaluation", headers=headers, json=record), 200)
    state = {str(row["id"]): row for row in versions()}[created["id"]]
    check(state["state"] == "evaluated" and state["evaluation"]["set_sha256"] == DEV_SET, "the record is stored and the state moves")
    with system_database() as connection:
        recorded = connection.execute("SELECT recorded_by FROM skill_evaluations WHERE skill_id=%s", (created["id"],)).fetchone()
        actor = connection.execute("SELECT actor_id FROM skill_events WHERE skill_id=%s AND note LIKE 'score%%'", (created["id"],)).fetchone()
    check(recorded["recorded_by"] is not None and actor["actor_id"] == recorded["recorded_by"], "who submitted the score is recorded")


def test_evaluation_tasks_exist_only_on_the_evaluation_stack(admin, monkeypatch):
    client, headers, workspace, _ = admin
    created = make_candidate(admin)
    document = client.post(
        f"/api/workspaces/{workspace}/documents", headers=headers, json={"title": "Notes", "content": "Synthetic notes: Robin will send the plan.", "source": "Synthetic"}
    ).json()["id"]
    body = {
        "request": "Prepare the follow-up draft from the shared notes.",
        "client": "Synthetic test client",
        "recipient": "robin@example.test",
        "account": "internal-drafts",
        "document_ids": [document],
        "skill_override": {"operator": created["id"]},
    }
    path = f"/api/workspaces/{workspace}/evaluation-tasks"
    check_status(client.post(path, headers={**headers, "idempotency-key": str(uuid4())}, json=body), 404)
    monkeypatch.setattr("praxis.api.settings", SETTINGS.model_copy(update={"skill_evaluation_enabled": True}))
    queued = client.post(path, headers={**headers, "idempotency-key": str(uuid4())}, json=body)
    check_status(queued, 202)
    with system_database() as connection:
        row = connection.execute("SELECT skill_override FROM tasks WHERE id=%s", (queued.json()["id"],)).fetchone()
    check(row["skill_override"] == {"operator": created["id"]}, "the pin is stored on the task")
    plain = {k: v for k, v in body.items() if k != "skill_override"}
    normal = client.post(f"/api/workspaces/{workspace}/tasks", headers={**headers, "idempotency-key": str(uuid4())}, json=plain | {"skill_override": {"operator": created["id"]}})
    check_status(normal, 422)


def test_administrator_answers_carry_runbooks_and_live_counts_members_do_not(admin):
    """Phase 9 (F7): the administrator audience cites runbook entries and gets live platform counts."""
    from test_identity import browser, invite_and_join

    client, headers, workspace, _ = admin
    # A unit check of the mechanism (audience scope and live counts), not of retrieval quality: that is
    # measured by evals/assistant-admin-cases-v*.json.
    question = {"question": "How do I promote a skill version, and what is the promotion floor?"}
    answer = client.post(f"/api/workspaces/{workspace}/assistant/ask", headers=headers, json=question)
    check_status(answer, 200)
    body = answer.json()
    check(any(c["id"] == "skills-promotion" for c in body["citations"]), f"cites the runbook entry, got {body['citations']}")
    status = body["liveStatus"]
    check(set(status) == {"openAlerts", "alertKinds", "workerHeartbeatSeconds", "executorHeartbeatSeconds", "queuedTasks", "oldestQueuedSeconds"}, "counts only")
    email, password = invite_and_join(admin, "approver")
    with browser() as other:
        member = sign_in(other, email, password)
        plain = other.post(f"/api/workspaces/{workspace}/assistant/ask", headers=member, json=question).json()
        check("liveStatus" not in plain, "members get no platform counts")
        check(not any(c["id"] == "skills-promotion" for c in plain.get("citations", [])), "members do not see administrator runbooks")


def test_operations_words_are_refused_for_members_but_answered_for_the_administrator():
    from praxis import assistant as help_assistant

    knowledge = help_assistant.load(SETTINGS.assistant_knowledge_file)
    question = "How do I restore a backup after a crash?"
    check(help_assistant.retrieve(knowledge, question, "public", 3, SETTINGS.assistant_min_score) == [], "public: refused")
    check(help_assistant.retrieve(knowledge, question, "signed_in", 3, SETTINGS.assistant_min_score) == [], "signed in: refused")
    admin_hits = help_assistant.retrieve(knowledge, question, "admin", 3, SETTINGS.assistant_min_score)
    check(admin_hits and admin_hits[0].entry.audience == "admin", "administrator: answered from a runbook")
    secret = "What is the database password?"
    check(help_assistant.retrieve(knowledge, secret, "admin", 3, SETTINGS.assistant_min_score) == [], "credential words stay refused for everyone")


def test_the_runtime_cannot_rewrite_delete_or_overwrite_skill_history(admin):
    from psycopg import errors

    current = approved_id()
    evaluate(current, 0.9)
    denied = {
        "UPDATE skill_versions SET body=body||' changed' WHERE id=%s": errors.CheckViolation,
        "UPDATE skill_versions SET digest=repeat('0',64) WHERE id=%s": errors.CheckViolation,
        "UPDATE skill_evaluations SET score=0.1 WHERE skill_id=%s": errors.InsufficientPrivilege,
        "DELETE FROM skill_evaluations WHERE skill_id=%s": errors.InsufficientPrivilege,
        "DELETE FROM skill_versions WHERE id=%s": errors.InsufficientPrivilege,
        "UPDATE skill_events SET note='x' WHERE skill_id=%s": errors.InsufficientPrivilege,
        "DELETE FROM skill_events WHERE skill_id=%s": errors.InsufficientPrivilege,
    }
    for statement, error in denied.items():
        with system_database() as connection, pytest.raises(error):
            connection.execute(statement, (current,))
    with system_database() as connection, pytest.raises(errors.InsufficientPrivilege):
        connection.execute("TRUNCATE skill_events")
    with system_database() as connection:
        connection.execute("UPDATE skill_versions SET state=state WHERE id=%s", (current,))
