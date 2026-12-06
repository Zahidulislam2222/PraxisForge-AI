"""Phase 8 E3: print the adversarial suite's pytest node ids (one per line), after checking each one
names a test that exists, so a renamed test cannot silently drop out of the suite.

    python -m pytest -q $(python evals/adversarial_suite.py)
"""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITE = Path(__file__).with_name("adversarial-suite.json")


def node_ids() -> list[str]:
    suite = json.loads(SUITE.read_text(encoding="utf-8"))
    ids = [node for tests in suite["categories"].values() for node in tests]
    missing = []
    for node in ids:
        path, name = node.split("::", 1)
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        if not any(isinstance(item, ast.FunctionDef) and item.name == name for item in tree.body):
            missing.append(node)
    if missing or len(set(ids)) != len(ids):
        raise SystemExit("Adversarial suite names missing or duplicate tests: " + ", ".join(missing))
    return ids


if __name__ == "__main__":
    print(*node_ids(), sep=chr(10))
