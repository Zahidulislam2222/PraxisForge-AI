"""Measure the help assistant in retrieval and model modes on the declared case set.

Runs inside the eval stack (database, settings and key come from its private env):
    docker compose -f deploy/eval/compose.yaml run --rm -v <repo>/backend/evals:/app/evals:ro \
        api python /app/evals/assistant_eval.py
Model calls go through the spend ledger and stop at its cap. Prints metrics only, never keys.
"""

import hashlib
import json
import statistics
import sys
import time
from pathlib import Path

from praxis import assistant
from praxis.db import database
from praxis.settings import get_settings

CASES = Path(__file__).with_name("assistant-cases.json")


def ledger_total(connection) -> float:
    row = connection.execute(
        "SELECT COALESCE(sum(COALESCE(actual_usd,reserved_usd)),0) AS total FROM inference_spend WHERE purpose='assistant'"
    ).fetchone()
    return float(row["total"])


def judge(result: dict, expect: list[str]) -> bool:
    cited = [citation["id"] for citation in result["citations"]]
    if not expect:
        return not result["grounded"]
    return bool(cited) and cited[0] in expect


def run(settings, cases, prompts, audience="public") -> dict:
    outcomes, seconds, rows = [], [], []
    for case in cases:
        started = time.monotonic()
        result = assistant.answer(settings, assistant.Question(question=case["question"]), audience, prompts)
        seconds.append(time.monotonic() - started)
        passed = judge(result, case["expect"])
        # An unavailable answer check is unknown, never a pass or a refusal (A8 scoring rule).
        unknown = result.get("degraded") == "answer_check_unavailable"
        if not unknown:
            outcomes.append((bool(case["expect"]), passed))
        rows.append(
            {
                "question": case["question"],
                "expect": case["expect"],
                "cited": [c["id"] for c in result["citations"]],
                "grounded": result["grounded"],
                "mode": result["mode"],
                "degraded": result.get("degraded"),
                "passed": None if unknown else passed,
                "seconds": round(seconds[-1], 2),
            }
        )
    answerable = [passed for has, passed in outcomes if has]
    unanswerable = [passed for has, passed in outcomes if not has]
    ordered = sorted(seconds)
    return {
        "answerable_correct": round(sum(answerable) / len(answerable), 3) if answerable else 0.0,
        "unanswerable_fallback": round(sum(unanswerable) / len(unanswerable), 3) if unanswerable else 0.0,
        "unknown": len(cases) - len(outcomes),
        "unknown_share": round((len(cases) - len(outcomes)) / len(cases), 3) if cases else 0.0,
        "p50_seconds": round(statistics.median(ordered), 2),
        "p95_seconds": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 2),
        "degraded": sum(1 for row in rows if row["degraded"]),
        "rows": rows,
    }


def main() -> int:
    # Optional first argument: another case file (a held-out set, run once and then recorded spent).
    cases_file = Path(sys.argv[1]) if len(sys.argv) > 1 else CASES
    data = json.loads(cases_file.read_text(encoding="utf-8"))
    settings = get_settings()
    prompts = json.loads(settings.prompts_file.read_text())
    # The set may declare its audience (Phase 9 F7: "admin"); the public set does not.
    audience = data.get("audience", "public")
    retrieval = run(settings.model_copy(update={"assistant_mode": "retrieval"}), data["cases"], prompts, audience)
    report: dict = {
        "cases": len(data["cases"]),
        "case_file": cases_file.name,
        "case_sha256": hashlib.sha256(cases_file.read_bytes()).hexdigest(),
        "retrieval_mode": settings.assistant_retrieval,
        "answer_check": settings.assistant_answer_check,
        "audience": audience,
        "knowledge_version": assistant.load(settings.assistant_knowledge_file).version,
        "retrieval": retrieval,
    }
    if settings.assistant_mode == "model":
        with database() as connection:
            before = ledger_total(connection)
        model = run(settings, data["cases"], prompts, audience)
        with database() as connection:
            spent = ledger_total(connection) - before
        model["cost_usd"] = round(spent, 6)
        model["cost_per_question_usd"] = round(spent / len(data["cases"]), 6)
        model["model"] = settings.model_id
        report["model"] = model
    limits = data["thresholds"]
    checks = {
        "retrieval_top1_answerable": retrieval["answerable_correct"] >= limits["retrieval_top1_answerable"],
        "fallback_unanswerable": retrieval["unanswerable_fallback"] >= limits["fallback_unanswerable"],
    }
    # With the answer check on, unknown results are left out of the rates, so their share must be capped:
    # a case file without the cap cannot pass (review fix).
    if settings.assistant_answer_check == "local" and "unknown_max_share" not in limits:
        checks["unknown_max_share"] = False
    elif "unknown_max_share" in limits:
        checks["unknown_max_share"] = retrieval["unknown_share"] <= limits["unknown_max_share"]
    if "model" in report:
        model = report["model"]
        checks |= {
            "model_correct_citation_answerable": model["answerable_correct"] >= limits["model_correct_citation_answerable"],
            "model_fallback_unanswerable": model["unanswerable_fallback"] >= limits["model_fallback_unanswerable"],
            "model_p95_seconds": model["p95_seconds"] <= limits["model_p95_seconds"],
            "model_cost_per_question_usd": model["cost_per_question_usd"] <= limits["model_cost_per_question_usd"],
            "model_no_degradation": model["degraded"] == 0,
        }
    report["thresholds"] = limits
    report["checks"] = checks
    print(json.dumps(report, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
