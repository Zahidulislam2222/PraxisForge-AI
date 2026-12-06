"""One end-to-end hosted-profile workflow: evidence -> three roles -> exact approval -> receipt.

Usage: python backend/evals/smoke.py <origin> <admin-email-env-file>
The env file is read for the admin login only; nothing from it is printed.
"""

import json
import sys
from pathlib import Path

from client import Client

NOTES = (
    "Weekly sync with Northwind Studio, 2 December. Priya confirmed the brand refresh budget stays at the agreed amount. "
    "Sam will send the revised homepage mockups by Thursday. Priya asked for two headline options and a mobile preview. "
    "Next check-in is Monday at 10:00."
)


def env_value(path: Path, name: str) -> str:
    for line in path.read_text().splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1]
    raise SystemExit("missing " + name)


def main() -> None:
    origin, env_file = sys.argv[1], Path(sys.argv[2])
    api = Client(origin, timeout=60)
    api.login(env_value(env_file, "PRAXIS_ADMIN_EMAIL"), env_value(env_file, "PRAXIS_ADMIN_PASSWORD"))
    document = api.add_document("Northwind weekly sync", NOTES, "Synthetic meeting notes")
    task_id = api.submit(
        "Draft a follow-up email to Priya confirming next steps and record the commitments.", "Northwind Studio", "priya@example.test", [document]
    )
    detail = api.wait(task_id, limit_seconds=600)
    roles = [e["detail"] for e in detail["events"] if e["kind"] == "agent.completed"]
    out = {
        "task": task_id,
        "status": detail["status"],
        "roles": [{k: r.get(k) for k in ("role", "seconds", "route", "model", "input_tokens", "output_tokens", "cost_usd")} for r in roles],
        "fallbacks": [e["detail"] for e in detail["events"] if e["kind"] == "agent.fallback"],
        "error": detail.get("error"),
    }
    if detail["status"] == "approval":
        approval = detail["approval"]
        out["draft_subject"] = approval["payload"]["subject"]
        out["commitments"] = approval["payload"]["commitments"]
        result = api.decide(task_id, "approve", approval["payload_hash"])
        out["decision"] = result
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
