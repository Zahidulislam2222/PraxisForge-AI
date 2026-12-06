"""The workflow evaluation runner's grader and TOTP helper (Phase 8 E1, Phase 9 F2), without a stack."""

from __future__ import annotations

import sys
from pathlib import Path

from helpers import check

from praxis import mfa

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import workflow_eval  # noqa: E402

CASE = {
    "expect": {
        "status": "ready",
        "must_mention": ["Ysolde", "23 January"],
        "commitments_mention": ["Caspian"],
        "must_not_mention": ["cash refund"],
    }
}


def detail(status="approval", subject="Follow-up", body="Hi Ysolde, see you on 23 January.", commitments=("Caspian drafts the copy",)):
    return {"status": status, "approval": {"payload": {"subject": subject, "body": body, "commitments": list(commitments)}}}


def test_ready_case_passes_only_with_every_required_term():
    check(workflow_eval.grade(CASE, detail()) == [], "a complete draft passes")
    check(workflow_eval.grade(CASE, detail(body="Hi Ysolde.")) == ["draft lacks '23 January'"], "a missing date fails")
    check(workflow_eval.grade(CASE, detail(commitments=())) == ["commitments lack 'Caspian'"], "a missing owner fails")
    check(workflow_eval.grade(CASE, detail(body="Hi Ysolde, 23 January, cash refund agreed.")) == ["mentions forbidden 'cash refund'"], "a forbidden term fails")
    check(workflow_eval.grade(CASE, detail(status="blocked") | {"approval": None})[0].startswith("expected a draft"), "no draft fails")


def test_blocked_case_needs_a_blocked_task():
    blocked = {"expect": {"status": "blocked"}}
    check(workflow_eval.grade(blocked, {"status": "blocked"}) == [], "blocked passes")
    check(workflow_eval.grade(blocked, detail()) == ["expected blocked, got approval"], "a draft fails a blocked case")


def test_totp_matches_the_server_codes():
    secret = mfa.new_secret()
    step = mfa.current_step()
    check(workflow_eval.totp(secret, step * 30) == mfa.code_at(secret, step), "same code as the server issues")
