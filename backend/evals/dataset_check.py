"""Phase 10 G2: check the evaluation dataset manifest (datasets.json) against the files.

For every listed set: the file exists, its sha256 matches the manifest, a set whose current hash is
in the ledger is marked spent, a set marked spent names its ledger hash (which must be in the ledger)
or explains in a note why it has none. Leakage: no held-out question or workflow request appears in
any development set or in the maintained knowledge phrases (compared after lower-casing and dropping
punctuation and extra spaces). Prints a JSON report; exit code 1 on any failure.

    python evals/dataset_check.py
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "datasets.json"
LEDGER = HERE / "heldout-ledger.json"
KNOWLEDGE = HERE.parent / "data/assistant-knowledge.json"


def normal(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def questions(data: dict, fields: list[str]) -> list[str]:
    """The question or request texts under the named top-level lists."""
    found = []
    for field in fields:
        for item in data.get(field, []):
            if isinstance(item, str):
                found.append(item)
            elif "question" in item:
                found.append(item["question"])
            elif "task" in item:
                found.append(item["task"]["request"])
    return found


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    spent = {entry["hash"] for entry in json.loads(LEDGER.read_text(encoding="utf-8"))["spent"]}
    problems: list[str] = []
    held_out: dict[str, set[str]] = {}
    development: dict[str, set[str]] = {}
    for item in manifest["sets"]:
        path = HERE / item["file"]
        if not path.is_file():
            problems.append(f"{item['file']}: missing")
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != item["sha256"]:
            problems.append(f"{item['file']}: sha256 differs from the manifest")
        data = json.loads(path.read_text(encoding="utf-8"))
        for split, fields in item["splits"].items():
            texts = {normal(text) for text in questions(data, fields)}
            (held_out if split == "held-out" else development).setdefault(item["file"], set()).update(texts)
        if item["spent"] and item.get("ledgerHash") and item["ledgerHash"] not in spent:
            problems.append(f"{item['file']}: marked spent but its ledger hash is not in the ledger")
        if item["spent"] and not item.get("ledgerHash") and not (item.get("spentNote") or item.get("note")):
            problems.append(f"{item['file']}: marked spent with no ledger hash and no note saying why")
        if digest in spent and not item["spent"]:
            problems.append(f"{item['file']}: its hash is in the ledger, so it must be marked spent")
    phrases = {normal(phrase) for entry in json.loads(KNOWLEDGE.read_text(encoding="utf-8"))["entries"] for phrase in entry.get("phrases", [])}
    dev_texts = set().union(*development.values()) if development else set()
    leaks = []
    for name, texts in held_out.items():
        for text in sorted(texts & dev_texts):
            leaks.append({"set": name, "in": "development set", "text_sha256": hashlib.sha256(text.encode()).hexdigest()[:16]})
        for text in sorted(texts & phrases):
            leaks.append({"set": name, "in": "knowledge phrases", "text_sha256": hashlib.sha256(text.encode()).hexdigest()[:16]})
    # A leak found after a verdict is kept visible: listed in the manifest with its consequence.
    acknowledged = {item["text_sha256"] for item in manifest.get("acknowledgedLeaks", [])}
    unacknowledged = [leak for leak in leaks if leak["text_sha256"] not in acknowledged]
    report = {
        "sets": len(manifest["sets"]),
        "heldOutTexts": sum(len(v) for v in held_out.values()),
        "developmentTexts": len(dev_texts),
        "knowledgePhrases": len(phrases),
        "leaks": leaks,
        "unacknowledgedLeaks": unacknowledged,
        "problems": problems,
        "ok": not unacknowledged and not problems,
    }
    print(json.dumps(report, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
