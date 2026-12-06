"""PostgreSQL is the single durable workflow owner. Hermes is a bounded activity."""

import json
import logging
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import exports, knowledge, scheduler, skills, spend, watchdog
from .brain import INTERRUPTED_EXIT
from .contracts import BrainBlocked, BrainOutput

# The worker is the control plane for every workspace, so it always uses system scope.
from .db import require_current_schema
from .db import system_database as database
from .observability import configure, log_event
from .security import payload_hash
from .settings import FALLBACK_ENDPOINTS, brain_environment, get_settings

log = logging.getLogger("praxis.worker")


def emit(connection, task_id, kind, detail):
    connection.execute("INSERT INTO events(task_id,kind,detail) VALUES(%s,%s,%s)", (task_id, kind, Jsonb(detail)))


# Failure taxonomy (tasks.failure_class). Retryable classes go back to the queue with backoff
# while attempts remain; once exhausted, and for poison items at once, the task is dead-lettered
# for a person to inspect and requeue. Blocked outcomes are business results, not failures to retry.
RETRYABLE = frozenset({"transient", "invalid_output"})
DEAD_LETTER = frozenset({"transient", "invalid_output", "budget", "lease_exhausted", "poison"})
SETTLED_UNSUCCESSFULLY = ("failed", "cancelled", "rejected", "blocked")


def classify(error: BaseException) -> str:
    if isinstance(error, spend.BudgetExhausted):
        return "budget"
    if isinstance(error, (TimeoutError, ProviderFailure)):
        return "transient"
    # Malformed JSON, schema violations and citations outside the permitted evidence.
    if isinstance(error, ValueError):
        return "invalid_output"
    return "poison"


def backoff_seconds(settings, attempt: int) -> int:
    return min(settings.retry_max_seconds, settings.retry_base_seconds * 2 ** max(0, attempt - 1))


def claim():
    settings = get_settings()
    with database() as connection:
        # Expired planning leases are safe to retry: these activities have no external writes.
        expired = connection.execute(
            "UPDATE tasks SET status=CASE WHEN attempt>=%s THEN 'failed' ELSE 'queued' END,"
            "failure_class=CASE WHEN attempt>=%s THEN 'lease_exhausted' ELSE 'transient' END,"
            "dead_lettered_at=CASE WHEN attempt>=%s THEN now() END,"
            # An interrupted worker is not a failing provider: recover at once, without backoff.
            "next_attempt_at=NULL,stage='recovered',error='Worker lease expired; read-only planning interrupted',lease_token=NULL,lease_until=NULL,updated_at=now() "
            "WHERE status='running' AND lease_until<now() RETURNING id,status",
            (settings.max_attempts,) * 3,
        ).fetchall()
        for expired_task in expired:
            emit(connection, expired_task["id"], "worker.recovered", {"status": expired_task["status"]})
        # A task whose prerequisite ended without completing can never start: block it, which in
        # turn blocks its own dependents on later passes.
        stranded = connection.execute(
            "UPDATE tasks t SET status='blocked',failure_class='dependency',stage='blocked',error='A task this one depends on did not complete',updated_at=now() "
            "WHERE t.status='queued' AND EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on "
            "WHERE d.task_id=t.id AND p.status = ANY(%s)) RETURNING id",
            (list(SETTLED_UNSUCCESSFULLY),),
        ).fetchall()
        for blocked_task in stranded:
            emit(connection, blocked_task["id"], "task.blocked", {"reason": "dependency"})
        # Fair share (D5): the workspace that has waited longest since its last claim goes first,
        # then its oldest ready task, so one busy workspace cannot starve the others.
        task = connection.execute(
            "SELECT t.* FROM tasks t LEFT JOIN workspace_turns w ON w.workspace_id=t.workspace_id "
            "WHERE t.status='queued' AND (t.next_attempt_at IS NULL OR t.next_attempt_at<=now()) "
            "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status<>'completed') "
            "ORDER BY w.last_claimed_at NULLS FIRST,t.created_at,t.batch_position NULLS FIRST FOR UPDATE OF t SKIP LOCKED LIMIT 1"
        ).fetchone()
        if not task:
            return None
        connection.execute(
            "INSERT INTO workspace_turns VALUES(%s,clock_timestamp()) ON CONFLICT(workspace_id) DO UPDATE SET last_claimed_at=clock_timestamp()",
            (task["workspace_id"],),
        )
        # Phase 9 (F3): the approved role versions this task runs with, recorded on the task.
        skills.seed(connection, settings.prompts_file)
        try:
            chosen = skills.for_task(connection, task.get("skill_override"), settings.skill_evaluation_enabled)
        except skills.SkillRefused as refused:
            connection.execute(
                "UPDATE tasks SET status='failed',failure_class='poison',stage='failed',error=%s,dead_lettered_at=now(),updated_at=now() WHERE id=%s",
                (str(refused), task["id"]),
            )
            emit(connection, task["id"], "task.failed", {"reason": "skill_override_refused"})
            return None
        digests = {role: {"id": str(row["id"]), "version": row["version"], "digest": row["digest"]} for role, row in chosen.items()}
        token = uuid4()
        connection.execute(
            "UPDATE tasks SET status='running',stage='context',attempt=attempt+1,lease_token=%s,lease_until=now()+make_interval(secs=>%s),updated_at=now(),error=NULL,skill_digests=%s WHERE id=%s",
            (token, settings.lease_seconds, Jsonb(digests), task["id"]),
        )
        task["skills"] = {role: row["body"] for role, row in chosen.items()}
        task["lease_token"] = token
        task["attempt"] += 1
        emit(
            connection,
            task["id"],
            "worker.claimed",
            # Per attempt: a retry may run with a newer approved version, and tasks.skill_digests then
            # holds only the latest; the events keep every attempt's versions.
            {
                "attempt": task["attempt"],
                "trace_id": str(token),
                "hermes_revision": settings.hermes_revision,
                "model": settings.model_id,
                "skill_digests": digests,
            },
        )
        return task


