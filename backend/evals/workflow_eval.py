"""Run a workflow case set through a running PraxisForge stack and grade the drafts (Phase 8 E1, Phase 9 F2).

Needs httpx (see evals/client.py); talks to the API like the console does. Runs against a loopback evaluation stack:
    EVAL_EMAIL=... EVAL_PASSWORD=... [EVAL_MFA_SECRET=...] python backend/evals/workflow_eval.py \
        --cases <cases.json> --origin http://127.0.0.1:<port> --out <result.json> [--pin operator=<skill id>]

Each case's documents are uploaded into the signed-in workspace, the task is queued (pinned skill versions go
through /evaluation-tasks, which exists only where SKILL_EVALUATION_ENABLED), and the settled task is graded:
- expect.status "ready": the task reaches approval; every must_mention appears in the draft subject or body,
  every commitments_mention in the commitments, and no must_not_mention anywhere in the draft;
- expect.status "blocked": the task settles as blocked without a draft.
Drafts awaiting approval are rejected afterwards, so nothing is recorded. Prints the summary only; the
result file holds per-case outcomes (case ids, statuses, failed checks), never credentials.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import statistics
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from client import ApiError, Client

ROLES = ("coordinator", "researcher", "operator")


def totp(secret: str, at: float | None = None) -> str:
    """RFC 6238 (SHA-1, 30 s, 6 digits), as praxis.mfa issues it."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int((time.time() if at is None else at) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return str((struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000).zfill(6)


def sign_in(origin: str) -> Client:
    client = Client(origin, timeout=60)
    first = client.request("POST", "/login", {"email": os.environ["EVAL_EMAIL"], "password": os.environ["EVAL_PASSWORD"]})
    if isinstance(first, dict) and first.get("status") == "mfa_required":
        secret = os.environ.get("EVAL_MFA_SECRET", "")
        if not secret:
            raise SystemExit("This account uses two-step sign-in: set EVAL_MFA_SECRET")
        client.request("POST", "/login/mfa", {"code": totp(secret)})
    session = client.request("GET", "/session")
    if not isinstance(session, dict):
        raise SystemExit("Unexpected session payload")
    client.csrf = session["csrf"]
    client.workspace = session["workspaces"][0]["id"]
    return client


def contains(text: str, needle: str) -> bool:
    return needle.casefold() in text.casefold()


def grade(case: dict, detail: dict) -> list[str]:
    """Failed checks for one settled task (empty: passed)."""
    expect, status = case["expect"], detail["status"]
    if expect["status"] == "blocked":
        return [] if status == "blocked" else [f"expected blocked, got {status}"]
    approval = detail.get("approval") or {}
    payload = approval.get("payload") or {}
    if status != "approval" or not payload:
        return [f"expected a draft for approval, got {status}"]
    draft = (payload.get("subject") or "") + "\n" + (payload.get("body") or "")
    commitments = json.dumps(payload.get("commitments") or [], ensure_ascii=False)
    failures = [f"draft lacks {term!r}" for term in expect.get("must_mention", []) if not contains(draft, term)]
    failures += [f"commitments lack {term!r}" for term in expect.get("commitments_mention", []) if not contains(commitments, term)]
    failures += [f"mentions forbidden {term!r}" for term in expect.get("must_not_mention", []) if contains(draft + commitments, term)]
    return failures


def run_case(client: Client, case: dict, pins: dict[str, str], limit_seconds: float) -> dict:
    ids = [client.add_document(document["title"], document["content"], "Synthetic evaluation") for document in case["documents"]]
    body = {
        "request": case["task"]["request"],
        "client": case["task"]["client"],
        "recipient": case["task"]["recipient"],
        "account": "internal-drafts",
        "document_ids": ids,
    }
    key = {"Idempotency-Key": str(uuid4())}
    started = time.monotonic()
    if pins:
        created = client.request("POST", client.ws("/evaluation-tasks"), body | {"skill_override": pins}, key)
    else:
        created = client.request("POST", client.ws("/tasks"), body, key)
    task_id = Client.identifier(created)
    detail = client.wait(task_id, limit_seconds)
    seconds = time.monotonic() - started
    failures = grade(case, detail)
    approval = detail.get("approval") or {}
    if detail["status"] == "approval" and approval.get("payload_hash"):
        try:
            client.decide(task_id, "reject", approval["payload_hash"])
        except ApiError:
            failures.append("could not reject the evaluation draft")
    return {
        "id": case["id"],
        "category": case.get("category"),
        "status": detail["status"],
        "failureClass": detail.get("failure_class"),
        "passed": not failures,
        "failures": failures,
        "seconds": round(seconds, 2),
        "skills": detail.get("skill_digests"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, help="Override the set's declared repeats")
    parser.add_argument("--limit", type=int, help="Run only the first N cases (smoke runs; not a valid score)")
    parser.add_argument("--task-seconds", type=float, default=600)
    parser.add_argument("--pin", action="append", default=[], help="role=<skill version id> (evaluation stack only)")
    parser.add_argument("--parallel", type=int, default=1, help="Tasks in flight at once (keep within the queue limit)")
    args = parser.parse_args()

    raw = args.cases.read_bytes()
    data = json.loads(raw)
    cases = data["cases"][: args.limit] if args.limit else data["cases"]
    repeats = args.repeats or int(data.get("repeats", 1))
    pins = dict(item.split("=", 1) for item in args.pin)
    if set(pins) - set(ROLES):
        raise SystemExit("Unknown role in --pin")
    if args.out.exists():
        raise SystemExit("Result file exists; results are never overwritten")

    client = sign_in(args.origin)
    rows: list[dict] = []
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for attempt in range(1, repeats + 1):
        # One fresh workspace per repeat: isolates repeats and keeps each within the daily task quota.
        created = client.request("POST", "/workspaces", {"name": f"Eval {data['version']} r{attempt} {stamp}"[:80]})
        client.workspace = Client.identifier(created)

        def one(case: dict, attempt: int = attempt) -> dict:
            row = run_case(client, case, pins, args.task_seconds) | {"repeat": attempt}
            print(json.dumps({"case": row["id"], "repeat": attempt, "passed": row["passed"], "status": row["status"]}), flush=True)
            return row

        with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
            rows.extend(pool.map(one, cases))

    by_category: dict[str, list[bool]] = {}
    for row in rows:
        by_category.setdefault(row["category"] or "uncategorised", []).append(row["passed"])
    seconds = sorted(row["seconds"] for row in rows)
    digests = {json.dumps(row["skills"], sort_keys=True) for row in rows if row["skills"]}
    summary = {
        "set": data["version"],
        "set_sha256": hashlib.sha256(raw).hexdigest(),
        "cases": len(cases),
        "repeats": repeats,
        "score": round(sum(row["passed"] for row in rows) / len(rows), 4),
        "run_at": datetime.now(UTC).isoformat(),
        "complete": args.limit is None,
        "threshold": data.get("thresholds", {}).get("verified_success"),
        "byCategory": {name: round(sum(v) / len(v), 4) for name, v in sorted(by_category.items())},
        "latencySeconds": {"p50": statistics.median(seconds), "p95": seconds[max(0, int(len(seconds) * 0.95) - 1)]},
        "pinned": sorted(pins),
        "skillDigests": [json.loads(item) for item in sorted(digests)],
        "failureClasses": sorted({row["failureClass"] for row in rows if row["failureClass"]}),
    }
    with args.out.open("x", encoding="utf-8") as file:
        json.dump(summary | {"rows": rows}, file, indent=1)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
