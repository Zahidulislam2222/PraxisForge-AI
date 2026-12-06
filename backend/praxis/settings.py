"""The only runtime environment boundary."""

import base64
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .contracts import EVIDENCE_ITEM_OVERHEAD_TOKENS

# Approved hosted endpoints: (profile, Hermes provider name, base URL). Protocol constants.
HOSTED_ENDPOINTS = {
    ("anthropic", "anthropic", "https://api.anthropic.com"),
    ("openrouter", "openrouter", "https://openrouter.ai/api/v1"),
}
FALLBACK_ENDPOINTS = {"openrouter": ("openrouter", "https://openrouter.ai/api/v1")}
# Protocol constant: document_chunks.embedding is vector(768) (migration 0006). A model with other
# dimensions needs a new migration, never a configuration change alone.
VECTOR_DIMENSIONS = 768
# A plain address for allowlists (no display name, no list, no comments).
EMAIL_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    database_url: SecretStr
    origin: str
    allowed_hosts: list[str]
    model_url: str
    model_id: str
    hermes_revision: str
    runtime_dir: Path
    prompts_file: Path
    api_host: str
    api_port: int = Field(ge=1024, le=65535)
    api_prefix: str
    cookie_name: str
    csrf_cookie_name: str
    cookie_secure: bool = True
    session_seconds: int = Field(ge=60, le=86400)
    login_window_seconds: int = Field(ge=60)
    login_max_attempts: int = Field(ge=1, le=100)
    max_http_body_bytes: int = Field(ge=1000, le=1048576)
    max_document_chars: int = Field(ge=100, le=100000)
    max_request_chars: int = Field(ge=100, le=10000)
    # Phase 4 knowledge: accepted media types, deterministic chunking and hybrid retrieval.
    knowledge_media_types: list[Literal["text/plain", "text/markdown", "text/csv"]] = Field(min_length=1)
    chunk_chars: int = Field(ge=200, le=4000)
    chunk_overlap_chars: int = Field(ge=0, le=1000)
    embedding_provider: Literal["ollama", "fake", "none"]
    embedding_model: str = Field(min_length=1, max_length=120)
    embedding_dimensions: int = Field(ge=VECTOR_DIMENSIONS, le=VECTOR_DIMENSIONS)
    embedding_batch: int = Field(ge=1, le=64)
    # A chunk the model rejects this many times stays lexical-only instead of blocking the queue.
    embedding_max_attempts: int = Field(ge=1, le=20)
    # Pre-0006 documents chunked per idle backfill pass.
    knowledge_backfill_documents: int = Field(ge=1, le=100)
    knowledge_candidates: int = Field(ge=5, le=200)
    knowledge_top_k: int = Field(ge=1, le=20)
    rrf_k: int = Field(ge=1, le=200)
    knowledge_min_similarity: float = Field(ge=0, le=1)
    # Share of the question's terms a keyword match must contain to count as evidence.
    knowledge_min_coverage: float = Field(ge=0, le=1)
    # A semantic match also needs this share of the question's terms: topic closeness alone
    # does not show the document answers the question (backend/evals/knowledge-refusal.json).
    knowledge_min_semantic_coverage: float = Field(ge=0, le=1)
    # Answer check: the local chat model reads the passing excerpts and names those that state the
    # answer; none named means insufficient evidence. Retrieval scores alone cannot tell a related
    # passage from an answering one (memory/phase-evidence/phase4-a8-refusal-v2-20261205.json).
    knowledge_answer_check: Literal["off", "local"]
    knowledge_check_excerpts: int = Field(ge=1, le=8)
    knowledge_check_excerpt_tokens: int = Field(ge=50, le=1000)
    knowledge_check_max_tokens: int = Field(ge=16, le=400)
    knowledge_check_timeout_seconds: int = Field(ge=1, le=300)
    # The check shares the chat model with the worker (one request at a time): bounded per
    # workspace and to one check in flight per API process, so questions never starve tasks.
    knowledge_check_workspace_per_minute: int = Field(ge=1, le=60)
    # Task prefixes some embedding models expect (nomic-embed-text: "search_query:" / "search_document:");
    # a space separates prefix and text. Empty: no prefix.
    embedding_query_prefix: str = Field(max_length=40, pattern=r"^[a-z_]*:?$")
    embedding_document_prefix: str = Field(max_length=40, pattern=r"^[a-z_]*:?$")
    # Context assembler budget in estimated tokens; the reservations come off the top.
    context_token_budget: int = Field(ge=1000, le=32000)
    context_system_tokens: int = Field(ge=100, le=8000)
    context_question_tokens: int = Field(ge=100, le=4000)
    context_answer_tokens: int = Field(ge=100, le=8000)
    context_memory_tokens: int = Field(ge=0, le=4000)
    # Each later role reads the earlier role's output through a capped hand-off (two hand-offs).
    context_handoff_tokens: int = Field(ge=100, le=4000)
    # The local model's context window; deployment sets the same OLLAMA_CONTEXT_LENGTH.
    model_context_tokens: int = Field(ge=2048, le=131072)
    memory_episode_limit: int = Field(ge=0, le=50)
    history_limit: int = Field(ge=1, le=500)
    queue_limit: int = Field(ge=1, le=100)
    # Phase 7 (D1–D5): schedules, the scheduler pass, the daily task quota per workspace.
    schedule_min_interval_minutes: int = Field(ge=1, le=1440)
    schedules_per_workspace: int = Field(ge=1, le=200)
    # An occurrence later than this is "missed" and follows the schedule's missed-run policy.
    schedule_grace_seconds: int = Field(ge=0, le=3600)
    scheduler_batch: int = Field(ge=1, le=100)
    workspace_daily_task_quota: int = Field(ge=1, le=100000)
    # Phase 7 (D6–D7): alert thresholds, how often the watchdog sweeps, the metrics endpoint switch.
    alerts_file: Path
    alert_heartbeat_stale_seconds: int = Field(ge=30, le=86400)
    alert_queue_age_seconds: int = Field(ge=60, le=86400)
    alert_schedule_late_seconds: int = Field(ge=60, le=86400)
    alert_check_seconds: int = Field(ge=5, le=3600)
    metrics_enabled: bool = True
    # Service objective shown on the Health tab: share of finished tasks that complete (24 h).
    slo_success_rate: float = Field(ge=0.5, le=1)
    # Phase 8 (E8): the owner's workspace export is refused past this size; operational records past
    # their purpose are purged after these many days, checked every retention_check_seconds.
    export_max_bytes: int = Field(ge=100_000, le=200_000_000)
    retention_alert_days: int = Field(ge=7, le=3650)
    retention_feedback_days: int = Field(ge=7, le=3650)
    retention_occurrence_days: int = Field(ge=7, le=3650)
    retention_check_seconds: int = Field(ge=60, le=86400)
    # Phase 9 (F2): skill promotion gate. Empty set digest: no promotion is possible.
    skill_contracts_file: Path
    skill_eval_set_sha256: str = Field(pattern=r"^([a-f0-9]{64})?$")
    # Cases in that set: an evaluation counts only when it ran every case (a partial run is refused).
    skill_eval_set_cases: int = Field(ge=0, le=1000)
    skill_promotion_floor: float = Field(ge=0, le=1)
    # Only the isolated evaluation stack may run tasks with pinned candidate versions.
    skill_evaluation_enabled: bool = False
    lease_seconds: int = Field(ge=60)
    poll_seconds: float = Field(gt=0)
    max_attempts: int = Field(ge=1, le=5)
    # Retries wait base * 2^(attempt-1) seconds, capped; a batch holds at most this many items.
    retry_base_seconds: int = Field(ge=1, le=3600)
    retry_max_seconds: int = Field(ge=1, le=86400)
    batch_max_items: int = Field(ge=1, le=500)
    run_seconds: int = Field(ge=30)
    max_model_tokens: int = Field(ge=100, le=4000)
    max_iterations: int = Field(ge=1, le=10)
    approval_seconds: int = Field(ge=60, le=86400)
    http_timeout_seconds: int = Field(ge=1, le=120)
    thinking: bool
    temperature: float = Field(ge=0, le=1)
    provider: str
    provider_key: SecretStr
    db_statement_timeout_ms: int = Field(ge=100, le=120000)
    db_lock_timeout_ms: int = Field(ge=100, le=60000)
    # Bounds a connection attempt, so /health and /ready answer 503 promptly when the database host
    # drops packets instead of waiting for the driver's default (130 s).
    db_connect_timeout_seconds: int = Field(ge=1, le=60)
    # Identity: administrator MFA (TOTP), invitations and password policy.
    mfa_key: SecretStr
    # Optional: the key being rotated out. Secrets sealed under it still open, and are
    # re-sealed under the current key at their next successful use.
    mfa_previous_key: SecretStr = SecretStr("")
    mfa_issuer: str = Field(min_length=2, max_length=60)
    mfa_required_for_owners: bool = True
    mfa_pending_seconds: int = Field(ge=60, le=900)
    mfa_max_attempts: int = Field(ge=1, le=10)
    invitation_seconds: int = Field(ge=600, le=1209600)
    password_min_chars: int = Field(ge=12, le=128)
    # Fixed token allowance for system framing in worst-case spend estimates.
    inference_prompt_overhead_tokens: int = Field(ge=0, le=20000)
    # Inference profile. "local" is the production default. Hosted profiles exist for
    # owner-approved test and evaluation runs on synthetic data, inside a hard spend cap.
    inference_profile: Literal["local", "anthropic", "openrouter"] = "local"
    hosted_inference_approved: bool = False
    inference_budget_usd: float = Field(ge=0, le=100)
    input_price_per_mtok: float = Field(ge=0, le=100)
    output_price_per_mtok: float = Field(ge=0, le=500)
    cache_write_price_multiplier: float = Field(ge=1, le=4)
    cache_read_price_multiplier: float = Field(ge=0, le=1)
    fallback_profile: Literal["none", "openrouter"] = "none"
    fallback_model_id: str = ""
    fallback_provider_key: SecretStr = SecretStr("")
    # Project help assistant (global Rule 24). "retrieval" keeps every answer on the server.
    assistant_enabled: bool = True
    assistant_mode: Literal["retrieval", "model"] = "retrieval"
    assistant_knowledge_file: Path
    # Same shape as the frontend route table: a site path ending in "/".
    assistant_contact_url: str = Field(pattern=r"^/(?:[a-z0-9-]+/)*$")
    assistant_retrieval_limit: int = Field(ge=1, le=8)
    assistant_quoted_entries: int = Field(ge=1, le=3)
    assistant_min_score: float = Field(ge=0, le=20)
    assistant_min_coverage: float = Field(ge=0, le=1)
    # P4-09: "hybrid" grounds answers on local-embedding similarity (lexical-only if the model is down).
    assistant_retrieval: Literal["lexical", "hybrid"] = "lexical"
    # Phase 8 E2: "local" lets the private local model confirm an entry states the answer before it
    # is used (the A8 two-step check); an unavailable check gives the fallback, never a guess.
    assistant_answer_check: Literal["off", "local"]
    assistant_semantic_min_similarity: float = Field(ge=0, le=1)
    assistant_semantic_agreement: float = Field(ge=0, le=1)
    assistant_lexical_bonus: float = Field(ge=0, le=0.5)
    assistant_decline_margin: float = Field(ge=-0.5, le=0.5)
    assistant_max_output_tokens: int = Field(ge=100, le=2000)
    assistant_model_timeout_seconds: int = Field(ge=2, le=60)
    assistant_effort: Literal["low", "medium", "high"] = "low"
    assistant_rate_per_minute: int = Field(ge=1, le=120)
    assistant_rate_window_seconds: int = Field(ge=10, le=3600)
    # Phase 5: operation policies the API checks proposals against (the executor rechecks them).
    action_policies_file: Path
    # Proposals a workspace may have waiting for a decision at once.
    actions_open_limit: int = Field(ge=1, le=500)
    # Phase 6 connectors (memory/phase6-design.md). The API only starts consent and records the
    # returned code; the client secret and every provider call stay with the executor.
    connectors_enabled: bool
    connectors_file: Path
    google_client_id: str = Field(max_length=200)
    google_auth_url: str
    google_redirect_uri: str
    oauth_state_minutes: int = Field(ge=1, le=30)
    # Owner-controlled test recipients (private values in the production environment only).
    gmail_allowed_recipients: list[str] = Field(max_length=50)
    # The one Drive folder uploads may target (an id, not a secret); the executor checks it again.
    drive_folder_id: str = Field(pattern=r"^[A-Za-z0-9_-]{0,100}$")
    telegram_bot_username: str = Field(pattern=r"^[A-Za-z0-9_]{0,64}$")
    telegram_pairing_minutes: int = Field(ge=1, le=30)

    @model_validator(mode="after")
    def knowledge_bounds(self) -> "Settings":
        if self.chunk_overlap_chars * 2 >= self.chunk_chars:
            raise ValueError("chunk_overlap_chars must be less than half of chunk_chars")
        if self.knowledge_top_k > self.knowledge_candidates:
            raise ValueError("knowledge_top_k must not exceed knowledge_candidates")
        reserved = self.context_system_tokens + self.context_question_tokens + self.context_answer_tokens + self.context_memory_tokens
        # The evidence share must hold one whole ASCII chunk with its JSON metadata (bytes bound
        # tokens; a chunk with more bytes per character is cut to the share, never skipped).
        one_chunk = self.chunk_chars + EVIDENCE_ITEM_OVERHEAD_TOKENS
        if self.context_token_budget - reserved < one_chunk:
            raise ValueError("context reservations must leave room for at least one evidence chunk")
        if self.context_answer_tokens < self.max_model_tokens:
            raise ValueError("context_answer_tokens must reserve at least max_model_tokens for the reply")
        # The longest prompt (operator: context + two hand-offs + runtime overhead) must fit the window.
        if self.context_token_budget + 2 * self.context_handoff_tokens + self.inference_prompt_overhead_tokens > self.model_context_tokens:
            raise ValueError("context budget, hand-offs and prompt overhead exceed the model context window")
        # Embeddings post to model_url: only the private local model service may receive document text.
        if self.embedding_provider == "ollama" and self.inference_profile != "local":
            raise ValueError("Local embeddings require the local inference profile")
        if self.knowledge_answer_check == "local" and self.inference_profile != "local":
            raise ValueError("The local answer check requires the local inference profile")
        if bool(self.skill_eval_set_sha256) != bool(self.skill_eval_set_cases):
            raise ValueError("The skill evaluation set digest and its case count are configured together (both or neither)")
        if self.assistant_answer_check == "local" and self.inference_profile != "local":
            raise ValueError("The assistant's local answer check requires the local inference profile")
        return self

    @model_validator(mode="after")
    def connector_boundary(self) -> "Settings":
        if self.connectors_enabled:
            if not self.google_client_id or not self.gmail_allowed_recipients:
                raise ValueError("Connectors need the Google client id and at least one allowed recipient")
            for url in (self.google_auth_url, self.google_redirect_uri):
                parts = urlsplit(url)
                local = parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost"}
                if not (parts.scheme == "https" or local) or not parts.hostname or parts.query or parts.fragment:
                    raise ValueError("Connector URLs must be https (plain http only on the local host)")
        if any(not EMAIL_ADDRESS.fullmatch(address) for address in self.gmail_allowed_recipients):
            raise ValueError("gmail_allowed_recipients must hold plain email addresses")
        return self

    @model_validator(mode="after")
    def batch_fits_queue(self) -> "Settings":
        # A batch larger than the workspace queue could never be accepted; refuse the configuration.
        if self.batch_max_items > self.queue_limit:
            raise ValueError("batch_max_items must not exceed queue_limit")
        return self

    @model_validator(mode="after")
    def inference_boundary(self) -> "Settings":
        if not self.model_id or not self.hermes_revision:
            raise ValueError("Explicit model and pinned Hermes revision required")
        if self.inference_profile == "local":
            url = urlsplit(self.model_url)
            # Deployment networking is the enforcement boundary; no external provider fallback.
            if url.scheme != "http" or url.hostname not in {"model", "127.0.0.1", "localhost"}:
                raise ValueError("Only the isolated local model service is permitted")
            if self.provider != "custom" or self.fallback_profile != "none":
                raise ValueError("The local profile uses the custom provider and has no fallback")
        else:
            if not self.hosted_inference_approved:
                raise ValueError("Hosted inference requires explicit owner approval in configuration")
            if (self.inference_profile, self.provider, self.model_url) not in HOSTED_ENDPOINTS:
                raise ValueError("Hosted profile, provider and endpoint must match the approved provider table")
            if self.inference_budget_usd <= 0 or self.input_price_per_mtok <= 0 or self.output_price_per_mtok <= 0:
                raise ValueError("Hosted inference requires a positive spend cap and configured prices")
            if self.fallback_profile != "none" and (not self.fallback_model_id or not self.fallback_provider_key.get_secret_value()):
                raise ValueError("A configured fallback needs its own model and key")
        if self.assistant_mode == "model" and self.inference_profile != "anthropic":
            raise ValueError("The model-composed assistant requires the approved Anthropic profile")
        if self.cookie_secure and not self.origin.startswith("https://"):
            raise ValueError("Secure deployment requires HTTPS origin")
        for name, value in (("MFA key", self.mfa_key), ("Previous MFA key", self.mfa_previous_key)):
            material = value.get_secret_value()
            if name != "MFA key" and not material:
                continue
            try:
                decoded = base64.urlsafe_b64decode(material.encode())
            except ValueError as error:
                raise ValueError(name + " must be URL-safe base64") from error
            if len(decoded) != 32:
                raise ValueError(name + " must be 32 bytes")
            if self.cookie_secure and not any(decoded):
                raise ValueError("The example MFA key cannot be used in a secure deployment")
        return self

    def mfa_keys(self) -> list[str]:
        return [self.mfa_key.get_secret_value(), self.mfa_previous_key.get_secret_value()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


class BrainSettings(BaseSettings):
    """Non-business credentials only; subprocesses never receive the control-plane DSN."""

    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    model_url: str
    model_id: str
    provider: str
    provider_key: SecretStr
    prompts_file: Path
    run_seconds: int
    max_iterations: int
    max_model_tokens: int
    thinking: bool
    temperature: float


def brain_environment(settings: Settings) -> dict[str, str]:
    names = set(BrainSettings.model_fields) - {"provider_key"}
    values = settings.model_dump(mode="json", include=names)
    environment = {"PRAXIS_" + key.upper(): str(value) for key, value in values.items()}
    environment["PRAXIS_PROVIDER_KEY"] = settings.provider_key.get_secret_value()
    return environment


class BootstrapSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    admin_email: str
    admin_password: SecretStr
    workspace_name: str

    @field_validator("admin_password")
    @classmethod
    def password_length(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < 16:
            raise ValueError("Owner password must contain at least16 characters")
        return value


def get_bootstrap_settings() -> BootstrapSettings:
    return BootstrapSettings()


ROLE_NAME = r"^[a-z_][a-z0-9_]{0,62}$"


class MigrationSettings(BaseSettings):
    """Given only to the one-shot migration job, never to the API or worker."""

    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    migration_database_url: SecretStr
    db_owner_role: str = Field(pattern=ROLE_NAME)
    db_runtime_role: str = Field(pattern=ROLE_NAME)
    # Phase 5 executor login (its own role, created like the runtime role); unset before Phase 5.
    db_executor_role: str | None = Field(default=None, pattern=ROLE_NAME)
    migration_lock_timeout_ms: int = Field(ge=1000, le=300000)

    @model_validator(mode="after")
    def distinct_roles(self) -> "MigrationSettings":
        if len({self.db_owner_role, self.db_runtime_role, self.db_executor_role or ""} - {""}) != (3 if self.db_executor_role else 2):
            raise ValueError("Schema owner, runtime and executor roles must differ")
        return self


def get_migration_settings() -> MigrationSettings:
    return MigrationSettings()


class ExecutorSettings(BaseSettings):
    """Phase 5: given only to the action executor, never to the API or worker.

    The executor holds the connector credential and its own database login; nothing else does.
    """

    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    executor_database_url: SecretStr
    db_statement_timeout_ms: int = Field(ge=100, le=60000)
    db_lock_timeout_ms: int = Field(ge=100, le=60000)
    db_connect_timeout_seconds: int = Field(ge=1, le=60)
    executor_id: str = Field(pattern=r"^[a-z0-9-]{3,40}$")
    # Pausing stops new claims; reservations, approvals and receipts stay as they are.
    executor_paused: bool
    executor_poll_seconds: float = Field(ge=0.2, le=60)
    executor_lease_seconds: int = Field(ge=10, le=600)
    executor_provider_timeout_seconds: float = Field(ge=0.5, le=30)
    executor_reconcile_attempts: int = Field(ge=1, le=20)
    executor_reconcile_seconds: int = Field(ge=1, le=3600)
    # connection name -> provider base URL. The only destinations the executor may reach.
    executor_connections: dict[str, str] = Field(min_length=1)
    # Hosts allowed to resolve to private (RFC 1918 / unique-local) addresses: the self-hosted
    # simulator on the isolated actions network. Loopback, link-local and metadata never are.
    executor_private_hosts: list[str]
    connector_token: SecretStr
    action_policies_file: Path
    # Phase 6. Fixed provider endpoints (name -> base URL): the only external destinations.
    connectors_enabled: bool
    connectors_file: Path
    google_client_id: str = Field(max_length=200)
    google_client_secret: SecretStr
    google_redirect_uri: str
    google_endpoints: dict[str, str]
    # AES-256-GCM key for provider tokens (base64 of 32 bytes) and its id, kept beside each token.
    # After a rotation the earlier keys stay listed (id -> key) so older tokens still open; each is
    # re-encrypted with the current key the next time it is used.
    token_key: SecretStr
    token_key_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    token_previous_keys: dict[str, SecretStr] = Field(max_length=5)
    # Owner-controlled Google accounts that may be connected (private configuration); any other
    # account is revoked at once and the connection fails.
    google_allowed_accounts: list[str] = Field(max_length=20)
    gmail_test_subject: str = Field(min_length=8, max_length=80)
    gmail_allowed_recipients: list[str] = Field(max_length=50)
    gmail_sync_seconds: int = Field(ge=10, le=3600)
    gmail_sync_batch: int = Field(ge=1, le=50)
    # The most message ids one listing reads (pages of up to 100); reading resumes past them.
    gmail_list_max: int = Field(ge=10, le=1000)
    drive_folder_id: str = Field(pattern=r"^[A-Za-z0-9_-]{0,100}$")
    telegram_bot_token: SecretStr
    telegram_api_base: str
    # How often the executor reads Telegram, and how long one read may wait (long polling holds
    # the loop, so keep it short: approved actions must not wait behind it).
    telegram_poll_seconds: int = Field(ge=1, le=3600)
    telegram_poll_timeout_seconds: int = Field(ge=0, le=50)
    # At most this many updates per read: a flood of messages to the bot cannot hold the loop.
    telegram_updates_per_poll: int = Field(ge=1, le=100)
    notification_attempts: int = Field(ge=1, le=10)
    # First wait after a failed notification; doubles per attempt (Telegram's retry_after wins).
    notification_backoff_seconds: int = Field(ge=1, le=3600)
    # Phase 7 (D7): the executor reports a stopped worker; the alert texts come from the catalog.
    alerts_file: Path
    alert_heartbeat_stale_seconds: int = Field(ge=30, le=86400)
    alert_check_seconds: int = Field(ge=5, le=3600)

    @model_validator(mode="after")
    def connector_secrets(self) -> "ExecutorSettings":
        if not self.connectors_enabled:
            return self
        if not self.google_client_id or len(self.google_client_secret.get_secret_value()) < 10:
            raise ValueError("Connectors need the Google client id and secret")
        try:
            key = base64.b64decode(self.token_key.get_secret_value(), validate=True)
        except ValueError as problem:
            raise ValueError("token_key must be base64") from problem
        if len(key) != 32:
            raise ValueError("token_key must hold exactly 32 bytes (AES-256)")
        for key_id, previous in self.token_previous_keys.items():
            if key_id == self.token_key_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", key_id):
                raise ValueError("token_previous_keys ids must be distinct from token_key_id and well formed")
            try:
                if len(base64.b64decode(previous.get_secret_value(), validate=True)) != 32:
                    raise ValueError("every previous token key must hold exactly 32 bytes")
            except ValueError as problem:
                raise ValueError("every previous token key must be base64 of 32 bytes") from problem
        if not self.google_allowed_accounts or any(not EMAIL_ADDRESS.fullmatch(address) for address in self.google_allowed_accounts):
            raise ValueError("google_allowed_accounts must list the owner-controlled Google accounts")
        for name, url in {**self.google_endpoints, "telegram": self.telegram_api_base}.items():
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError("Provider endpoint " + name + " must be a plain https URL")
        missing = {"token", "revoke", "gmail", "drive", "drive_upload"} - set(self.google_endpoints)
        if missing:
            raise ValueError("google_endpoints is missing " + ", ".join(sorted(missing)))
        if any(not EMAIL_ADDRESS.fullmatch(address) for address in self.gmail_allowed_recipients):
            raise ValueError("gmail_allowed_recipients must hold plain email addresses")
        if self.telegram_poll_timeout_seconds + 5 > self.executor_lease_seconds:
            raise ValueError("telegram_poll_timeout_seconds must leave room inside the executor lease")
        return self

    @model_validator(mode="after")
    def destinations(self) -> "ExecutorSettings":
        for name, url in self.executor_connections.items():
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError("Connection " + name + " needs a plain http(s) base URL")
            if parts.scheme == "http" and parts.hostname not in self.executor_private_hosts:
                raise ValueError("Connection " + name + " may use plain http only on the private actions network")
        if len(self.connector_token.get_secret_value()) < 24:
            raise ValueError("Connector token must contain at least 24 characters")
        # A provider call ends within 1.25 x the timeout (each phase gets a quarter, plus one last
        # read). A claim must outlive it, or a second executor could take over mid-call.
        if self.executor_lease_seconds < 2 * self.executor_provider_timeout_seconds:
            raise ValueError("executor_lease_seconds must be at least twice the provider timeout")
        # A missing record is final only after any request still in flight has ended.
        if self.executor_reconcile_seconds < 2 * self.executor_provider_timeout_seconds:
            raise ValueError("executor_reconcile_seconds must be at least twice the provider timeout")
        return self


def get_executor_settings() -> ExecutorSettings:
    return ExecutorSettings()


class SimulatorSettings(BaseSettings):
    """The self-hosted provider simulator (test-only; it sends nothing anywhere)."""

    model_config = SettingsConfigDict(env_prefix="PRAXIS_", env_file=None, extra="ignore", hide_input_in_errors=True)
    connector_token: SecretStr
    simulator_journal: Path
    # Listens only on the isolated actions network (deploy/core/compose.yaml).
    simulator_host: str
    simulator_port: int = Field(ge=1024, le=65535)
    # How long the "accept then time out" and "slow" failure modes wait.
    simulator_hang_seconds: float = Field(ge=0.1, le=120)
    simulator_slow_seconds: float = Field(ge=0, le=30)


def get_simulator_settings() -> SimulatorSettings:
    return SimulatorSettings()


class DeploymentSettings(BaseSettings):
    """Compose values are separately owned and never injected wholesale into API/worker processes."""

    model_config = SettingsConfigDict(env_prefix="", env_file=None, extra="ignore", hide_input_in_errors=True)
    praxis_core_image: str
    praxis_db_image: str
    praxis_model_image: str
    praxis_image: str
    praxis_edge_login_per_minute: int = Field(ge=1, le=120)
    praxis_edge_login_burst: int = Field(ge=1, le=20)
    praxis_port: int = Field(ge=1024, le=65535)
    praxis_release_dir: str
    praxis_subnet: str
    praxis_private_subnet: str
    # Phase 5: the executor and simulator only; no other service joins it.
    praxis_actions_subnet: str
    # Phase 6: the executor's only outbound route (Google and Telegram); no other service joins it.
    praxis_egress_subnet: str
    # Phase 6: internal network between the API and the website containers (the API has no route out).
    praxis_gateway_subnet: str
    postgres_user: str
    postgres_password: SecretStr
    postgres_db: str
    app_db_user: str
    app_db_password: SecretStr
    executor_db_user: str
    executor_db_password: SecretStr
    ollama_host: str
    ollama_num_parallel: int = Field(ge=1, le=1)
    # Two: the chat model and the embedding model stay co-resident (measured 3.8 GiB of the 6 GiB
    # model limit on 2026-12-05), so a retrieval call never evicts the chat model.
    ollama_max_loaded_models: int = Field(ge=1, le=2)
    ollama_keep_alive: str
    # Equal to the application's model_context_tokens (checked by the release environment script).
    ollama_context_length: int = Field(ge=2048, le=131072)
