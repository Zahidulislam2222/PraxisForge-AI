"""The real run_role/invoke path with a fake child process: settlement, timeouts and fallback."""

import json
from uuid import uuid4

import psycopg
import pytest
from helpers import check
from pydantic import SecretStr

from praxis import spend, worker
from praxis.brain import INTERRUPTED_EXIT
from praxis.settings import Settings, get_settings


def hosted() -> Settings:
    values = get_settings().model_dump()
    values.update(
        inference_profile="anthropic",
        provider="anthropic",
        model_url="https://api.anthropic.com",
        model_id="claude-haiku-5-5",
        hosted_inference_approved=True,
        inference_budget_usd=1,
        input_price_per_mtok=0.10,
        output_price_per_mtok=0.50,
        fallback_profile="openrouter",
        fallback_model_id="anthropic/claude-haiku-5.5",
        fallback_provider_key=SecretStr("test-only-fallback"),
    )
    return Settings(**values)


class FakeChild:
    """Stands in for the Hermes child process; behaviour is chosen per model ID."""

    outcomes: dict[str, int] = {}
    seen: list[dict[str, str]] = []

    def __init__(self, args, stdin=None, stdout=None, stderr=None, env=None):
        self.env = env or {}
        self.output = stdout
        self.returncode: int | None = None
        self.stdin = self
        FakeChild.seen.append(self.env)

    def write(self, _data):
        return None

    def close(self):
        code = FakeChild.outcomes.get(self.env.get("PRAXIS_MODEL_ID", ""), 0)
        if code == 0:
            usage = {"input_tokens": 50, "output_tokens": 20, "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0}
            self.output.write(json.dumps({"output": "{}", "api_calls": 1, "role": "coordinator", "usage": usage}).encode())
        self.returncode = code

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.fixture
def running_task(migrated, client, monkeypatch):
    """A leased task inserted with the migration identity, plus a hosted worker configuration."""
    settings = hosted()
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker.subprocess, "Popen", FakeChild)
    FakeChild.outcomes = {}
    FakeChild.seen = []
    user, space, task, lease = uuid4(), uuid4(), uuid4(), uuid4()
    with psycopg.connect(migrated.migration_database_url.get_secret_value()) as connection:
        connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,%s,'x')", (user, f"{user}@example.test"))
        connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,'Worker test')", (space,))
        connection.execute(
            "INSERT INTO tasks(id,workspace_id,owner_id,idempotency_key,input_hash,request,status,attempt,lease_token,lease_until) "
            "VALUES(%s,%s,%s,%s,'h','{}','running',1,%s,now()+interval '5 minutes')",
            (task, space, user, str(task), lease),
        )
    return settings, {"id": task, "lease_token": lease}


def ledger(migrated):
    with psycopg.connect(migrated.migration_database_url.get_secret_value()) as connection:
        return connection.execute("SELECT status,reserved_usd,actual_usd,model FROM inference_spend ORDER BY created_at").fetchall()


def events(migrated, task_id):
    with psycopg.connect(migrated.migration_database_url.get_secret_value()) as connection:
        return [row[0] for row in connection.execute("SELECT kind FROM events WHERE task_id=%s ORDER BY id", (task_id,)).fetchall()]


def test_success_settles_to_actual_usage(running_task, migrated):
    settings, task = running_task
    worker.invoke(task, "coordinator", "context")
    rows = ledger(migrated)
    check(len(rows) == 1 and rows[0][0] == "settled", "one settled reservation")
    check(rows[0][2] == spend.cost(settings, 50, 20) and rows[0][2] < rows[0][1], "actual usage replaces the worst case")
    check("agent.completed" in events(migrated, task["id"]), "completion recorded")


def test_interrupted_role_is_a_timeout_and_never_falls_back(running_task, migrated):
    settings, task = running_task
    FakeChild.outcomes = {settings.model_id: INTERRUPTED_EXIT}
    with pytest.raises(TimeoutError):
        worker.invoke(task, "coordinator", "context")
    rows = ledger(migrated)
    check(len(rows) == 1 and rows[0][0] == "settled" and rows[0][2] == rows[0][1], "settled at the worst case without usage")
    check(len(FakeChild.seen) == 1 and "agent.fallback" not in events(migrated, task["id"]), "no fallback after a timeout")


def test_provider_failure_falls_back_with_the_fallback_identity(running_task, migrated):
    settings, task = running_task
    FakeChild.outcomes = {settings.model_id: 1}
    worker.invoke(task, "coordinator", "context")
    rows = ledger(migrated)
    check([r[0] for r in rows] == ["settled", "settled"], "both attempts reserved and settled")
    check([r[3] for r in rows] == [settings.model_id, settings.fallback_model_id], "fallback billed to its own model")
    second = FakeChild.seen[1]
    check(
        second["PRAXIS_MODEL_URL"] == "https://openrouter.ai/api/v1" and second["PRAXIS_PROVIDER_KEY"] == "test-only-fallback",
        "fallback child receives the fallback endpoint and key",
    )
    check("agent.fallback" in events(migrated, task["id"]), "fallback recorded as an event")
    check("PRAXIS_DATABASE_URL" not in second and "PRAXIS_MIGRATION_DATABASE_URL" not in second, "children never receive database credentials")


def test_both_providers_failing_raises_after_settling(running_task, migrated):
    settings, task = running_task
    FakeChild.outcomes = {settings.model_id: 1, settings.fallback_model_id: 1}
    with pytest.raises(worker.ProviderFailure):
        worker.invoke(task, "coordinator", "context")
    check([r[0] for r in ledger(migrated)] == ["settled", "settled"], "no reservation is left open")