def heartbeat(task, stage=None):
    with database() as connection:
        connection.execute("INSERT INTO worker_heartbeats VALUES('primary',now()) ON CONFLICT(service) DO UPDATE SET updated_at=now()")
        current = connection.execute(
            "UPDATE tasks SET lease_until=now()+make_interval(secs=>%s),stage=COALESCE(%s,stage),updated_at=now() WHERE id=%s AND status='running' AND lease_token=%s RETURNING id",
            (get_settings().lease_seconds, stage, task["id"], task["lease_token"]),
        ).fetchone()
        return bool(current)


class ProviderFailure(RuntimeError):
    """The model runtime or provider failed; another approved provider may succeed."""


Route = tuple[str, str, str, dict[str, str]]


def provider_routes(settings) -> list[Route]:
    """Primary route, plus the owner-approved fallback route for hosted test profiles."""
    routes: list[Route] = [("primary", settings.inference_profile, settings.model_id, {})]
    if settings.inference_profile != "local" and settings.fallback_profile != "none":
        provider, url = FALLBACK_ENDPOINTS[settings.fallback_profile]
        overrides = {
            "PRAXIS_PROVIDER": provider,
            "PRAXIS_MODEL_URL": url,
            "PRAXIS_MODEL_ID": settings.fallback_model_id,
            "PRAXIS_PROVIDER_KEY": settings.fallback_provider_key.get_secret_value(),
        }
        routes.append(("fallback", settings.fallback_profile, settings.fallback_model_id, overrides))
    return routes


def invoke(task, role, context):
    settings = get_settings()
    routes = provider_routes(settings)
    for index, route in enumerate(routes):
        try:
            return run_role(task, role, context, route)
        except ProviderFailure:
            if index == len(routes) - 1:
                raise
            with database() as connection:
                emit(connection, task["id"], "agent.fallback", {"role": role, "from": route[1], "to": routes[index + 1][1]})
    raise ProviderFailure("No inference route available")


def system_text(task, role) -> str:
    """The approved (or, on the eval stack, pinned) version of this role's prompt for this task."""
    chosen = task.get("skills") or {}
    if role in chosen:
        return chosen[role]
    return json.loads(get_settings().prompts_file.read_text()).get(role, "")


