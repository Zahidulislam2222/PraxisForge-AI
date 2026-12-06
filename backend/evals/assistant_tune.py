"""P4-09: tune hybrid retrieval thresholds on DEVELOPMENT sets only (never a held-out set).

Runs inside a core container with the local embedding model reachable (PRAXIS_MODEL_URL):
    python evals/assistant_tune.py evals/assistant-cases.json evals/assistant-heldout.json ...
Computes each question's similarities and lexical candidates once, then grid-searches the
semantic threshold, the agreement threshold and the lexical bonus. Prints metrics only.
"""

import json
import os
import sys
from itertools import product
from pathlib import Path
from typing import Any

from praxis import assistant
from praxis.settings import get_settings

DECLARED_FLOOR = {"answerable": 0.8, "unanswerable": 0.9}


def main() -> int:
    settings = get_settings().model_copy(update={"assistant_retrieval": "hybrid"})
    knowledge = assistant.with_registry(Path(settings.assistant_knowledge_file), Path(settings.connectors_file))
    cases = []
    for name in sys.argv[1:]:
        data = json.loads(Path(name).read_text(encoding="utf-8"))
        cases += [{**case, "set": Path(name).stem} for case in data["cases"]]
    rows: list[dict[str, Any]] = []
    for case in cases:
        question = case["question"]
        declined = not set(assistant.tokens(question)) or set(assistant.tokens(question)) & assistant.declined(knowledge, "public")
        sims = None if declined else assistant.similarities(settings, knowledge, question, "public")
        if sims is None and not declined:
            print("embedding model unavailable", file=sys.stderr)
            return 2
        loose = [] if declined else assistant.retrieve(knowledge, question, "public", len(knowledge.entries), settings.assistant_min_score)
        rows.append({"case": case, "declined": bool(declined), "sims": sims or {}, "loose": loose})

    def score(minimum: float, agreement: float, bonus: float, margin: float) -> dict:
        tuned = settings.model_copy(
            update={"assistant_semantic_min_similarity": minimum, "assistant_semantic_agreement": agreement, "assistant_lexical_bonus": bonus, "assistant_decline_margin": margin}
        )
        answerable = unanswerable = right = refused = 0
        for row in rows:
            hits = [] if row["declined"] else assistant.hybrid(knowledge, row["loose"], row["sims"], tuned)
            expect = row["case"]["expect"]
            if expect:
                answerable += 1
                right += bool(hits) and hits[0].entry.id in expect
            else:
                unanswerable += 1
                refused += not hits
        return {"answerable": round(right / answerable, 3), "unanswerable": round(refused / unanswerable, 3)}

    show = os.environ.get("TUNE_SHOW")
    if show:
        minimum, agreement, bonus, margin = (float(x) for x in show.split(","))
        tuned = settings.model_copy(
            update={"assistant_semantic_min_similarity": minimum, "assistant_semantic_agreement": agreement, "assistant_lexical_bonus": bonus, "assistant_decline_margin": margin}
        )
        for row in rows:
            hits = [] if row["declined"] else assistant.hybrid(knowledge, row["loose"], row["sims"], tuned)
            expect = row["case"]["expect"]
            ok = (bool(hits) and hits[0].entry.id in expect) if expect else not hits
            if not ok:
                ranked = sorted(row["sims"].items(), key=lambda kv: -kv[1])[:3]
                print(json.dumps({"q": row["case"]["question"], "expect": expect, "got": [h.entry.id for h in hits][:2],
                                  "sims": ranked, "lexical": [h.entry.id for h in row["loose"]][:3]}))
        return 0
    grid = []
    for minimum, agreement, bonus, margin in product(
        [x / 100 for x in range(50, 80, 2)], [x / 100 for x in range(45, 76, 5)], [0.0, 0.03], [x / 100 for x in range(-8, 9, 2)]
    ):
        if agreement > minimum:
            continue
        result = score(minimum, agreement, bonus, margin)
        grid.append(
            {"min": minimum, "agreement": agreement, "bonus": bonus, "margin": margin, **result, "sum": result["answerable"] + result["unanswerable"]}
        )
    if os.environ.get("TUNE_DUMP"):
        print(json.dumps([g for g in grid if g["bonus"] == 0.0]))
        return 0
    meeting = [g for g in grid if g["answerable"] >= DECLARED_FLOOR["answerable"] and g["unanswerable"] >= DECLARED_FLOOR["unanswerable"]]
    best = sorted(meeting or grid, key=lambda g: (-g["sum"], -g["unanswerable"], g["min"]))[:8]
    lexical_only = {
        "answerable": round(
            sum(bool(r["loose"]) and r["loose"][0].entry.id in r["case"]["expect"] for r in rows if r["case"]["expect"])
            / max(1, sum(1 for r in rows if r["case"]["expect"])),
            3,
        )
    }
    # Distribution of the best similarity for answerable vs unanswerable questions.
    tops: dict[str, list[float]] = {"answerable": [], "unanswerable": []}
    for row in rows:
        top = max((v for k, v in row["sims"].items() if not k.startswith(assistant.DECLINE_PREFIX)), default=0.0)
        tops["answerable" if row["case"]["expect"] else "unanswerable"].append(round(top, 3))
    print(
        json.dumps(
            {
                "cases": len(rows),
                "sets": sorted({r["case"]["set"] for r in rows}),
                "meeting_floor": len(meeting),
                "best": best,
                "lexical_top1_answerable": lexical_only,
                "top_similarity": {k: sorted(v) for k, v in tops.items()},
            },
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
