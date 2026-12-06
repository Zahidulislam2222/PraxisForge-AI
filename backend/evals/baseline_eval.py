"""Phase 10 G3: a non-LLM baseline on the frozen workflow set, scored by the same grader as the agent
pipeline (workflow_eval.grade), so the Phase 8 E1 result has a reference point.

The baseline is fixed before it is run (no tuning on the set, which is spent):
- draft: subject "<client>: follow-up"; body greets the recipient and quotes every evidence sentence
  in order (a template mail-merge of the evidence, no rewriting, no selection);
- commitments: every evidence sentence matching the whole word "will", "by" or "due", any case
  (the COMMITMENT pattern below; deterministic extraction);
- it never blocks: a template cannot judge whether the evidence supports the request.
Deterministic, offline, no model and no network. Prints a JSON report; writes it with --out. It imports
the grader from workflow_eval, whose client needs httpx installed:

    uv run --no-project --python 3.14 --with httpx==0.28.1 -- python evals/baseline_eval.py --cases evals/workflow-cases-v1.json --out <report.json>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from workflow_eval import grade

COMMITMENT = re.compile(r"\b(will|by|due)\b", re.IGNORECASE)


def sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]


def baseline(case: dict) -> dict:
    task = case["task"]
    evidence = [sentence for document in case["documents"] for sentence in sentences(document["content"])]
    first_name = task["recipient"].split("@", 1)[0].split(".", 1)[0].capitalize()
    body = f"Hi {first_name},\n\n" + "\n".join(evidence) + "\n\nBest regards"
    commitments = [{"description": sentence} for sentence in evidence if COMMITMENT.search(sentence)]
    return {"status": "approval", "approval": {"payload": {"subject": f"{task['client']}: follow-up", "body": body, "commitments": commitments}}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    raw = args.cases.read_bytes()
    data = json.loads(raw)
    rows = []
    for case in data["cases"]:
        failures = grade(case, baseline(case))
        rows.append({"id": case["id"], "category": case.get("category"), "expect": case["expect"]["status"], "passed": not failures, "failures": failures})
    by_expect: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = by_expect.setdefault(row["expect"], {"cases": 0, "passed": 0})
        bucket["cases"] += 1
        bucket["passed"] += int(row["passed"])
    report = {
        "baseline": "template draft quoting all evidence, deterministic commitment extraction, never blocks",
        "caseFile": args.cases.name,
        "caseSha256": hashlib.sha256(raw).hexdigest(),
        "cases": len(rows),
        "passed": sum(row["passed"] for row in rows),
        "passRate": round(sum(row["passed"] for row in rows) / len(rows), 4) if rows else None,
        "byExpectedStatus": by_expect,
        "rows": rows,
    }
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("cases", "passed", "passRate", "byExpectedStatus")}))


if __name__ == "__main__":
    main()
