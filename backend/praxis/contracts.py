from datetime import datetime, time
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Login(Contract):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class WorkspaceInput(Contract):
    name: str = Field(min_length=2, max_length=80)


# Printable ASCII only: Python and PostgreSQL lowercase some non-ASCII letters differently,
# which would break the stored email = lower(email) rule. Internationalised addresses are a
# recorded non-goal for this release.
EMAIL_PATTERN = r"^[!-?A-~]{1,64}@[!-?A-~]{1,189}$"
# Task contract bounds, published through /capabilities so the console never restates them.
REQUEST_MIN_CHARS = 10
EVIDENCE_MAX_ITEMS = 10
TITLE_MAX_CHARS = 160
CLIENT_MAX_CHARS = 120
RECIPIENT_MAX_CHARS = 254
RECIPIENT_MIN_CHARS = 3
# Phase 7 schedule contract bounds (published in /capabilities for the console form).
SCHEDULE_NAME_MAX_CHARS = 120
SCHEDULE_INTERVAL_MAX_MINUTES = 10080
TIMEZONE_MAX_CHARS = 64
# Must equal the skill_evaluations.set_name check in migration 0010.
SKILL_EVAL_SET_NAME_MAX_CHARS = 80
# Knowledge and memory contract bounds (also published through /capabilities).
DOCUMENT_MIN_CHARS = 20
SOURCE_MAX_CHARS = 500
QUESTION_MIN_CHARS = 3
QUESTION_MAX_CHARS = 1000
EPISODE_SUMMARY_MIN_CHARS = 10
EPISODE_SUMMARY_MAX_CHARS = 3000
WorkspaceRole = Literal["owner", "operator", "approver", "auditor"]
ALL_WORKSPACE_ROLES: tuple[WorkspaceRole, ...] = ("owner", "operator", "approver", "auditor")
# Who may propose or change work, and who may decide it. The API and the executor's recheck share these.
EDIT_ROLES: frozenset[str] = frozenset({"owner", "operator"})
DECIDE_ROLES: frozenset[str] = frozenset({"owner", "approver"})
# Phase 5 request limits, published to the console through /capabilities ("actionLimits").
ACTION_TARGET_MAX_CHARS = 200
ACTION_REASON_MAX_CHARS = 500
ACTION_RESOLVE_REASON_MIN_CHARS = 10
# Context budgets count UTF-8 bytes of the text exactly as the model receives it (JSON-escaped).
# The local model's tokenizer is byte-level BPE: no token covers less than one byte, so bytes are an
# upper bound on tokens for every script, digit run and escape sequence (about four times the real
# count for English prose: safe, never an overflow). Template tokens sit in the prompt overhead.
# Bytes for one evidence item's JSON besides its text (ids, a 160-character ASCII title, positions,
# keys); longer non-ASCII titles are still counted exactly when the item is charged.
EVIDENCE_ITEM_OVERHEAD_TOKENS = 300
InvitableRole = Literal["operator", "approver", "auditor"]


class InvitationInput(Contract):
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)
    role: InvitableRole


class RoleChange(Contract):
    role: WorkspaceRole


class AcceptInvitation(Contract):
    token: str = Field(min_length=20, max_length=128)
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)
    # Minimum length is enforced from settings; this bound only limits work per request.
    password: str = Field(min_length=1, max_length=1024)


class SecondFactor(Contract):
    # A six-digit authenticator code or a 20-character recovery code.
    code: str = Field(min_length=6, max_length=40)


# Longest media type accepted for an upload (type/subtype, lowercase).
MEDIA_TYPE_MAX_CHARS = 100


