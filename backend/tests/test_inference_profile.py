"""Hosted inference boundary: approval flag, endpoint table, spend cap and fallback."""

import json
from decimal import Decimal

import psycopg
import pytest
from helpers import check
from pydantic import SecretStr, ValidationError

from praxis import spend, worker
from praxis.settings import Settings, get_settings


def hosted(**changes) -> Settings:
    values = get_settings().model_dump()
    values.update(
        inference_profile="anthropic",
        provider="anthropic",
        model_url="https://api.anthropic.com",
        model_id="claude-haiku-5-5",
        hosted_inference_approved=True,
        inference_budget_usd=0.01,
        input_price_per_mtok=0.10,
        output_price_per_mtok=0.50,
        cache_write_price_multiplier=2.0,
        cache_read_price_multiplier=0.1,
    )
    values.update(changes)
    return Settings(**values)


def test_hosted_profile_requires_explicit_approval():
    with pytest.raises(ValidationError, match="owner approval"):
        hosted(hosted_inference_approved=False)


def test_hosted_endpoint_must_match_the_provider_table():
    with pytest.raises(ValidationError, match="provider table"):
        hosted(model_url="https://attacker.example.test")
    with pytest.raises(ValidationError, match="provider table"):
        hosted(provider="openrouter")


def test_hosted_profile_requires_a_cap_and_prices():
    with pytest.raises(ValidationError, match="spend cap"):
        hosted(inference_budget_usd=0)


def test_local_profile_cannot_have_a_fallback():
    values = get_settings().model_dump()
    values["fallback_profile"] = "openrouter"
    with pytest.raises(ValidationError, match="no fallback"):
        Settings(**values)


def test_fallback_needs_its_own_model_and_key():
    with pytest.raises(ValidationError, match="own model and key"):
        hosted(fallback_profile="openrouter")


def test_worst_case_bounds_every_allowed_call():
    settings = hosted()
    one = spend.worst_case(settings, prompt_chars=3000, calls=1)
    three = spend.worst_case(settings, prompt_chars=3000, calls=3)
    check(three >= one * 3 - Decimal("0.000003"), "worst case scales with allowed calls")
    tokens_in = 3000 // spend.CHARS_PER_TOKEN + settings.inference_prompt_overhead_tokens
    check(one >= spend.cost(settings, tokens_in, settings.max_model_tokens), "covers a full prompt and full output")
    check(one >= spend.cost(settings, 0, settings.max_model_tokens, cache_write_tokens=tokens_in), "covers input billed as cache writes")


def test_reservations_stop_at_the_cap(migrated, monkeypatch):
    settings = hosted(inference_budget_usd=0.002)
    # Only the migration identity may clear the ledger; the runtime role cannot.
    with psycopg.connect(migrated.migration_database_url.get_secret_value()) as connection:
        connection.execute("DELETE FROM inference_spend")
    first = spend.reserve(settings, purpose="evaluation", model="m", profile="anthropic", amount=Decimal("0.0015"))
    with pytest.raises(spend.BudgetExhausted):
        spend.reserve(settings, purpose="evaluation", model="m", profile="anthropic", amount=Decimal("0.0010"))
    settled = spend.settle(settings, first, {"input_tokens": 1000, "output_tokens": 100})
    check(settled == Decimal("0.000150"), f"settles to actual token cost, got {settled}")
    spend.reserve(settings, purpose="evaluation", model="m", profile="anthropic", amount=Decimal("0.0010"))
    summary = spend.summary(settings)
    check(Decimal(summary["committed_usd"]) <= Decimal("0.002"), "committed spend never exceeds the cap")


def test_missing_usage_keeps_the_worst_case(migrated):
    settings = hosted(inference_budget_usd=1)
    reservation = spend.reserve(settings, purpose="evaluation", model="m", profile="anthropic", amount=Decimal("0.004"))
    check(spend.settle(settings, reservation, None) == Decimal("0.004"), "unknown usage is charged at the reserved bound")


def test_cache_tokens_are_billed(migrated):
    settings = hosted(inference_budget_usd=1)
    reservation = spend.reserve(settings, purpose="evaluation", model="m", profile="anthropic", amount=Decimal("0.01"))
    usage = {"input_tokens": 4, "output_tokens": 300, "cache_write_tokens": 2000, "cache_read_tokens": 1000, "reasoning_tokens": None}
    actual = spend.settle(settings, reservation, usage)
    expected = spend.cost(settings, 4, 300, cache_write_tokens=2000, cache_read_tokens=1000)
    check(actual == expected and actual > spend.cost(settings, 4, 300), "cache writes and reads are part of the bill")


def test_fallback_runs_only_after_a_provider_failure(monkeypatch):
    settings = hosted(fallback_profile="openrouter", fallback_model_id="anthropic/claude-haiku-5.5", fallback_provider_key=SecretStr("test-only"))
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    routes = worker.provider_routes(settings)
    check([r[0] for r in routes] == ["primary", "fallback"], "primary then approved fallback")
    check(routes[1][3]["PRAXIS_MODEL_URL"] == "https://openrouter.ai/api/v1", "fallback uses the fixed endpoint")
    calls = []

    def fake_run(task, role, context, route):
        calls.append(route[0])
        if route[0] == "primary":
            raise worker.ProviderFailure("simulated outage")
        return json.dumps({"ok": True})

    events = []
    monkeypatch.setattr(worker, "run_role", fake_run)
    monkeypatch.setattr(worker, "emit", lambda _c, _t, kind, detail: events.append((kind, detail)))

    class NoDb:
        def __enter__(self):
            return None

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(worker, "database", NoDb)
    worker.invoke({"id": "t"}, "coordinator", "context")
    check(calls == ["primary", "fallback"], "fallback used after primary provider failure")
    check(events and events[0][0] == "agent.fallback", "fallback is recorded as an event")


def test_timeouts_do_not_trigger_fallback(monkeypatch):
    settings = hosted(fallback_profile="openrouter", fallback_model_id="anthropic/claude-haiku-5.5", fallback_provider_key=SecretStr("test-only"))
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    calls = []

    def fake_run(task, role, context, route):
        calls.append(route[0])
        raise TimeoutError("budget exceeded")

    monkeypatch.setattr(worker, "run_role", fake_run)
    with pytest.raises(TimeoutError):
        worker.invoke({"id": "t"}, "coordinator", "context")
    check(calls == ["primary"], "a timeout is not a provider failure")
