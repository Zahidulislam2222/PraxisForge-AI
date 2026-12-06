"""P3-08: the deterministic receipt check agrees with the core's own approval binding."""

import copy

import pytest
from helpers import check

from praxis import receipt_check
from praxis.security import payload_hash

SOURCE = "22222222-2222-4222-8222-222222222222"
ARTIFACT = {
    "workspace_id": "33333333-3333-4333-8333-333333333333",
    "actor_id": "44444444-4444-4444-8444-444444444444",
    "task_id": "11111111-1111-4111-8111-111111111111",
    "expires_at": "2026-12-05T12:00:00+00:00",
    "subject": "Synthetic follow-up",
    "body": "A source-backed draft for verification. Ünïcode stays canonical.",
    "recipient": "reviewer@example.test",
    "account": "internal-drafts",
    "operation": "record_draft_and_commitments",
    "commitments": ["Review the agreed next step."],
    "source_ids": [SOURCE],
    "source_hashes": {SOURCE: "a" * 64},
}


def test_valid_receipt_matches_the_core_hash():
    result = receipt_check.handler({"artifact": ARTIFACT, "payload_hash": payload_hash(ARTIFACT)})
    check(result == {"valid": True, "reasons": [], "payload_hash": payload_hash(ARTIFACT)}, f"valid receipt accepted: {result}")


@pytest.mark.parametrize(
    "change, reason",
    [
        (lambda a: a.update(body="Changed after approval"), "payload_hash does not match the artifact"),
        (lambda a: a.update(account="gmail"), "account is not the internal drafts account"),
        (lambda a: a.update(operation="send_email"), "operation is not allowed"),
        (lambda a: a.update(recipient="ab"), "recipient length is outside the task contract"),
        (lambda a: a.update(task_id="task-1"), "task_id is not a UUID"),
        (lambda a: a.update(source_hashes={}), "source_hashes must give one sha256 per cited source"),
        (lambda a: a.update(source_ids=[]), "source_ids must be a non-empty list of UUIDs"),
        (lambda a: a.update(commitments="one"), "commitments must be a list of text"),
        (lambda a: a.pop("subject"), "subject missing"),
        (lambda a: a.update(expires_at="tomorrow"), "expires_at is not a timezone-aware ISO time"),
        (lambda a: a.update(expires_at="2026-12-05T12:00:00"), "expires_at is not a timezone-aware ISO time"),
        (lambda a: a.update(approved_by="someone"), "fields outside the approval contract: approved_by"),
    ],
)
def test_tampered_or_malformed_receipts_are_rejected(change, reason):
    original_hash = payload_hash(ARTIFACT)
    artifact = copy.deepcopy(ARTIFACT)
    change(artifact)
    result = receipt_check.handler({"artifact": artifact, "payload_hash": original_hash})
    check(not result["valid"] and reason in result["reasons"], f"{reason!r} reported: {result}")


def test_artifacts_the_core_accepts_are_never_stricter_rejected():
    # The task contract allows any 3-254 character recipient and the model may report no commitments.
    artifact = {**copy.deepcopy(ARTIFACT), "recipient": "ops@localhost", "commitments": []}
    result = receipt_check.handler({"artifact": artifact, "payload_hash": payload_hash(artifact)})
    check(result["valid"], f"core-valid artifact accepted: {result}")


def test_bad_events_never_raise():
    for event in (None, [], "x", {"artifact": "x"}, {"artifact": ARTIFACT, "payload_hash": "zz"}, {"pad": "x" * 70000}):
        result = receipt_check.handler(event)
        check(result["valid"] is False and result["reasons"], f"rejected without raising: {event!r:.40}")