def run_role(task, role, context, route):
    settings = get_settings()
    label, profile, model, overrides = route
    if not heartbeat(task, role):
        raise InterruptedError("Task cancelled or execution lease lost")
    reservation = None
    if profile != "local":
        system_chars = len(system_text(task, role))
        amount = spend.worst_case(settings, len(context) + system_chars, settings.max_iterations)
        reservation = spend.reserve(settings, purpose="workflow", model=model, profile=profile, amount=amount, task_id=task["id"])
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    usage: dict = {}
    started = time.monotonic()
    try:
        # A unique home contains no customer files outside this single bounded task context.
        with tempfile.TemporaryDirectory(prefix="hermes-", dir=settings.runtime_dir) as home:
            environment = brain_environment(settings)
            environment.update(overrides)
            environment["HERMES_HOME"] = home
            with tempfile.TemporaryFile(mode="w+b") as output, tempfile.TemporaryFile(mode="w+b") as error:
                with subprocess.Popen(
                    [sys.executable, "-m", "praxis.brain"], stdin=subprocess.PIPE, stdout=output, stderr=error, env=environment
                ) as process:
                    try:
                        if process.stdin is None:
                            raise RuntimeError("Worker input pipe unavailable")
                        process.stdin.write(json.dumps({"role": role, "context": context, "system": system_text(task, role)}).encode())
                        process.stdin.close()
                        while process.poll() is None:
                            if time.monotonic() - started > settings.run_seconds or not heartbeat(task):
                                process.terminate()
                                try:
                                    process.wait(timeout=settings.http_timeout_seconds)
                                except subprocess.TimeoutExpired:
                                    process.kill()
                                raise TimeoutError("Role time budget exceeded or task cancelled")
                            time.sleep(settings.poll_seconds)
                        if process.returncode == INTERRUPTED_EXIT:
                            raise TimeoutError("Role stopped by its own time or iteration budget")
                        if process.returncode:
                            # Raw provider errors may contain document text; keep public error bounded/generic.
                            raise ProviderFailure("Hermes activity failed; model/runtime health requires attention")
                        output.seek(0)
                        data = json.load(output)
                    finally:
                        if process.poll() is None:
                            process.kill()
        usage = data.get("usage") or {}
    finally:
        actual = None
        if reservation is not None:
            actual = spend.settle(settings, reservation, usage)
    with database() as connection:
        current = connection.execute(
            "SELECT id FROM tasks WHERE id=%s AND status='running' AND lease_token=%s FOR UPDATE", (task["id"], task["lease_token"])
        ).fetchone()
        if not current:
            raise InterruptedError("Task lease lost")
        emit(
            connection,
            task["id"],
            "agent.completed",
            {
                "role": role,
                "seconds": round(time.monotonic() - started, 2),
                "api_calls": data["api_calls"],
                "route": label,
                "profile": profile,
                "model": model,
                "input_tokens": usage.get("input_tokens"),
                "cache_write_tokens": usage.get("cache_write_tokens"),
                "cache_read_tokens": usage.get("cache_read_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "cost_usd": None if actual is None else str(actual),
            },
        )
    return data["output"]


def execute(task):
    settings = get_settings()
    request = task["request"]
    # Embedded before the transaction: no row lock is held while the model answers.
    vector = knowledge.query_vector(settings, knowledge.embedder(settings), request["request"])
    with database() as connection:
        # The requester's current role decides which evidence remains readable (system scope adds
        # the same filter the row policies apply to the requester's own requests).
        member = connection.execute(
            "SELECT role FROM members WHERE user_id=%s AND workspace_id=%s", (task["owner_id"], task["workspace_id"])
        ).fetchone()
        role = member["role"] if member else None
        documents = (
            connection.execute(
                "SELECT id,title,source,version,content_hash FROM documents WHERE workspace_id=%s AND active AND deleted_at IS NULL"
                " AND id=ANY(%s::uuid[]) AND %s = ANY(allowed_roles) AND allowed_roles @> %s::text[]",
                (task["workspace_id"], request["document_ids"], role, knowledge.SHARED),
            ).fetchall()
            if role
            else []
        )
        chunks: list = []
        if documents and role:
            selected = [d["id"] for d in documents]
            # Documents stored before migration 0006 are chunked on first use (same as the idle backfill).
            knowledge.chunk_pending(connection, settings, limit=len(selected), document_ids=selected)
            chunks = knowledge.search(
                connection,
                settings,
                task["workspace_id"],
                request["request"],
                role=role,
                shared=True,
                document_ids=selected,
                vector=vector,
                top_k=settings.knowledge_candidates,
            ) or knowledge.leading(connection, settings, task["workspace_id"], selected, role)
        memory = knowledge.episodes(connection, settings, task["workspace_id"]) if documents else []
    if not documents:
        settle(task, "blocked", "No accessible active evidence remains", failure_class="no_evidence")
        return
    if not chunks:
        settle(task, "blocked", "The selected evidence has no readable text", failure_class="no_evidence")
        return
    assembled = knowledge.assemble(settings, request["request"], chunks, memory, client=request["client"])
    report = {
        "template": assembled["template"],
        "budget": assembled["budget"],
        "questionClipped": assembled["questionClipped"],
        "chunks": [[item["id"], item["version"], item["ordinal"]] for item in assembled["evidence"]],
    }
    log_event(log, "worker.context", task_id=str(task["id"]), **report)
    # Stored per task (A7): which chunks and how much of the budget each run used.
    with database() as connection:
        emit(connection, task["id"], "task.context", report)
    if not assembled["evidence"]:
        settle(task, "blocked", "No selected evidence fits the context budget", failure_class="no_evidence")
        return
    # Only budgeted text reaches the model: the clipped question, the evidence and memory that fit,
    # and hand-offs capped at their reservation (settings.knowledge_bounds checks the total fits).
    context = json.dumps(
        {"request": assembled["question"], "client": request["client"], "evidence": assembled["evidence"], "workspace_memory": assembled["memory"]},
        ensure_ascii=False,
    )
    plan = knowledge.clip(invoke(task, "coordinator", context), settings.context_handoff_tokens)
    research = knowledge.clip(
        invoke(task, "researcher", context + "\nCoordinator proposal (not evidence):\n" + plan), settings.context_handoff_tokens
    )
    output = invoke(task, "operator", context + "\nEvidence review (not new evidence):\n" + research)
    parsed = output.strip()
    if parsed.startswith("```"):
        lines = parsed.splitlines()
        parsed = "\n".join(lines[1:-1])
    decoded = json.loads(parsed)
    if isinstance(decoded, dict) and decoded.get("status") == "blocked":
        blocked = BrainBlocked.model_validate(decoded)
        settle(task, "blocked", blocked.reason)
        return
    result = BrainOutput.model_validate(decoded)
    # Citable: documents whose text was actually in the assembled evidence, not merely selected.
    included = {item["id"] for item in assembled["evidence"]}
    known = {str(d["id"]): d["content_hash"] for d in documents if str(d["id"]) in included}
    cited = {str(i) for i in result.source_ids}
    if not cited.issubset(known):
        raise ValueError("Model cited sources outside permitted evidence")
    expiry = datetime.now(timezone.utc) + timedelta(seconds=settings.approval_seconds)
    action = {
        "workspace_id": str(task["workspace_id"]),
        "actor_id": str(task["owner_id"]),
        "expires_at": expiry.isoformat(),
        "task_id": str(task["id"]),
        "account": request["account"],
        "recipient": request["recipient"],
        "operation": "record_draft_and_commitments",
        "subject": result.subject,
        "body": result.body,
        "commitments": result.commitments,
        "source_ids": sorted(cited),
        "source_hashes": {key: known[key] for key in sorted(cited)},
    }
    fingerprint = payload_hash(action)
    with database() as connection:
        current = connection.execute(
            "SELECT id FROM tasks WHERE id=%s AND status='running' AND lease_token=%s FOR UPDATE", (task["id"], task["lease_token"])
        ).fetchone()
        if not current:
            raise InterruptedError("Task cancelled or lease lost before proposal")
        connection.execute(
            "INSERT INTO approvals(task_id,workspace_id,payload,payload_hash,expires_at) VALUES(%s,%s,%s,%s,%s)",
            (task["id"], task["workspace_id"], Jsonb(action), fingerprint, expiry),
        )
        connection.execute(
            "UPDATE tasks SET status='approval',stage='awaiting_review',result=%s,lease_token=NULL,lease_until=NULL,updated_at=now() WHERE id=%s",
            (Jsonb(result.model_dump(mode="json")), task["id"]),
        )
        emit(connection, task["id"], "approval.requested", {"payload_hash": fingerprint, "source_ids": sorted(cited)})


def settle(task, status, error, failure_class=None):
    """Record an outcome, fenced by the lease: a worker that lost its lease cannot settle the task."""
    settings = get_settings()
    retry_at = None
    if status == "queued":
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds(settings, task["attempt"]))
    dead = status == "failed" and failure_class in DEAD_LETTER
    with database() as connection:
        changed = connection.execute(
            "UPDATE tasks SET status=%s,error=%s,failure_class=%s,next_attempt_at=%s,dead_lettered_at=CASE WHEN %s THEN now() END,"
            "lease_token=NULL,lease_until=NULL,updated_at=now() WHERE id=%s AND status='running' AND lease_token=%s RETURNING id",
            (status, error, failure_class, retry_at, dead, task["id"], task["lease_token"]),
        ).fetchone()
        if changed:
            detail = {"reason": error, "failure_class": failure_class}
            if retry_at:
                detail["retry_at"] = retry_at.isoformat()
            emit(connection, task["id"], "task." + status, detail)
            if dead:
                emit(connection, task["id"], "task.dead_lettered", {"failure_class": failure_class})


