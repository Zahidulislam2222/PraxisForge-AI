"""Phase 5 actions: immutable manifests, their canonical digest, and the policy check.

A proposal becomes a manifest only on the server. Its canonical form (sorted keys, NFC text, no
floats) is hashed with SHA-256; approval names that digest, and the executor sends exactly the
manifest it names. A changed detail is a new action with a new digest (it supersedes the old one),
so an approval never carries over to content nobody saw.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

POLICIES_FILE = Path(__file__).resolve().parent.parent / "data" / "action-policies.json"
# States in which nothing will happen any more.
TERMINAL = frozenset({"verified", "failed", "rejected", "revoked", "expired"})
# States a person still has to act on, or the executor still owns.
OPEN = frozenset({"proposed", "policy_validated", "awaiting_approval", "approved", "executing", "accepted", "outcome_unknown", "referred"})


class PolicyError(ValueError):
    """The proposal breaks its operation's policy; the message is safe to show."""


# Waiting for a person or owned by the executor: one task may have only one such action.
TASK_OPEN = frozenset({"proposed", "policy_validated", "awaiting_approval", "approved", "executing", "accepted", "outcome_unknown", "referred"})
# The formats migration 0007 enforces on actions.operation and actions.connection.
OPERATION_NAME = re.compile(r"^[a-z][a-z_]{2,63}$")
CONNECTION_NAME = re.compile(r"^[a-z][a-z0-9_-]{2,63}$")
TARGETS = frozenset({"recipient", "resource"})
# Phase 6: a policy may name a connection kind; a proposal then names one account connection of
# that kind as "<kind>-<connection uuid>" (the API checks it is active and in the same workspace).
ACCOUNT_KINDS = frozenset({"gmail", "drive"})
ACCOUNT_CONNECTION = re.compile(r"^(gmail|drive)-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def account_connection(connection: str) -> tuple[str, str] | None:
    """(kind, connection id) for an account connection name, or None for a fixed one."""
    match = ACCOUNT_CONNECTION.fullmatch(connection)
    return (match.group(1), match.group(2)) if match else None


def _bounds(value: Any, where: str, single_line: bool = False) -> None:
    allowed = {"min", "max", "singleLine"} if single_line else {"min", "max"}
    if not (isinstance(value, dict) and {"min", "max"} <= set(value) <= allowed):
        raise ValueError(f"{where} must be {{min, max}}" + (" with an optional singleLine" if single_line else ""))
    if "singleLine" in value and type(value["singleLine"]) is not bool:
        raise ValueError(f"{where}: singleLine must be true or false")
    low, high = value["min"], value["max"]
    if not (type(low) is int and type(high) is int and 0 <= low <= high):
        raise ValueError(f"{where} must be whole numbers with min <= max")


def validate_policies(data: Any) -> dict[str, Any]:
    """Refuse a malformed policy file at start-up instead of failing on the first proposal."""
    if not isinstance(data, dict) or not isinstance(data.get("operations"), dict) or not data["operations"]:
        raise ValueError("action policies need a non-empty operations object")
    for name, policy in data["operations"].items():
        where = f"action policy {name}"
        if not OPERATION_NAME.fullmatch(name):
            raise ValueError(f"{where}: operation names must match {OPERATION_NAME.pattern}")
        if not isinstance(policy, dict):
            raise ValueError(f"{where} must be an object")
        for key in ("policyId", "policyVersion", "targetPattern"):
            if not isinstance(policy.get(key), str) or not policy[key]:
                raise ValueError(f"{where}: {key} must be a non-empty string")
        if policy.get("target") not in TARGETS:
            raise ValueError(f"{where}: target must be one of {sorted(TARGETS)}")
        connections = policy.get("connections")
        if not (isinstance(connections, list) and connections and all(isinstance(c, str) and CONNECTION_NAME.fullmatch(c) for c in connections)):
            raise ValueError(f"{where}: connections must be a non-empty list of names matching {CONNECTION_NAME.pattern}")
        fields = policy.get("fields")
        if not (isinstance(fields, dict) and fields):
            raise ValueError(f"{where}: fields must be a non-empty object")
        for field, bounds in fields.items():
            _bounds(bounds, f"{where} field {field}", single_line=True)
        _bounds(policy.get("evidence"), f"{where} evidence")
        if "privateAllowlist" in policy and type(policy["privateAllowlist"]) is not bool:
            raise ValueError(f"{where}: privateAllowlist must be true or false")
        minutes = policy.get("approvalMinutes")
        if not (type(minutes) is int and minutes > 0):
            raise ValueError(f"{where}: approvalMinutes must be a positive whole number")
        try:
            re.compile(policy["targetPattern"])
        except re.error as problem:
            raise ValueError(f"{where}: targetPattern is not a valid expression") from problem
    return data


def load_policies(path: Path = POLICIES_FILE) -> dict[str, Any]:
    return validate_policies(json.loads(path.read_text(encoding="utf-8")))


def hidden_characters(value: str) -> bool:
    """Control and format characters (bidi overrides, zero-width marks) can make the content a
    person reviews differ from what is sent; only line breaks and tabs are allowed."""
    return any((unicodedata.category(char) == "Cc" and char not in "\n\t") or unicodedata.category(char) == "Cf" for char in value)


def _normal(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        raise PolicyError("Numbers in an action must be whole numbers")
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise PolicyError("Action fields must be named")
        return {unicodedata.normalize("NFC", key): _normal(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normal(item) for item in value]
    raise PolicyError("Unsupported value in an action")


def canonical(manifest: dict[str, Any]) -> bytes:
    """The exact bytes that are hashed and sent: sorted keys, no spaces, NFC, UTF-8."""
    return json.dumps(_normal(manifest), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(manifest)).hexdigest()


def build_manifest(
    policies: dict[str, Any],
    *,
    workspace_id: str,
    proposed_by: str,
    operation: str,
    connection: str,
    target: str,
    fields: dict[str, Any],
    evidence: dict[str, str],
    origin: str = "person",
    now: datetime | None = None,
    allowed_targets: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check a proposal against its policy and return (manifest, policy). Raises PolicyError.

    allowed_targets is the private allowlist (owner-controlled recipients) for policies that set
    privateAllowlist; such a policy refuses every target when no allowlist is configured."""
    policy = policies["operations"].get(operation)
    if policy is None:
        raise PolicyError("This operation is not available")
    account = account_connection(connection)
    if connection not in policy["connections"] and not (account and account[0] in policy["connections"]):
        raise PolicyError("This connection cannot perform that operation")
    if hidden_characters(target) or any(isinstance(value, str) and hidden_characters(value) for value in fields.values()):
        raise PolicyError("Remove hidden control or direction characters from the action")
    if not re.fullmatch(policy["targetPattern"], target):
        raise PolicyError("Only owner-controlled test destinations are allowed in this phase")
    if policy.get("privateAllowlist") and target.lower() not in {address.lower() for address in allowed_targets or []}:
        raise PolicyError("Only owner-controlled test recipients are allowed in this phase")
    if set(fields) != set(policy["fields"]):
        raise PolicyError("The proposal must have exactly the fields its operation defines")
    for name, bounds in policy["fields"].items():
        value = fields[name]
        if not isinstance(value, str) or not bounds["min"] <= len(value.strip()) <= bounds["max"]:
            raise PolicyError(f"Field {name} must have {bounds['min']} to {bounds['max']} characters")
        if bounds.get("singleLine") and ("\n" in value or "\r" in value):
            # A header (an email subject) cannot hold a line break; refused here, never at sending.
            raise PolicyError(f"Field {name} must be a single line")
    if not policy["evidence"]["min"] <= len(evidence) <= policy["evidence"]["max"]:
        raise PolicyError("Select supporting evidence for this action")
    issued = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    manifest = {
        "workspace_id": workspace_id,
        "proposed_by": proposed_by,
        # Who drafted it: a person, or the assistant on their behalf (it may only propose).
        "origin": origin,
        "operation": operation,
        "connection": connection,
        policy["target"]: target,
        "fields": fields,
        "evidence": dict(sorted(evidence.items())),
        "policy": {"id": policy["policyId"], "version": policy["policyVersion"]},
        "expires_at": (issued + timedelta(minutes=policy["approvalMinutes"])).isoformat(),
    }
    return manifest, policy


def policy_current(policies: dict[str, Any], manifest: dict[str, Any]) -> bool:
    """The manifest was made under the operation's current policy version."""
    policy = policies["operations"].get(manifest["operation"])
    return bool(policy) and manifest["policy"] == {"id": policy["policyId"], "version": policy["policyVersion"]}
