"""Narrow, recorded dependency pin patches; Hermes execution code remains unchanged."""

import json
import sys
from pathlib import Path


def apply(target: Path) -> None:
    pins = json.loads(Path(__file__).with_name("dependency-pins.json").read_text())
    content = target.read_text()
    for pin in pins:
        original = f'"{pin["package"]}=={pin["from"]}'
        replacement = f'"{pin["package"]}=={pin["to"]}'
        if content.count(original) != 1:
            raise RuntimeError("Pinned upstream dependency declaration changed for " + pin["package"] + "; manual review required")
        content = content.replace(original, replacement, 1)
    target.write_text(content)


if __name__ == "__main__":
    apply(Path(sys.argv[1]))
