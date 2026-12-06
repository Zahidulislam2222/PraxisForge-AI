from pathlib import Path

import pytest
from helpers import check
from pydantic import ValidationError

from praxis.settings import (
    BootstrapSettings,
    DeploymentSettings,
    MigrationSettings,
    Settings,
    brain_environment,
    get_migration_settings,
    get_settings,
)


def test_brain_does_not_receive_business_credentials():
    environment = brain_environment(get_settings())
    forbidden = ["PRAXIS_DATABASE_URL", "PRAXIS_MIGRATION_DATABASE_URL", "PRAXIS_ADMIN_PASSWORD", "PRAXIS_ADMIN_EMAIL"]
    check(not any(key in environment for key in forbidden), "brain environment excludes business and migration credentials")
    expected = {
        "PRAXIS_" + name.upper()
        for name in [
            "model_url",
            "model_id",
            "provider",
            "provider_key",
            "prompts_file",
            "run_seconds",
            "max_iterations",
            "max_model_tokens",
            "temperature",
            "thinking",
        ]
    }
    check(set(environment) == expected, f"brain environment is exactly the inference settings: {sorted(environment)}")


def test_external_inference_is_refused():
    values = get_settings().model_dump()
    values["model_url"] = "https://provider.example.test/v1"
    with pytest.raises(ValidationError, match="local model"):
        Settings(**values)


def test_a_batch_limit_above_the_queue_limit_is_refused():
    values = get_settings().model_dump()
    values.update(queue_limit=5, batch_max_items=6)
    with pytest.raises(ValidationError, match="batch_max_items must not exceed queue_limit"):
        Settings(**values)
    values["batch_max_items"] = 5
    check(Settings(**values).batch_max_items == 5, "a batch may fill the queue exactly")


def test_runtime_settings_never_carry_the_migration_identity():
    check("migration_database_url" not in Settings.model_fields, "API/worker settings have no migration credential")
    values = get_migration_settings().model_dump()
    values["db_owner_role"] = values["db_runtime_role"]
    with pytest.raises(ValidationError, match="must differ"):
        MigrationSettings(**values)
    values = get_migration_settings().model_dump()
    values["db_runtime_role"] = 'praxis"; DROP ROLE x; --'
    with pytest.raises(ValidationError):
        MigrationSettings(**values)


def test_environment_inventory_and_secret_regression():
    example = Path("/app/.env.example") if Path("/app/.env.example").exists() else Path("backend/.env.public.example")
    content = example.read_text()
    for name in set(Settings.model_fields) | set(BootstrapSettings.model_fields) | set(MigrationSettings.model_fields):
        check("PRAXIS_" + name.upper() + "=" in content, "example documents PRAXIS_" + name.upper())
    for name in DeploymentSettings.model_fields:
        check(name.upper() + "=" in content, "example documents " + name.upper())
    for file in Path(__file__).parents[1].joinpath("praxis").glob("*.py"):
        source = file.read_text()
        check("sk-or-v1-" not in source and "sk-ant-" not in source and "BEGIN PRIVATE KEY" not in source, "no key material in " + file.name)
        if file.name != "settings.py":
            check("os.getenv" not in source and "os.environ" not in source, "only settings.py reads the environment: " + file.name)


def test_example_or_malformed_mfa_keys_are_refused():
    values = get_settings().model_dump()
    values.update(cookie_secure=True, origin="https://praxis.example.test", mfa_key="A" * 43 + "=")
    with pytest.raises(ValidationError, match="example MFA key"):
        Settings(**values)
    values = get_settings().model_dump()
    values["mfa_previous_key"] = "c2hvcnQ="
    with pytest.raises(ValidationError, match="Previous MFA key must be 32 bytes"):
        Settings(**values)


def test_knowledge_settings_keep_text_local_and_prompts_inside_the_model_window():
    values = get_settings().model_dump()
    hosted = values | {"embedding_provider": "ollama", "inference_profile": "anthropic", "hosted_inference_approved": True}
    # The rule itself, without the hosted-profile checks that would also refuse this combination.
    with pytest.raises(ValueError, match="Local embeddings require the local inference profile"):
        Settings.model_construct(**hosted).knowledge_bounds()
    checked = values | {"knowledge_answer_check": "local", "inference_profile": "anthropic", "hosted_inference_approved": True}
    with pytest.raises(ValueError, match="local answer check requires the local inference profile"):
        Settings.model_construct(**checked).knowledge_bounds()
    starved = values | {
        "context_token_budget": values["context_system_tokens"]
        + values["context_question_tokens"]
        + values["context_answer_tokens"]
        + values["context_memory_tokens"]
        + 10
    }
    with pytest.raises(ValueError, match="at least one evidence chunk"):
        Settings.model_construct(**starved).knowledge_bounds()
    short_reply = values | {"context_answer_tokens": values["max_model_tokens"] - 1}
    with pytest.raises(ValueError, match="reserve at least max_model_tokens"):
        Settings.model_construct(**short_reply).knowledge_bounds()
    overflow = values | {"model_context_tokens": values["context_token_budget"]}
    with pytest.raises(ValidationError, match="exceed the model context window"):
        Settings(**overflow)
    with pytest.raises(ValidationError):
        Settings(**(values | {"embedding_query_prefix": "search query: with spaces"}))
