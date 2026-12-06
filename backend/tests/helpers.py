"""Explicit test checks.

Plain `assert` is skipped under `python -O` and flagged by the project's Bandit
gate, so new tests state expectations with `check`, which always runs.
"""

from typing import NoReturn

import pytest


def check(condition: object, message: str = "expectation failed") -> None:
    if not condition:
        fail(message)


def fail(message: str) -> NoReturn:
    pytest.fail(message, pytrace=False)


def check_status(response, expected: int) -> None:
    if response.status_code != expected:
        fail(f"expected HTTP {expected}, got {response.status_code}: {response.text[:300]}")