class DocumentInput(Contract):
    title: str = Field(min_length=1, max_length=TITLE_MAX_CHARS)
    content: str = Field(min_length=DOCUMENT_MIN_CHARS, max_length=100000)
    source: str = Field(min_length=1, max_length=SOURCE_MAX_CHARS)
    # Shape only here; the configured allowlist (settings.knowledge_media_types) is checked by the
    # handler, so a refused type is audited like every other refusal.
    media_type: str = Field(default="text/plain", min_length=3, max_length=MEDIA_TYPE_MAX_CHARS, pattern=r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
    # Which workspace roles may read it; the owner always may. Default: every role.
    allowed_roles: list[WorkspaceRole] = Field(default_factory=lambda: list(ALL_WORKSPACE_ROLES), min_length=1, max_length=4)


class KnowledgeQuestion(Contract):
    question: str = Field(min_length=QUESTION_MIN_CHARS, max_length=QUESTION_MAX_CHARS)


class EpisodeCorrection(Contract):
    summary: str = Field(min_length=EPISODE_SUMMARY_MIN_CHARS, max_length=EPISODE_SUMMARY_MAX_CHARS)


class TaskInput(Contract):
    request: str = Field(min_length=REQUEST_MIN_CHARS, max_length=10000)
    client: str = Field(min_length=1, max_length=CLIENT_MAX_CHARS)
    recipient: str = Field(min_length=RECIPIENT_MIN_CHARS, max_length=RECIPIENT_MAX_CHARS)
    account: Literal["internal-drafts"]
    document_ids: list[UUID] = Field(min_length=1, max_length=EVIDENCE_MAX_ITEMS)


class BatchItem(TaskInput):
    # Positions of earlier items in the same batch that must complete first (keeps the graph acyclic).
    depends_on: list[int] = Field(default_factory=list, max_length=10)


class BatchInput(Contract):
    title: str = Field(min_length=1, max_length=TITLE_MAX_CHARS)
    # The upper bound here only limits parsing work; the configured batch limit applies after.
    items: list[BatchItem] = Field(min_length=1, max_length=500)


class Decision(Contract):
    decision: Literal["approve", "reject"]
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class TaskActionChoice(BaseModel):
    """Phase 6: send a task's draft through an account connection (gmail-<id>) instead of the simulator."""

    model_config = ConfigDict(extra="forbid")
    connection: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{2,63}$")


class ConnectionStart(BaseModel):
    """Phase 6: which Google account connection to start (scopes come from the registry)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["gmail", "drive"]


class ActionProposal(Contract):
    """Phase 5: what a person proposes; the server builds the manifest. Whether the assistant drafted
    it is decided by the server (the task-draft endpoint), never by the client."""

    operation: str = Field(pattern=r"^[a-z][a-z_]{2,63}$")
    connection: str = Field(pattern=r"^[a-z][a-z0-9_-]{2,63}$")
    target: str = Field(min_length=3, max_length=ACTION_TARGET_MAX_CHARS)
    fields: dict[str, str] = Field(min_length=1, max_length=10)
    evidence_ids: list[UUID] = Field(min_length=1, max_length=EVIDENCE_MAX_ITEMS)
    task_id: UUID | None = None
    # A changed proposal replaces this one; its approval (if any) does not carry over.
    supersedes: UUID | None = None


class ActionApproval(Contract):
    manifest_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ActionReason(Contract):
    reason: str = Field(default="", max_length=ACTION_REASON_MAX_CHARS)


class ActionResolution(Contract):
    """A person settles what the provider could not answer."""

    outcome: Literal["accepted", "failed"]
    reason: str = Field(min_length=ACTION_RESOLVE_REASON_MIN_CHARS, max_length=ACTION_REASON_MAX_CHARS)


class BrainBlocked(Contract):
    status: Literal["blocked"]
    reason: str = Field(min_length=10, max_length=1000)


class BrainOutput(Contract):
    status: Literal["ready"]
    summary: str = Field(min_length=10, max_length=3000)
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=20, max_length=6000)
    commitments: list[str] = Field(max_length=20)
    source_ids: list[UUID] = Field(min_length=1, max_length=10)


class ScheduleInput(Contract):
    """Phase 7 (D1): a task template plus a cadence in an IANA time zone."""

    name: str = Field(min_length=1, max_length=SCHEDULE_NAME_MAX_CHARS)
    template: TaskInput
    cadence: Literal["interval", "daily", "weekly"]
    interval_minutes: int | None = Field(default=None, ge=1, le=SCHEDULE_INTERVAL_MAX_MINUTES)
    at_time: time | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)
    timezone: str = Field(min_length=1, max_length=TIMEZONE_MAX_CHARS, pattern=r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")
    missed_policy: Literal["skip", "run_once"]


class ScheduleChange(Contract):
    paused: bool


class AssistantFeedback(Contract):
    """Phase 7 (D12): a verdict on one answer. No free text, and never the question."""

    knowledge_version: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._+-]+$")
    helpful: bool
    grounded: bool


class SkillCandidate(Contract):
    """Phase 9 (F1): a new version of a workflow role prompt."""

    role: Literal["coordinator", "researcher", "operator"]
    body: str = Field(min_length=20, max_length=6000)


class SkillPromotion(Contract):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class SkillRejection(Contract):
    note: str = Field(min_length=3, max_length=300)


class SkillRollback(Contract):
    role: Literal["coordinator", "researcher", "operator"]


class SkillEvaluation(Contract):
    """An evaluation-runner result for one exact version (bound by digest), recorded by the administrator."""

    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    set: str = Field(min_length=1, max_length=SKILL_EVAL_SET_NAME_MAX_CHARS)
    set_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cases: int = Field(ge=1, le=1000)
    repeats: int = Field(ge=1, le=10)
    score: float = Field(ge=0, le=1)
    run_at: datetime


class EvaluationTaskInput(TaskInput):
    """Evaluation stack only: a task that runs with pinned skill versions ({"role": "<skill id>"})."""

    skill_override: dict[Literal["coordinator", "researcher", "operator"], UUID] = Field(min_length=1, max_length=3)
