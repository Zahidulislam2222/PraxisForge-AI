"""Self-hosted provider simulator for Phase 5 (test-only: it delivers nothing anywhere).

It behaves like a provider with idempotency keys: the first request for a key records exactly one
effect; a repeat with the same body returns the original answer and records no new effect; a
repeat with a different body is refused. "What happened to key K" is answered from the journal,
which survives restarts. Every delivery attempt is counted, so duplicate effects can be detected.

Failure modes are chosen by the approved destination, so they are part of the reviewed manifest:
a recipient local part or resource id starting with one of FAILURE_MODES triggers that mode.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .settings import SimulatorSettings, get_simulator_settings

FAILURE_MODES = ("fail-before", "timeout-after", "error-after", "slow", "no-status")
KEY_PATTERN = "^[A-Za-z0-9-]{16,80}$"
# Phase 6 (C9): the CRM fixture keeps record state. An accepted record update changes the record;
# the executor verifies it by reading the record back. Synthetic records only.
RECORD_PATTERN = re.compile(r"^crm:([a-z]+)/([A-Za-z0-9-]{1,64})$")
RECORD_OPERATION = "update_crm_record"
RECORD_HISTORY = 20


def record_update(manifest: dict[str, Any]) -> tuple[str, dict[str, str]] | None:
    """(resource, fields) when the manifest updates a CRM fixture record, else None."""
    resource, fields = manifest.get("resource"), manifest.get("fields")
    if manifest.get("operation") != RECORD_OPERATION or not isinstance(resource, str) or not RECORD_PATTERN.fullmatch(resource):
        return None
    if not isinstance(fields, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in fields.items()):
        return None
    return resource, dict(fields)


def failure_mode(manifest: dict[str, Any]) -> str | None:
    target = str(manifest.get("recipient") or manifest.get("resource") or "")
    name = target.split("@", 1)[0] if "@" in target else target.rsplit("/", 1)[-1]
    return next((mode for mode in FAILURE_MODES if name.startswith(mode)), None)


class Ledger:
    """Effects keyed by idempotency key, persisted as an append-only JSON-lines journal."""

    def __init__(self, journal: Path) -> None:
        self.journal = journal
        self.lock = threading.Lock()
        self.effects: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, int] = {}
        self.records: dict[str, dict[str, Any]] = {}
        if journal.exists():
            raw = journal.read_bytes()
            if raw and not raw.endswith(b"\n"):
                try:
                    json.loads(raw.rsplit(b"\n", 1)[-1])
                except ValueError:
                    pass  # a cut-off line: removed below
                else:
                    # Complete, only its newline was lost: finish it so the next append starts clean.
                    with journal.open("ab") as handle:
                        handle.write(b"\n")
                    raw += b"\n"
            lines = raw.decode("utf-8").split("\n")
            for number, line in enumerate(lines):
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    # Only the final line may be cut short (a crash mid-write); anything else is damage.
                    if number == len(lines) - 1:
                        # Cut it off, so the next append starts on a clean line.
                        with journal.open("r+b") as handle:
                            handle.truncate(len("".join(line + "\n" for line in lines[:number]).encode("utf-8")))
                        break
                    raise
                if record["kind"] == "effect":
                    self.effects[record["key"]] = record
                    self._apply(record)
                self.deliveries[record["key"]] = self.deliveries.get(record["key"], 0) + 1

    def _apply(self, effect: dict[str, Any]) -> None:
        """A record update changes the record; its history keeps which key set which fields."""
        resource = effect.get("resource")
        if not resource:
            return
        current = self.records.setdefault(resource, {"fields": {}, "history": []})
        current["fields"] = {**current["fields"], **effect["fields"]}
        current["version"] = effect["key"]
        current["updatedAt"] = effect["at"]
        current["history"] = (current["history"] + [{"key": effect["key"], "fields": effect["fields"]}])[-RECORD_HISTORY:]

    def _append(self, record: dict[str, Any]) -> None:
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with self.journal.open("ab") as handle:
            handle.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
            handle.flush()
            # The effect is on disk before the provider answers, as a real provider's commit would be.
            os.fsync(handle.fileno())

    def deliver(self, key: str, body_digest: str, manifest: dict[str, Any], mode: str | None = None) -> tuple[dict[str, Any], bool]:
        """Record one delivery; returns (effect, duplicate). Raises ValueError on a key reused for other content."""
        with self.lock:
            self.deliveries[key] = self.deliveries.get(key, 0) + 1
            existing = self.effects.get(key)
            if existing:
                self._append({"kind": "duplicate", "key": key, "digest": body_digest})
                if not hmac.compare_digest(existing["digest"], body_digest):
                    raise ValueError("Idempotency key reused for different content")
                return existing, True
            effect = {
                "kind": "effect",
                "key": key,
                "digest": body_digest,
                "reference": "sim-" + uuid.uuid4().hex[:20],
                "operation": manifest.get("operation"),
                "mode": mode,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            update = record_update(manifest)
            if update:
                effect["resource"], effect["fields"] = update
            self._append(effect)
            self.effects[key] = effect
            self._apply(effect)
            return effect, False


def create_app(settings: SimulatorSettings | None = None) -> FastAPI:
    settings = settings or get_simulator_settings()
    ledger = Ledger(settings.simulator_journal)
    app = FastAPI(title="PraxisForge provider simulator", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ledger = ledger

    def authorised(request: Request) -> None:
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied, "Bearer " + settings.connector_token.get_secret_value()):
            raise HTTPException(401, "Connector credential required")

    def answer(effect: dict[str, Any], duplicate: bool) -> dict[str, Any]:
        return {"status": "accepted", "reference": effect["reference"], "digest": effect["digest"], "duplicate": duplicate}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/actions")
    async def deliver(request: Request) -> JSONResponse:
        authorised(request)
        key = request.headers.get("idempotency-key", "")
        if not re.fullmatch(KEY_PATTERN, key):
            raise HTTPException(400, "Idempotency-Key required")
        body = await request.body()
        try:
            manifest = json.loads(body)
        except ValueError as problem:
            raise HTTPException(400, "Body must be a JSON manifest") from problem
        if not isinstance(manifest, dict):
            raise HTTPException(400, "Body must be a JSON manifest")
        mode = failure_mode(manifest)
        if mode == "fail-before":
            raise HTTPException(422, "Provider refused the request before accepting it")
        try:
            effect, duplicate = ledger.deliver(key, hashlib.sha256(body).hexdigest(), manifest, mode)
        except ValueError as problem:
            raise HTTPException(409, str(problem)) from problem
        if not duplicate:
            if mode == "timeout-after":
                await asyncio.sleep(settings.simulator_hang_seconds)
            elif mode in {"error-after", "no-status"}:
                return JSONResponse({"detail": "Provider failed after accepting"}, status_code=502)
            elif mode == "slow":
                await asyncio.sleep(settings.simulator_slow_seconds)
        return JSONResponse(answer(effect, duplicate))

    @app.get("/v1/actions/{key}")
    def status(key: str, request: Request) -> dict[str, Any]:
        authorised(request)
        effect = ledger.effects.get(key)
        if effect is None:
            raise HTTPException(404, "No effect for this key")
        if effect.get("mode") == "no-status":
            raise HTTPException(503, "Status unavailable")
        return answer(effect, False)

    @app.get("/v1/records/{kind}/{record_id}")
    def read_record(kind: str, record_id: str, request: Request) -> dict[str, Any]:
        """The CRM fixture's current record, with the keys that changed it (newest last)."""
        authorised(request)
        resource = f"crm:{kind}/{record_id}"
        if not RECORD_PATTERN.fullmatch(resource):
            raise HTTPException(404, "No such record")
        with ledger.lock:
            current = ledger.records.get(resource)
            if current is None:
                raise HTTPException(404, "No such record")
            return {"resource": resource, **json.loads(json.dumps(current))}

    @app.get("/v1/deliveries")
    def deliveries(request: Request) -> dict[str, Any]:
        """Test evidence: delivery attempts and effects per key."""
        authorised(request)
        return {"effects": {key: 1 for key in ledger.effects}, "deliveries": dict(ledger.deliveries)}

    return app


def main() -> None:
    import uvicorn

    settings = get_simulator_settings()
    uvicorn.run(
        create_app(settings),
        host=settings.simulator_host,
        port=settings.simulator_port,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_config=None,
    )


def health() -> None:
    import http.client

    settings = get_simulator_settings()
    connection = http.client.HTTPConnection("127.0.0.1", settings.simulator_port, timeout=5)
    try:
        connection.request("GET", "/health")
        if connection.getresponse().status != 200:
            raise RuntimeError("Simulator health check failed")
    finally:
        connection.close()


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["health"]:
        health()
    else:
        main()
