"""Phase 7 D10: Tier B load test against the LAB stack only (loopback, synthetic data, local model).

    PRAXIS_LOAD_PASSWORD=<lab-only value used by load_seed.py> \
    uv run --no-project --python 3.14 --with httpx==0.28.1 -- python deploy/lab/load_test.py \
        --origin http://127.0.0.1:18490 --users 500 --ramp 120 --duration 300 --out <report.json>

Each simulated user signs in once, then loops with 2-6 s think time over the declared mix:
    reads 60% (session, task list, document list), knowledge search 25%, signed-in assistant 10%,
    task submit 5% (queued for the worker; the daily quota may refuse with 429, counted separately).
Users start evenly over --ramp seconds; the run ends --duration seconds after the first start. The lab
administrator samples the queue (Health indicators) every 5 s. The report holds per-operation counts,
status codes, p50/p95/p99 latency, throughput, error share and the queue samples: measurements of this
mix on this PC only, never a capacity guarantee. Refuses any origin other than loopback.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import statistics
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

LAB_ADMIN = ("lab-admin@example.test", "lab-only-admin-password")  # lab-only literals (deploy/lab/compose.yaml)
MIX = (("read", 0.60), ("search", 0.25), ("assistant", 0.10), ("submit", 0.05))
QUESTIONS = (
    "What does the onboarding checklist require?",
    "When is the quarterly review due?",
    "Which supplier handles the packaging order?",
    "What is the refund window for the pilot customers?",
)
DOCUMENTS = (
    ("Onboarding checklist", "The onboarding checklist requires a signed agreement, a kickoff call and a named contact for each client."),
    ("Quarterly review", "The quarterly review is due on the last Friday of each quarter and covers delivery, budget and open risks."),
    ("Packaging supplier", "Northwind Packaging handles the packaging order; lead time is ten working days from confirmation."),
    ("Pilot refunds", "Pilot customers may ask for a refund within thirty days of the invoice date, through their account contact."),
)


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 4)


class Stats:
    def __init__(self) -> None:
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    def record(self, operation: str, seconds: float, status: str) -> None:
        self.latency[operation].append(seconds)
        self.status[operation][status] += 1


async def call(client: httpx.AsyncClient, stats: Stats, operation: str, method: str, path: str, **kwargs) -> httpx.Response | None:
    started = time.perf_counter()
    try:
        response = await client.request(method, path, **kwargs)
    except httpx.HTTPError as error:
        stats.record(operation, time.perf_counter() - started, type(error).__name__)
        return None
    stats.record(operation, time.perf_counter() - started, str(response.status_code))
    return response


async def sign_in(client: httpx.AsyncClient, stats: Stats, email: str, password: str) -> tuple[str, str] | None:
    response = await call(client, stats, "login", "POST", "/api/login", json={"email": email, "password": password})
    if response is None or response.status_code != 200:
        return None
    session = await call(client, stats, "session", "GET", "/api/session")
    if session is None or session.status_code != 200:
        return None
    body = session.json()
    client.headers["X-CSRF-Token"] = body["csrf"]
    return body["csrf"], body["workspaces"][0]["id"]


async def user(number: int, args, stats: Stats, documents: list[str], start_at: float, end_at: float) -> None:
    await asyncio.sleep(max(0.0, start_at - time.monotonic()))
    async with httpx.AsyncClient(base_url=args.origin, headers={"Origin": args.origin}, timeout=args.timeout) as client:
        signed = await sign_in(client, stats, f"lab-load-{number:04d}@example.test", os.environ["PRAXIS_LOAD_PASSWORD"])
        if signed is None:
            return
        workspace = "/api/workspaces/" + signed[1]
        rng = secrets.SystemRandom()
        while time.monotonic() < end_at:
            operation = rng.choices([name for name, _ in MIX], weights=[weight for _, weight in MIX])[0]
            if operation == "read":
                path = rng.choice(("/api/session", workspace + "/tasks", workspace + "/documents"))
                await call(client, stats, "read", "GET", path)
            elif operation == "search":
                await call(client, stats, "search", "POST", workspace + "/knowledge/search", json={"question": rng.choice(QUESTIONS)})
            elif operation == "assistant":
                await call(client, stats, "assistant", "POST", workspace + "/assistant/ask", json={"question": rng.choice(QUESTIONS)})
            else:
                body = {
                    "request": "Draft a short status note for the client about the quarterly review.",
                    "client": "Load test client",
                    "recipient": "client@example.test",
                    "account": "internal-drafts",
                    "document_ids": [rng.choice(documents)],
                }
                await call(client, stats, "submit", "POST", workspace + "/tasks", json=body, headers={"Idempotency-Key": str(uuid4())})
            await asyncio.sleep(rng.uniform(2.0, 6.0))


async def sampler(admin: httpx.AsyncClient, workspace: str, end_at: float, samples: list[dict]) -> None:
    began = time.monotonic()
    while time.monotonic() < end_at + 30:
        try:
            response = await admin.get("/api/workspaces/" + workspace + "/health")
            if response.status_code == 200:
                indicators = response.json()["indicators"]
                samples.append(
                    {
                        "t": round(time.monotonic() - began, 1),
                        "queueOldestReadySeconds": indicators.get("queue_oldest_ready_seconds"),
                        "tasksCreated24h": indicators.get("tasks_created_24h"),
                        "workerHeartbeatSeconds": indicators.get("worker_heartbeat_seconds"),
                    }
                )
            else:
                samples.append({"t": round(time.monotonic() - began, 1), "status": response.status_code})
        except httpx.HTTPError as error:
            samples.append({"t": round(time.monotonic() - began, 1), "error": type(error).__name__})
        await asyncio.sleep(5)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--origin", required=True, help="the lab origin, http://127.0.0.1:<PRAXIS_LAB_PORT>")
    parser.add_argument("--users", type=int, default=500)
    parser.add_argument("--ramp", type=float, default=120)
    parser.add_argument("--duration", type=float, default=300)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    # 127.0.0.1 only: the lab's allowed origin and hosts are that address, so "localhost" would 403.
    if urlsplit(args.origin).hostname != "127.0.0.1":
        raise SystemExit("Refused: the load test runs only against the loopback lab stack")
    stats, admin_stats, samples = Stats(), Stats(), []
    async with httpx.AsyncClient(base_url=args.origin, headers={"Origin": args.origin}, timeout=args.timeout) as admin:
        signed = await sign_in(admin, admin_stats, *LAB_ADMIN)
        if signed is None:
            raise SystemExit("The lab administrator could not sign in")
        workspace = signed[1]
        documents = []
        for title, content in DOCUMENTS:
            created = await admin.post("/api/workspaces/" + workspace + "/documents", json={"title": title, "content": content, "source": "Synthetic load test"})
            if created.status_code != 201:
                raise SystemExit("Could not add a synthetic document: HTTP " + str(created.status_code))
            documents.append(created.json()["id"])
        begin = time.monotonic() + 1
        end_at = begin + args.duration
        started = datetime.now(UTC).isoformat()
        watcher = asyncio.create_task(sampler(admin, workspace, end_at, samples))
        await asyncio.gather(*(user(n, args, stats, documents, begin + n * args.ramp / args.users, end_at) for n in range(args.users)))
        await watcher
    elapsed = time.monotonic() - begin
    operations = {}
    total = errors = 0
    for name, values in stats.latency.items():
        codes = dict(stats.status[name])
        failed = sum(count for code, count in codes.items() if not code.isdigit() or int(code) >= 500)
        total += len(values)
        errors += failed
        operations[name] = {
            "requests": len(values),
            "statusCodes": codes,
            "errors": failed,
            "p50Seconds": percentile(values, 0.50),
            "p95Seconds": percentile(values, 0.95),
            "p99Seconds": percentile(values, 0.99),
            "meanSeconds": round(statistics.fmean(values), 4),
        }
    report = {
        "test": "PraxisForge D10 Tier B load test (lab stack, synthetic data)",
        "startedAt": started,
        "users": args.users,
        "rampSeconds": args.ramp,
        "durationSeconds": args.duration,
        "mix": dict(MIX),
        "thinkTimeSeconds": [2.0, 6.0],
        "elapsedSeconds": round(elapsed, 1),
        "requests": total,
        "throughputPerSecond": round(total / elapsed, 2),
        "errors5xxOrTransport": errors,
        "errorShare": round(errors / total, 4) if total else None,
        "operations": operations,
        "queueSamples": samples,
        "limits": "Measured on one PC for this mix only; not a capacity guarantee.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("users", "requests", "throughputPerSecond", "errorShare")}))


if __name__ == "__main__":
    asyncio.run(main())