def maintain_knowledge() -> None:
    """Idle-time knowledge upkeep: chunk pre-0006 documents, then embed one bounded batch.

    Failures never stop the worker: unembedded chunks stay searchable lexically.
    """
    settings = get_settings()
    try:
        with database() as connection:
            # Phase 6: Gmail test messages the executor staged become documents (then chunked below).
            ingested = knowledge.ingest_inbound(connection, settings, settings.knowledge_backfill_documents)
        with database() as connection:
            chunked = knowledge.chunk_pending(connection, settings)
        embedded = knowledge.embed_pending(settings, knowledge.embedder(settings))
        if ingested or chunked or embedded:
            log_event(log, "knowledge.maintained", ingested=ingested, chunked=chunked, embedded=embedded)
    except Exception as error:
        log_event(log, "knowledge.maintenance_failed", error_type=type(error).__name__)


def main():
    configure()
    require_current_schema()
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    sweep_due = 0.0
    purge_due = 0.0
    # Database time of this worker's previous successful scheduler pass. Between two passes the worker
    # was up (perhaps running a task for minutes), so occurrences due in that gap are on time, not
    # missed (D3). Reset after any failure: a gap that spans an outage is downtime.
    last_pass = None
    while not stopping:
        try:
            with database() as connection:
                beat = connection.execute(
                    "INSERT INTO worker_heartbeats VALUES('primary',now()) ON CONFLICT(service) DO UPDATE SET updated_at=now() RETURNING updated_at"
                ).fetchone()
            # Schedules first, every pass; the pass after a long task still runs what fell due meanwhile.
            scheduled = scheduler.run_due(database, get_settings(), since=last_pass)
            # A full batch may have left due schedules for the next pass: keep judging them from the
            # earlier pass, or they would count as missed. With no earlier pass (startup), this pass is
            # the reference: older backlog is still judged missed, newer is not.
            if not scheduled.get("batch_full") or last_pass is None:
                last_pass = beat["updated_at"] if beat else None
            if scheduled:
                log_event(log, "scheduler.pass", **scheduled)
            if time.monotonic() >= sweep_due:
                sweep_due = time.monotonic() + get_settings().alert_check_seconds
                swept = watchdog.sweep_with(database, get_settings(), watchdog.WORKER_KINDS)
                if any(swept.values()):
                    log_event(log, "watchdog.sweep", **swept)
            if time.monotonic() >= purge_due:
                purge_due = time.monotonic() + get_settings().retention_check_seconds
                # Housekeeping: a failed purge is logged and retried next period; it never stops
                # scheduling or claiming.
                try:
                    with database() as connection:
                        purged = exports.purge(connection, get_settings())
                    if any(purged.values()):
                        log_event(log, "retention.purged", **purged)
                except Exception as error:
                    log_event(log, "retention.purge_failed", error_type=type(error).__name__)
            task = claim()
            if not task:
                maintain_knowledge()
                time.sleep(get_settings().poll_seconds)
                continue
            log_event(log, "worker.claimed", task_id=str(task["id"]), attempt=task["attempt"])
            try:
                execute(task)
            except InterruptedError:
                # Cancelled or fenced out by another worker: the current owner settles the task.
                log_event(log, "worker.lease_lost", task_id=str(task["id"]))
            except Exception as error:
                failure_class = classify(error)
                retry = failure_class in RETRYABLE and task["attempt"] < get_settings().max_attempts
                if failure_class == "budget":
                    reason = "Hosted inference spend cap reached; owner must approve more budget"
                else:
                    # Full exception text is deliberately not recorded; it may include customer/provider data.
                    reason = "Planning failed: " + type(error).__name__
                settle(task, "queued" if retry else "failed", reason, failure_class=failure_class)
                log_event(
                    log, "worker.attempt_failed", task_id=str(task["id"]), error_type=type(error).__name__, failure_class=failure_class, retry=retry
                )
        except Exception as error:
            last_pass = None
            log.error("worker.unavailable", extra={"fields": {"error_type": type(error).__name__}})
            time.sleep(get_settings().poll_seconds)


if __name__ == "__main__":
    main()
