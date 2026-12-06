"""Deterministic receipt and approval-contract check (Phase 3, P3-08).

Standard library only, so the same file runs inside the core and as the AWS Lambda handler
(deploy/aws/). It re-derives what the core binds at approval time and never calls a model:
- the canonical payload hash (same canonical JSON as praxis.security.payload_hash);
- the approval contract fields and their types;
- that every cited source has exactly one 64-hex content hash;
- that the artifact carries no field outside the approval contract, and its expiry is a real time.

It proves that an artifact and its hash are consistent with the contract. It does NOT prove who
issued them: the hash has no secret key, so anyone who alters an artifact can recompute it.
Authenticity comes from the core's database and audit trail, never from this check.
"""

import hashlib
import json
import re
from datetime import datetime
from typing import Any

# Protocol invariants of the current approval contract (not deployment configuration).
ACCOUNT = "internal-drafts"
OPERATION = "record_draft_and_commitments"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HEX64 = re.compile(r"^[a-f0-9]{64}$")
# Mirrors TaskInput.recipient and BrainOutput.commitments; never stricter than the core.
RECIPIENT_CHARS = (3, 254)
MAX_COMMITMENTS = 20
TEXT_FIELDS = ("subject", "body", "recipient", "account", "operation", "expires_at")
CONTRACT_FIELDS = frozenset({"workspace_id", "actor_id", "task_id", "commitments", "source_ids", "source_hashes", *TEXT_FIELDS})
MAX_EVENT_BYTES = 65536


def canonical_hash(value: dict) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def valid_time(text: str) -> bool:
    try:
        return datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def check(artifact: Any, payload_hash: Any) -> dict:
    """Return {"valid": bool, "reasons": [...], "payload_hash": <recomputed or None>}."""
    reasons: list[str] = []
    if not isinstance(artifact, dict):
        return {"valid": False, "reasons": ["artifact is not an object"], "payload_hash": None}
    extra = sorted(str(key) for key in artifact if key not in CONTRACT_FIELDS)
    if extra:
        reasons.append("fields outside the approval contract: " + ", ".join(extra[:5]))
    for name in ("workspace_id", "actor_id", "task_id"):
        if not (isinstance(artifact.get(name), str) and UUID.match(artifact[name])):
            reasons.append(f"{name} is not a UUID")
    for name in TEXT_FIELDS:
        if not (isinstance(artifact.get(name), str) and artifact[name].strip()):
            reasons.append(f"{name} missing")
    if artifact.get("account") != ACCOUNT:
        reasons.append("account is not the internal drafts account")
    if isinstance(artifact.get("expires_at"), str) and not valid_time(artifact["expires_at"]):
        reasons.append("expires_at is not a timezone-aware ISO time")
    if artifact.get("operation") != OPERATION:
        reasons.append("operation is not allowed")
    if isinstance(artifact.get("recipient"), str) and not RECIPIENT_CHARS[0] <= len(artifact["recipient"]) <= RECIPIENT_CHARS[1]:
        reasons.append("recipient length is outside the task contract")
    commitments = artifact.get("commitments")
    if not (isinstance(commitments, list) and len(commitments) <= MAX_COMMITMENTS and all(isinstance(item, str) for item in commitments)):
        reasons.append("commitments must be a list of text")
    sources, hashes = artifact.get("source_ids"), artifact.get("source_hashes")
    if not (isinstance(sources, list) and sources and all(isinstance(s, str) and UUID.match(s) for s in sources)):
        reasons.append("source_ids must be a non-empty list of UUIDs")
    elif not (isinstance(hashes, dict) and set(hashes) == set(sources) and all(isinstance(h, str) and HEX64.match(h) for h in hashes.values())):
        reasons.append("source_hashes must give one sha256 per cited source")
    expected = canonical_hash(artifact)
    if not (isinstance(payload_hash, str) and HEX64.match(payload_hash)):
        reasons.append("payload_hash is not a sha256 hex digest")
    elif payload_hash != expected:
        reasons.append("payload_hash does not match the artifact")
    return {"valid": not reasons, "reasons": reasons, "payload_hash": expected}


def handler(event: Any, context: Any = None) -> dict:
    """AWS Lambda entry point: event = {"artifact": {...}, "payload_hash": "..."} (synthetic only)."""
    if not isinstance(event, dict) or len(json.dumps(event, default=str)) > MAX_EVENT_BYTES:
        return {"valid": False, "reasons": ["event must be an object under the size limit"], "payload_hash": None}
    return check(event.get("artifact"), event.get("payload_hash"))
