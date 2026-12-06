"""Authenticated business control plane. Agents never authorize their own writes."""

import base64
import hashlib
import hmac
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import UUID, uuid4
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from psycopg import IsolationLevel, OperationalError, errors
from psycopg import sql as pgsql
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import actions, assistant, exports, knowledge, mfa, ops, scheduler, skills
from .cadence import Rule, next_after
from .contracts import (
    ACTION_REASON_MAX_CHARS,
    ACTION_RESOLVE_REASON_MIN_CHARS,
    ACTION_TARGET_MAX_CHARS,
    ALL_WORKSPACE_ROLES,
    CLIENT_MAX_CHARS,
    DECIDE_ROLES,
    DOCUMENT_MIN_CHARS,
    EDIT_ROLES,
    EPISODE_SUMMARY_MAX_CHARS,
    EPISODE_SUMMARY_MIN_CHARS,
    EVIDENCE_MAX_ITEMS,
    QUESTION_MAX_CHARS,
    QUESTION_MIN_CHARS,
    RECIPIENT_MAX_CHARS,
    RECIPIENT_MIN_CHARS,
    REQUEST_MIN_CHARS,
    SCHEDULE_INTERVAL_MAX_MINUTES,
    SCHEDULE_NAME_MAX_CHARS,
    SOURCE_MAX_CHARS,
    TIMEZONE_MAX_CHARS,
    TITLE_MAX_CHARS,
    AcceptInvitation,
    ActionApproval,
    ActionProposal,
    ActionReason,
    ActionResolution,
    AssistantFeedback,
    BatchInput,
    ConnectionStart,
    Decision,
    DocumentInput,
    EpisodeCorrection,
    EvaluationTaskInput,
    InvitationInput,
    KnowledgeQuestion,
    Login,
    RoleChange,
    ScheduleChange,
    ScheduleInput,
    SecondFactor,
    SkillCandidate,
    SkillEvaluation,
    SkillPromotion,
    SkillRejection,
    SkillRollback,
    TaskActionChoice,
    TaskInput,
    WorkspaceInput,
)
from .db import database, require_current_schema, schema_status, scope_user, scope_workspace, system_database
from .model_protocol import available
from .observability import REQUEST_ID_HEADER, Timer, accept_request_id, configure, log_event, request_id
from .security import digest, password_hash, payload_hash, verify_password
from .settings import get_bootstrap_settings, get_settings

DUMMY_PASSWORD_HASH = password_hash(secrets.token_urlsafe(32))
log = logging.getLogger("praxis.api")

# Workspace role matrix. Authorization is decided here; row policies only enforce the workspace boundary.
READ_ROLES = frozenset(ALL_WORKSPACE_ROLES)
MANAGE_ROLES = frozenset({"owner"})
PENDING_COOKIE = "praxis_pending_login"
# One local answer check in flight per API process, shared with the assistant (knowledge.ANSWER_CHECK_SLOT).
ANSWER_CHECKS = knowledge.ANSWER_CHECK_SLOT


def event(connection, task_id, kind, detail):
    current = request_id.get()
    if current:
        detail = {**detail, "request_id": current}
    connection.execute("INSERT INTO events(task_id,kind,detail) VALUES(%s,%s,%s)", (task_id, kind, Jsonb(detail)))


@asynccontextmanager
async def lifespan(_app):
    configure()
    # Migrations run as a separate one-shot job; the runtime role cannot alter the schema.
    require_current_schema()
    bootstrap = get_bootstrap_settings()
    with system_database() as connection:
        existing = connection.execute("SELECT id,password_hash FROM users WHERE email=%s", (bootstrap.admin_email.lower(),)).fetchone()
        if not existing:
            user_id, workspace_id = uuid4(), uuid4()
            connection.execute(
                "INSERT INTO users(id,email,password_hash,is_admin) VALUES(%s,%s,%s,true)",
                (user_id, bootstrap.admin_email.lower(), password_hash(bootstrap.admin_password.get_secret_value())),
            )
            connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,%s)", (workspace_id, bootstrap.workspace_name))
            connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,%s)", (user_id, workspace_id, "owner"))
        else:
            # The bootstrap account is the platform administrator.
            connection.execute("UPDATE users SET is_admin=true WHERE id=%s AND NOT is_admin", (existing["id"],))
        if existing and not verify_password(bootstrap.admin_password.get_secret_value(), existing["password_hash"]):
            connection.execute(
                "UPDATE users SET password_hash=%s WHERE id=%s", (password_hash(bootstrap.admin_password.get_secret_value()), existing["id"])
            )
            connection.execute("DELETE FROM sessions WHERE user_id=%s", (existing["id"],))
    yield


def authenticated(request: Request):
    settings = get_settings()
    token = request.cookies.get(settings.cookie_name, "")
    if not token:
        raise HTTPException(401, "Sign in required")
    with database() as connection:
        session = connection.execute(
            "SELECT s.*,u.email,u.is_admin,u.mfa_enabled_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE token_hash=%s AND expires_at>now()",
            (digest(token),),
        ).fetchone()
    if not session:
        raise HTTPException(401, "Session expired")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf = request.headers.get("x-csrf-token", "")
        if request.headers.get("origin") != settings.origin or not hmac.compare_digest(digest(csrf), session["csrf_hash"]):
            raise HTTPException(403, "Request origin or CSRF token invalid")
    return session


def membership(connection, user, workspace_id, allowed=READ_ROLES) -> str:
    """Verify membership, then scope row policies to this workspace for the transaction."""
    scope_user(connection, user["user_id"])
    row = connection.execute("SELECT role FROM members WHERE user_id=%s AND workspace_id=%s", (user["user_id"], workspace_id)).fetchone()
    if not row:
        raise HTTPException(404, "Workspace unavailable")
    scope_workspace(connection, workspace_id)
    if row["role"] not in allowed:
        raise HTTPException(403, "Your role does not allow this action")
    return row["role"]


def require_mfa_for_management(user) -> None:
    if settings.mfa_required_for_owners and not user["mfa_enabled_at"]:
        raise HTTPException(403, "Turn on two-step sign-in before managing this workspace")


def audit(connection, workspace_id, actor_id, action, detail) -> None:
    connection.execute(
        "INSERT INTO audit_log(workspace_id,actor_id,action,detail) VALUES(%s,%s,%s,%s)", (workspace_id, actor_id, action, Jsonb(detail))
    )


def task_for(connection, user, workspace_id, task_id, lock=False, allowed=READ_ROLES):
    membership(connection, user, workspace_id, allowed)
    query = "SELECT * FROM tasks WHERE id=%s AND workspace_id=%s"
    if lock:
        query += " FOR UPDATE"
    task = connection.execute(query, (task_id, workspace_id)).fetchone()
    if not task:
        raise HTTPException(404, "Task unavailable")
    return task


app = FastAPI(title="PraxisForge control plane", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
settings = get_settings()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH"}:
        length = request.headers.get("content-length")
        if not length or not length.isdecimal() or int(length) > settings.max_http_body_bytes:
            return Response(status_code=413)
        if not request.headers.get("content-type", "").startswith("application/json"):
            return Response(status_code=415)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.middleware("http")
async def correlate(request: Request, call_next):
    # Registered last, so it wraps every other middleware and sees early rejections too.
    rid = accept_request_id(request.headers.get(REQUEST_ID_HEADER))
    token = request_id.set(rid)
    timer = Timer()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = rid
        return response
    except Exception as error:
        # Unhandled failures still answer with the correlation ID and a generic body;
        # only the error class is logged, never its message (it may contain data).
        log_event(log, "http.error", error=type(error).__name__)
        return JSONResponse({"detail": "Internal error"}, status_code=500, headers={"X-Request-ID": rid, "Cache-Control": "no-store"})
    finally:
        route = request.scope.get("route")
        log_event(
            log,
            "http.request",
            method=request.method,
            route=getattr(route, "path", "unmatched"),
            status=status,
            duration_ms=timer.milliseconds(),
        )
        request_id.reset(token)


@app.get(settings.api_prefix + "/health")
def health():
    """Liveness with the database: 503 (not an unhandled 500) while the database is unreachable."""
    try:
        with database() as connection:
            connection.execute("SELECT 1")
    except OperationalError as error:
        log.warning("health_database_unavailable", extra={"fields": {"error_class": type(error).__name__}})
        return JSONResponse({"status": "unavailable", "database": False}, status_code=503)
    return {"status": "ok"}


@app.get(settings.api_prefix + "/ready")
def ready():
    """Readiness: the database answers and its schema matches this build."""
    try:
        status = schema_status()
    except OperationalError as error:
        # Only an unreachable database is "unavailable"; any other fault (a broken build, missing
        # migrations) reaches the error handler as a 500 so it is not mistaken for an outage.
        log.warning("ready_database_unavailable", extra={"fields": {"error_class": type(error).__name__}})
        return JSONResponse({"status": "unavailable", "database": False}, status_code=503)
    if not status["ready"]:
        return JSONResponse({"status": "schema_mismatch", **status}, status_code=503)
    return {"status": "ready", **status}


@app.post(settings.api_prefix + "/login")
def login(data: Login, request: Request, response: Response):
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(403, "Request origin invalid")
    key = digest(data.email.lower() + "|" + (request.client.host if request.client else "unknown"))
    with database() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        attempts_row = connection.execute(
            "SELECT count(*) AS count FROM login_attempts WHERE key=%s AND happened_at>now()-make_interval(secs=>%s)",
            (key, settings.login_window_seconds),
        ).fetchone()
        if attempts_row is None:
            raise RuntimeError("Login counter unavailable")
        attempts = attempts_row["count"]
        if attempts >= settings.login_max_attempts:
            raise HTTPException(429, "Too many attempts; try later")
        connection.execute("INSERT INTO login_attempts(key) VALUES(%s)", (key,))
        user = connection.execute("SELECT * FROM users WHERE email=%s", (data.email.lower(),)).fetchone()
        dummy = DUMMY_PASSWORD_HASH if not user else user["password_hash"]
        valid = verify_password(data.password, dummy)
    if not user or not valid:
        raise HTTPException(401, "Email or password incorrect")
    if user["mfa_enabled_at"]:
        # Password verified; the session starts only after the second factor.
        pending = secrets.token_urlsafe(32)
        with database() as connection:
            connection.execute("DELETE FROM pending_logins WHERE expires_at<=now() OR user_id=%s", (user["id"],))
            connection.execute(
                "INSERT INTO pending_logins(token_hash,user_id,expires_at) VALUES(%s,%s,now()+make_interval(secs=>%s))",
                (digest(pending), user["id"], settings.mfa_pending_seconds),
            )
        response.set_cookie(
            PENDING_COOKIE, pending, max_age=settings.mfa_pending_seconds, httponly=True, secure=settings.cookie_secure, samesite="strict", path="/"
        )
        return {"status": "mfa_required"}
    return start_session(response, user)


def start_session(response: Response, user) -> dict:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with database() as connection:
        connection.execute("DELETE FROM sessions WHERE expires_at<=now()")
        connection.execute("DELETE FROM login_attempts WHERE happened_at<now()-make_interval(secs=>%s)", (settings.login_window_seconds,))
        connection.execute(
            "INSERT INTO sessions(token_hash,user_id,csrf_hash,expires_at) VALUES(%s,%s,%s,now()+make_interval(secs=>%s))",
            (digest(token), user["id"], digest(csrf), settings.session_seconds),
        )
    response.set_cookie(
        settings.cookie_name, token, max_age=settings.session_seconds, httponly=True, secure=settings.cookie_secure, samesite="strict", path="/"
    )
    response.set_cookie(
        settings.csrf_cookie_name, csrf, max_age=settings.session_seconds, httponly=True, secure=settings.cookie_secure, samesite="strict", path="/"
    )
    return {"status": "signed_in", "email": user["email"], "csrf": csrf}


def second_factor_valid(connection, user, code: str) -> bool:
    """TOTP for the next unused step, or one unused recovery code. Caller holds the user row lock."""
    code = code.strip()
    # Only an exact six-digit code is an authenticator code; a recovery code that happens to be
    # all digits is longer and still goes to the recovery check.
    if len(code) == mfa.DIGITS and code.isdigit() and user["mfa_secret"]:
        try:
            secret = mfa.decrypt(user["mfa_secret"], settings.mfa_keys())
        except mfa.KeyUnavailable:
            log_event(log, "mfa.key_unavailable")
            raise HTTPException(503, "Two-step sign-in is unavailable; contact the administrator") from None
        step = mfa.matching_step(secret, code, user["mfa_last_step"])
        if step is not None:
            current = settings.mfa_key.get_secret_value()
            # Re-seal a secret still held under a rotated-out key.
            resealed = user["mfa_secret"] if user["mfa_secret"].startswith(mfa.key_id(current) + ".") else mfa.encrypt(secret, current)
            connection.execute("UPDATE users SET mfa_last_step=%s,mfa_secret=%s WHERE id=%s", (step, resealed, user["id"]))
            return True
        return False
    used = connection.execute(
        "UPDATE recovery_codes SET used_at=now() WHERE user_id=%s AND code_hash=%s AND used_at IS NULL RETURNING user_id",
        (user["id"], mfa.code_hash(code)),
    ).fetchone()
    return used is not None


@app.post(settings.api_prefix + "/login/mfa")
def login_second_factor(data: SecondFactor, request: Request, response: Response):
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(403, "Request origin invalid")
    pending = request.cookies.get(PENDING_COOKIE, "")
    with database() as connection:
        row = connection.execute("SELECT * FROM pending_logins WHERE token_hash=%s AND expires_at>now() FOR UPDATE", (digest(pending),)).fetchone()
        if not row or row["attempts"] >= settings.mfa_max_attempts:
            # Gone, not merely wrong: the client returns to the password step.
            raise HTTPException(410, "Sign in again")
        user = connection.execute("SELECT * FROM users WHERE id=%s FOR UPDATE", (row["user_id"],)).fetchone()
        # A new password login replaces the pending row and its counter, so failures are also
        # counted per account: someone holding the password cannot guess codes from many places.
        account_key = digest("mfa|" + str(row["user_id"]))
        failures = connection.execute(
            "SELECT count(*) AS count FROM login_attempts WHERE key=%s AND happened_at>now()-make_interval(secs=>%s)",
            (account_key, settings.login_window_seconds),
        ).fetchone()
        if failures and failures["count"] >= settings.mfa_max_attempts:
            raise HTTPException(429, "Too many attempts; try later")
        if not user or not second_factor_valid(connection, user, data.code):
            connection.execute("UPDATE pending_logins SET attempts=attempts+1 WHERE token_hash=%s", (row["token_hash"],))
            connection.execute("INSERT INTO login_attempts(key) VALUES(%s)", (account_key,))
            connection.commit()
            raise HTTPException(401, "Code incorrect")
        connection.execute("DELETE FROM pending_logins WHERE token_hash=%s", (row["token_hash"],))
    response.delete_cookie(PENDING_COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict")
    return start_session(response, user)


@app.get(settings.api_prefix + "/session")
def session(request: Request, user=Depends(authenticated)):
    with database() as connection:
        scope_user(connection, user["user_id"])
        spaces = connection.execute(
            "SELECT w.id,w.name,m.role FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=%s ORDER BY w.created_at",
            (user["user_id"],),
        ).fetchall()
    return {
        "email": user["email"],
        "user_id": user["user_id"],
        "workspaces": spaces,
        "csrf": request.cookies.get(settings.csrf_cookie_name, ""),
        "mfa_enabled": bool(user["mfa_enabled_at"]),
        "is_admin": user["is_admin"],
    }


@app.post(settings.api_prefix + "/logout")
def logout(response: Response, user=Depends(authenticated)):
    with database() as connection:
        connection.execute("DELETE FROM sessions WHERE token_hash=%s", (user["token_hash"],))
    response.delete_cookie(settings.cookie_name, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict")
    response.delete_cookie(settings.csrf_cookie_name, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict")
    return {"status": "signed_out"}


@app.post(settings.api_prefix + "/workspaces", status_code=201)
def create_workspace(data: WorkspaceInput, user=Depends(authenticated)):
    if not user["is_admin"]:
        raise HTTPException(403, "Only the platform administrator can create workspaces")
    workspace_id = uuid4()
    with database() as connection:
        scope_user(connection, user["user_id"])
        scope_workspace(connection, workspace_id)
        connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,%s)", (workspace_id, data.name))
        connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,%s)", (user["user_id"], workspace_id, "owner"))
        audit(connection, workspace_id, user["user_id"], "workspace.created", {})
    return {"id": workspace_id, "name": data.name}


def require_shared_evidence(connection, workspace_id: UUID, wanted: set) -> None:
    """Task evidence must be readable by every workspace role.

    A task's result, approval draft, commitments and memory episode are visible to every member, so a
    document restricted to some roles may be searched by those roles but never used as task evidence.
    """
    found = connection.execute(
        "SELECT id,allowed_roles @> %s::text[] AS shared FROM documents WHERE workspace_id=%s AND id=ANY(%s) AND active AND deleted_at IS NULL",
        (list(ALL_WORKSPACE_ROLES), workspace_id, list(wanted)),
    ).fetchall()
    if {row["id"] for row in found} != wanted:
        raise HTTPException(404, "Selected evidence unavailable")
    if not all(row["shared"] for row in found):
        raise HTTPException(422, "Documents restricted to some roles cannot be task evidence: task results are visible to every workspace role")


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/documents")
def documents(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        # Row policies already hide documents this role may not read; chunk counts show ingestion
        # progress. Text is fetched one document at a time, so the list stays small.
        return connection.execute(
            "SELECT d.id,d.title,d.source,d.version,d.content_hash,d.created_at,d.media_type,d.allowed_roles,"
            " (SELECT count(*) FROM document_chunks c WHERE c.document_id=d.id) AS chunks,"
            # Only vectors from the configured model count: older ones are being re-embedded.
            " (SELECT count(*) FROM document_chunks c WHERE c.document_id=d.id AND c.embedding IS NOT NULL AND c.embedding_model=%s) AS embedded"
            " FROM documents d WHERE d.workspace_id=%s AND d.active ORDER BY d.created_at DESC LIMIT %s",
            (settings.embedding_model, workspace_id, settings.history_limit),
        ).fetchall()


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/documents/{document_id}")
def document(workspace_id: UUID, document_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        row = connection.execute(
            "SELECT id,title,version,content,content_hash,media_type FROM documents WHERE id=%s AND workspace_id=%s AND active",
            (document_id, workspace_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Document unavailable")
    return row


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/documents", status_code=201)
def add_document(workspace_id: UUID, data: DocumentInput, user=Depends(authenticated)):
    def refuse(reason: str):
        # Recorded in its own transaction: every refusal stays in the audit trail.
        with database() as connection:
            membership(connection, user, workspace_id, EDIT_ROLES)
            audit(connection, workspace_id, user["user_id"], "document.rejected", {"media_type": data.media_type, "reason": reason})
        return HTTPException(422, reason)

    if len(data.content) > settings.max_document_chars:
        raise refuse("Document exceeds configured limit")
    try:
        knowledge.validate_content(data.content, data.media_type, settings)
    except knowledge.IngestionError as error:
        raise refuse(str(error)) from None
    if not knowledge.chunk(data.content, settings.chunk_chars, settings.chunk_overlap_chars):
        raise refuse("The document has no readable text")
    roles: list[str] = sorted({"owner", *data.allowed_roles})
    document_id = uuid4()
    with database() as connection:
        role = membership(connection, user, workspace_id, EDIT_ROLES)
        if role not in roles:
            raise HTTPException(422, "Include your own role, or you could not read the document you add")
        # Serialize versioning and dedup within this workspace/title.
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(workspace_id) + data.title,))
        existing = connection.execute(
            "SELECT id,version,content_hash,media_type,allowed_roles FROM documents WHERE workspace_id=%s AND title=%s AND active"
            " ORDER BY version DESC LIMIT 1",
            (workspace_id, data.title),
        ).fetchone()
        # A no-op only when nothing changes: the same text with other readers or another format is
        # a new version (re-uploading is how readers change).
        if (
            existing
            and existing["content_hash"] == digest(data.content)
            and sorted(existing["allowed_roles"]) == roles
            and existing["media_type"] == data.media_type
        ):
            return {"id": existing["id"], "version": existing["version"], "duplicate": True}
        # Versions are numbered across every role's view: row policies would hide restricted or
        # deleted versions from this caller and reuse their numbers. Serialized by the lock above.
        with system_database() as system:
            latest = system.execute(
                "SELECT COALESCE(max(version),0) AS version FROM documents WHERE workspace_id=%s AND title=%s", (workspace_id, data.title)
            ).fetchone()
        if latest is None:
            raise RuntimeError("Document version unavailable")
        version = latest["version"] + 1
        connection.execute("UPDATE documents SET active=false WHERE workspace_id=%s AND title=%s", (workspace_id, data.title))
        try:
            with connection.transaction():
                connection.execute(
                    "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash,media_type,allowed_roles)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (document_id, workspace_id, data.title, data.content, data.source, version, digest(data.content), data.media_type, roles),
                )
        except errors.UniqueViolation:
            # An active version with this title exists that this role cannot read.
            raise HTTPException(409, "A document with this title already exists; choose another title") from None
        # Same transaction: a document is never readable without its chunks (incremental: this version only).
        chunks = knowledge.store_chunks(connection, settings, workspace_id, document_id, version, data.content, roles)
    return {"id": document_id, "version": version, "chunks": chunks}


@app.delete(settings.api_prefix + "/workspaces/{workspace_id}/documents/{document_id}")
def delete_document(workspace_id: UUID, document_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        found = connection.execute(
            "SELECT title FROM documents WHERE id=%s AND workspace_id=%s AND deleted_at IS NULL", (document_id, workspace_id)
        ).fetchone()
        if not found:
            raise HTTPException(404, "Document unavailable")
        # The same lock as add_document: a re-upload never races the deletion of its title.
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(workspace_id) + found["title"],))
        # Every version of the title this caller can read (earlier versions keep their own text).
        # Versions restricted from this caller stay: an owner deletes those (recorded limit).
        versions = connection.execute(
            "SELECT id,content_hash FROM documents WHERE workspace_id=%s AND title=%s AND deleted_at IS NULL FOR UPDATE",
            (workspace_id, found["title"]),
        ).fetchall()
        if not versions:
            raise HTTPException(404, "Document unavailable")
        ids = [row["id"] for row in versions]
        # One transaction: chunks and embeddings go, the text is emptied, workspace memory derived
        # from it expires (commitments go), and a tombstone per version keeps rebuilds, re-embedding and restores
        # (tombstones.apply) from bringing the content back.
        removed = connection.execute("DELETE FROM document_chunks WHERE document_id=ANY(%s)", (ids,)).rowcount
        # The source goes with the text. The title stays: it keeps version numbers from being reused,
        # so an old citation can never match a new document (accepted limit, recorded in A5).
        connection.execute("UPDATE documents SET active=false,content='',source='',deleted_at=now() WHERE id=ANY(%s)", (ids,))
        for row in versions:
            connection.execute(
                "INSERT INTO deletion_tombstones(id,workspace_id,document_id,content_hash,deleted_by) VALUES(%s,%s,%s,%s,%s)",
                (uuid4(), workspace_id, row["id"], row["content_hash"], user["user_id"]),
            )
        derived = knowledge.forget_derived(connection, workspace_id, ids, user["user_id"])
        audit(
            connection,
            workspace_id,
            user["user_id"],
            "document.deleted",
            {
                "document_id": str(document_id),
                "versions": len(ids),
                "chunks_removed": removed,
                "episodes_expired": derived["episodesExpired"],
                "commitments_removed": derived["commitmentsRemoved"],
            },
        )
    return {"status": "deleted_from_retrieval", "versionsRemoved": len(ids), "chunksRemoved": removed} | derived


def citation(row) -> dict:
    return {
        "document_id": str(row["document_id"]),
        "title": row["title"],
        "version": row["version"],
        "ordinal": row["ordinal"],
        "start": row["start_char"],
        "end": row["end_char"],
        "excerpt": row["content"],
    }


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/knowledge/search")
def knowledge_search(workspace_id: UUID, data: KnowledgeQuestion, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        # Each question can cost an embedding call on the shared model service: bounded per user.
        if not assistant_allowed(connection, "knowledge|" + str(user["user_id"])):
            raise HTTPException(429, "Too many questions; try again in a minute")
    # Embedded before any connection is held, so a slow model never pins a database connection.
    vector = knowledge.query_vector(settings, knowledge.embedder(settings), data.question)
    with database() as connection:
        membership(connection, user, workspace_id)
        # Request scope: the row policies apply this member's workspace and role before ranking.
        results = knowledge.search(connection, settings, workspace_id, data.question, vector=vector)
    return {"results": [citation(row) | {"lexical": row["lexical"]} for row in results], "sufficient": knowledge.sufficient(results, settings)}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/assistant")
def workspace_assistant(workspace_id: UUID, data: KnowledgeQuestion, user=Depends(authenticated)):
    """Signed-in help from workspace knowledge: quotes cited excerpts; never invents an answer.

    Excerpts are returned as untrusted data with citations, so instructions written inside a
    document are shown, never followed. With the local answer check on, only excerpts the local
    model names as stating the answer are cited; the model never writes the answer text.
    """
    with database() as connection:
        membership(connection, user, workspace_id)
        if not assistant_allowed(connection, "knowledge|" + str(user["user_id"])):
            raise HTTPException(429, "Too many questions; try again in a minute")
    # Embedded before any connection is held, so a slow model never pins a database connection.
    vector = knowledge.query_vector(settings, knowledge.embedder(settings), data.question)
    with database() as connection:
        membership(connection, user, workspace_id)
        results = knowledge.search(connection, settings, workspace_id, data.question, vector=vector)
    supported = [row for row in results if knowledge.supports(row, settings)]
    if not supported:
        return {"status": "insufficient_evidence", "citations": [], "next_step": "add_or_share_document"}
    mode = "retrieval"
    if settings.knowledge_answer_check == "local":
        # Related is not answering: the local model names the excerpts that state the answer.
        # Bounded per workspace and one at a time per process: the chat model also runs tasks.
        # The slot is taken first, so a request turned away while it is busy uses no workspace quota.
        if not ANSWER_CHECKS.acquire(blocking=False):
            return {"status": "insufficient_evidence", "citations": [], "next_step": "try_again_later"}
        try:
            with database() as connection:
                membership(connection, user, workspace_id)
                allowed = assistant_allowed(connection, "check|" + str(workspace_id), settings.knowledge_check_workspace_per_minute)
            if not allowed:
                return {"status": "insufficient_evidence", "citations": [], "next_step": "try_again_later"}
            prompts = json.loads(settings.prompts_file.read_text(encoding="utf-8"))
            named = knowledge.answer_check(settings, prompts, data.question, supported)
        finally:
            ANSWER_CHECKS.release()
        if named is None:
            return {"status": "insufficient_evidence", "citations": [], "next_step": "try_again_later"}
        if not named:
            return {"status": "insufficient_evidence", "citations": [], "next_step": "add_or_share_document"}
        supported, mode = named, "checked"
    return {"status": "answered", "mode": mode, "citations": [citation(row) for row in supported[: settings.assistant_quoted_entries]]}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/tasks", status_code=202)
def create_task(workspace_id: UUID, data: TaskInput, request: Request, user=Depends(authenticated)):
    return queue_task(workspace_id, data.model_dump(mode="json"), request, user, None)


def queue_task(workspace_id: UUID, payload: dict, request: Request, user, override: dict | None):
    key = request.headers.get("idempotency-key", "")
    if not 8 <= len(key) <= 120 or len(payload["request"]) > settings.max_request_chars:
        raise HTTPException(422, "Valid idempotency key and bounded request required")
    fingerprint = payload_hash(payload | ({"skill_override": override} if override else {}))
    task_id = uuid4()
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(workspace_id),))
        existing = connection.execute("SELECT id,input_hash FROM tasks WHERE workspace_id=%s AND idempotency_key=%s", (workspace_id, key)).fetchone()
        if existing:
            if existing["input_hash"] != fingerprint:
                raise HTTPException(409, "Idempotency key used for different input")
            return {"id": existing["id"], "replayed": True}
        require_shared_evidence(connection, workspace_id, {UUID(item) for item in payload["document_ids"]})
        queued_row = connection.execute(
            "SELECT count(*) AS count FROM tasks WHERE workspace_id=%s AND status IN ('queued','running')", (workspace_id,)
        ).fetchone()
        if queued_row is None:
            raise RuntimeError("Queue counter unavailable")
        queued = queued_row["count"]
        if queued >= settings.queue_limit:
            raise HTTPException(429, "Workspace queue is full")
        if scheduler.daily_tasks(connection, workspace_id) >= settings.workspace_daily_task_quota:
            raise HTTPException(429, "The workspace's daily task quota is used up; try again later")
        connection.execute(
            "INSERT INTO tasks(id,workspace_id,owner_id,idempotency_key,input_hash,request,status,skill_override) VALUES(%s,%s,%s,%s,%s,%s,'queued',%s)",
            (task_id, workspace_id, user["user_id"], key, fingerprint, Jsonb(payload), Jsonb(override) if override else None),
        )
        event(connection, task_id, "task.queued", {"input_hash": fingerprint} | ({"pinned_skills": sorted(override)} if override else {}))
    return {"id": task_id, "status": "queued"}


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/tasks")
def tasks(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return connection.execute(
            "SELECT id,status,stage,attempt,request,error,failure_class,next_attempt_at,dead_lettered_at,batch_id,batch_position,created_at,updated_at "
            "FROM tasks WHERE workspace_id=%s ORDER BY created_at DESC LIMIT %s",
            (workspace_id, settings.history_limit),
        ).fetchall()


# ---------------------------------------------------------------------------
# Accountable batches, dependencies and the dead-letter review queue.
# ---------------------------------------------------------------------------


def batch_summary(connection, batch_id) -> dict:
    counts = connection.execute("SELECT status,count(*) AS n FROM tasks WHERE batch_id=%s GROUP BY status", (batch_id,)).fetchall()
    return {row["status"]: row["n"] for row in counts}


def batch_item_limit() -> int:
    """The largest batch the API can ever accept: bounded by the batch limit and the queue limit."""
    return min(settings.batch_max_items, settings.queue_limit)


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/batches", status_code=202)
def create_batch(workspace_id: UUID, data: BatchInput, request: Request, user=Depends(authenticated)):
    key = request.headers.get("idempotency-key", "")
    if not 8 <= len(key) <= 100:
        raise HTTPException(422, "Valid idempotency key required")
    # A batch larger than the workspace queue could never be accepted: refuse it as invalid, not "later".
    if len(data.items) > batch_item_limit():
        raise HTTPException(422, f"A batch holds at most {batch_item_limit()} items")
    for position, item in enumerate(data.items):
        if len(item.request) > settings.max_request_chars:
            raise HTTPException(422, "Bounded request required")
        # Only earlier items may be prerequisites, so the dependency graph is acyclic by construction.
        if any(not 0 <= dependency < position for dependency in item.depends_on) or len(set(item.depends_on)) != len(item.depends_on):
            raise HTTPException(422, "An item may depend only on earlier items of the same batch")
    payload = data.model_dump(mode="json")
    fingerprint = payload_hash(payload)
    batch_id = uuid4()
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(workspace_id),))
        existing = connection.execute(
            "SELECT id,input_hash FROM batches WHERE workspace_id=%s AND idempotency_key=%s", (workspace_id, key)
        ).fetchone()
        if existing:
            # Replaying the same submission never creates more business tasks.
            if existing["input_hash"] != fingerprint:
                raise HTTPException(409, "Idempotency key used for different input")
            return {"id": existing["id"], "replayed": True, "items": len(data.items)}
        require_shared_evidence(connection, workspace_id, {document for item in data.items for document in item.document_ids})
        open_row = connection.execute(
            "SELECT count(*) AS count FROM tasks WHERE workspace_id=%s AND status IN ('queued','running')", (workspace_id,)
        ).fetchone()
        if open_row is None or open_row["count"] + len(data.items) > settings.queue_limit:
            raise HTTPException(429, "Workspace queue cannot take this batch now")
        if scheduler.daily_tasks(connection, workspace_id) + len(data.items) > settings.workspace_daily_task_quota:
            raise HTTPException(429, "This batch would pass the workspace's daily task quota; try again later")
        connection.execute(
            "INSERT INTO batches(id,workspace_id,owner_id,idempotency_key,input_hash,title,item_count) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (batch_id, workspace_id, user["user_id"], key, fingerprint, data.title, len(data.items)),
        )
        task_ids = []
        for position, item in enumerate(data.items):
            task_payload = item.model_dump(mode="json", exclude={"depends_on"})
            task_id = uuid4()
            task_ids.append(task_id)
            connection.execute(
                "INSERT INTO tasks(id,workspace_id,owner_id,idempotency_key,input_hash,request,status,batch_id,batch_position) VALUES(%s,%s,%s,%s,%s,%s,'queued',%s,%s)",
                (
                    task_id,
                    workspace_id,
                    user["user_id"],
                    f"batch:{batch_id}:{position}",
                    payload_hash(task_payload),
                    Jsonb(task_payload),
                    batch_id,
                    position,
                ),
            )
            for dependency in item.depends_on:
                connection.execute("INSERT INTO task_dependencies(task_id,depends_on) VALUES(%s,%s)", (task_id, task_ids[dependency]))
            event(connection, task_id, "task.queued", {"batch_id": str(batch_id), "position": position})
    return {"id": batch_id, "status": "queued", "items": len(data.items)}


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/batches")
def batches(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        rows = connection.execute(
            "SELECT id,title,item_count,created_at FROM batches WHERE workspace_id=%s ORDER BY created_at DESC LIMIT %s",
            (workspace_id, settings.history_limit),
        ).fetchall()
        for row in rows:
            row["statuses"] = batch_summary(connection, row["id"])
        return rows


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/batches/{batch_id}")
def batch_detail(workspace_id: UUID, batch_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        batch = connection.execute(
            "SELECT id,title,item_count,owner_id,created_at FROM batches WHERE id=%s AND workspace_id=%s", (batch_id, workspace_id)
        ).fetchone()
        if not batch:
            raise HTTPException(404, "Batch unavailable")
        batch["items"] = connection.execute(
            "SELECT t.id,t.batch_position AS position,t.status,t.stage,t.attempt,t.failure_class,t.error,t.next_attempt_at,t.dead_lettered_at,t.updated_at,"
            "COALESCE((SELECT array_agg(p.batch_position ORDER BY p.batch_position) FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id),'{}') AS depends_on "
            "FROM tasks t WHERE t.batch_id=%s ORDER BY t.batch_position",
            (batch_id,),
        ).fetchall()
        batch["statuses"] = batch_summary(connection, batch_id)
        return batch


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/batches/{batch_id}/cancel")
def cancel_batch(workspace_id: UUID, batch_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        role = membership(connection, user, workspace_id, EDIT_ROLES)
        batch = connection.execute("SELECT owner_id FROM batches WHERE id=%s AND workspace_id=%s", (batch_id, workspace_id)).fetchone()
        if not batch:
            raise HTTPException(404, "Batch unavailable")
        if batch["owner_id"] != user["user_id"] and role != "owner":
            raise HTTPException(403, "Only the requester or a workspace owner may cancel this batch")
        # Boundary: queued and awaiting-approval items stop now; a running role stops at its next
        # heartbeat because the lease check fails. Completed items and receipts are never reverted.
        cancelled = connection.execute(
            "UPDATE tasks SET status='cancelled',stage='cancelled',lease_token=NULL,lease_until=NULL,updated_at=now() "
            "WHERE batch_id=%s AND status IN ('queued','running','approval') RETURNING id",
            (batch_id,),
        ).fetchall()
        for row in cancelled:
            event(connection, row["id"], "task.cancelled", {"batch_id": str(batch_id)})
    return {"status": "cancelled", "items": len(cancelled)}


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/dead-letters")
def dead_letters(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return connection.execute(
            "SELECT id,status,failure_class,error,attempt,batch_id,batch_position,dead_lettered_at FROM tasks "
            "WHERE workspace_id=%s AND dead_lettered_at IS NOT NULL ORDER BY dead_lettered_at DESC LIMIT %s",
            (workspace_id, settings.history_limit),
        ).fetchall()


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/tasks/{task_id}/requeue")
def requeue(workspace_id: UUID, task_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        task = task_for(connection, user, workspace_id, task_id, lock=True, allowed=EDIT_ROLES)
        dead = task["status"] == "failed" and task["dead_lettered_at"] is not None
        stranded = task["status"] == "blocked" and task["failure_class"] == "dependency"
        if not (dead or stranded):
            raise HTTPException(409, "Only dead-lettered or dependency-blocked tasks can be requeued")
        connection.execute(
            "UPDATE tasks SET status='queued',stage='queued',attempt=0,failure_class=NULL,error=NULL,next_attempt_at=NULL,dead_lettered_at=NULL,updated_at=now() WHERE id=%s",
            (task_id,),
        )
        event(
            connection,
            task_id,
            "task.requeued",
            {"actor": str(user["user_id"]), "previous_attempts": task["attempt"], "previous_class": task["failure_class"]},
        )
    return {"status": "queued"}


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/tasks/{task_id}")
def task_detail(workspace_id: UUID, task_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        task = task_for(connection, user, workspace_id, task_id)
        task.pop("lease_token", None)
        task["events"] = connection.execute("SELECT kind,detail,created_at FROM events WHERE task_id=%s ORDER BY id", (task_id,)).fetchall()
        task["approval"] = connection.execute(
            "SELECT payload,payload_hash,expires_at,decision FROM approvals WHERE task_id=%s AND workspace_id=%s", (task_id, workspace_id)
        ).fetchone()
        task["receipt"] = connection.execute("SELECT * FROM receipts WHERE task_id=%s AND workspace_id=%s", (task_id, workspace_id)).fetchone()
        return task


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/tasks/{task_id}/cancel")
def cancel(workspace_id: UUID, task_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        task = task_for(connection, user, workspace_id, task_id, lock=True, allowed=EDIT_ROLES)
        is_owner_role = connection.execute(
            "SELECT 1 FROM members WHERE user_id=%s AND workspace_id=%s AND role='owner'", (user["user_id"], workspace_id)
        ).fetchone()
        if task["owner_id"] != user["user_id"] and not is_owner_role:
            raise HTTPException(403, "Only the requester or a workspace owner may cancel this workflow")
        if task["status"] not in {"queued", "running", "approval"}:
            raise HTTPException(409, "Task already settled")
        connection.execute(
            "UPDATE tasks SET status='cancelled',stage='cancelled',lease_token=NULL,lease_until=NULL,updated_at=now() WHERE id=%s", (task_id,)
        )
        event(connection, task_id, "task.cancelled", {})
    return {"status": "cancelled"}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/tasks/{task_id}/decision")
def decide(workspace_id: UUID, task_id: UUID, data: Decision, user=Depends(authenticated)):
    with database() as connection:
        # Owners and approvers decide. The envelope stays bound to the requester who asked for the work;
        # the decider is recorded separately on the approval.
        task = task_for(connection, user, workspace_id, task_id, lock=True, allowed=DECIDE_ROLES)
        approval = connection.execute("SELECT * FROM approvals WHERE task_id=%s AND workspace_id=%s FOR UPDATE", (task_id, workspace_id)).fetchone()
        if task["status"] != "approval" or not approval or approval["decision"]:
            raise HTTPException(409, "No pending approval; replay refused")
        envelope = approval["payload"]
        if (
            envelope.get("actor_id") != str(task["owner_id"])
            or envelope.get("workspace_id") != str(workspace_id)
            or envelope.get("task_id") != str(task_id)
        ):
            raise HTTPException(409, "Approval identity binding changed")
        if envelope.get("expires_at") != approval["expires_at"].isoformat():
            raise HTTPException(409, "Approval expiry binding changed")
        expected = payload_hash(approval["payload"])
        if not hmac.compare_digest(expected, data.payload_hash) or not hmac.compare_digest(expected, approval["payload_hash"]):
            raise HTTPException(409, "Approved action changed")
        decision = "approved" if data.decision == "approve" else "rejected"
        connection.execute("UPDATE approvals SET decision=%s,actor_id=%s,decided_at=now() WHERE task_id=%s", (decision, user["user_id"], task_id))
        if data.decision == "reject":
            connection.execute("UPDATE tasks SET status='rejected',stage='rejected',updated_at=now() WHERE id=%s", (task_id,))
            event(connection, task_id, "approval.rejected", {"actor": str(user["user_id"])})
            return {"status": "rejected"}
        if approval["expires_at"] <= datetime.now(timezone.utc):
            raise HTTPException(409, "Approval expired; submit a new task")
        source_ids = approval["payload"]["source_ids"]
        current = connection.execute(
            "SELECT id,content_hash FROM documents WHERE workspace_id=%s AND id=ANY(%s::uuid[]) AND active FOR SHARE", (workspace_id, source_ids)
        ).fetchall()
        if {str(r["id"]): r["content_hash"] for r in current} != approval["payload"]["source_hashes"]:
            raise HTTPException(409, "Evidence changed or deleted; approval invalidated")
        action = approval["payload"]
        if action["account"] != "internal-drafts" or action["operation"] != "record_draft_and_commitments":
            raise HTTPException(403, "Connector operation unavailable")
        receipt_id = uuid4()
        for item in action["commitments"]:
            connection.execute(
                "INSERT INTO commitments(id,task_id,workspace_id,description,source_ids) VALUES(%s,%s,%s,%s,%s)",
                (uuid4(), task_id, workspace_id, item, Jsonb(source_ids)),
            )
        connection.execute(
            "INSERT INTO receipts VALUES(%s,%s,%s,%s,%s,%s,%s,now())",
            (
                receipt_id,
                task_id,
                workspace_id,
                action["operation"],
                expected,
                "Internal draft and commitments committed atomically; no external message sent",
                Jsonb(action),
            ),
        )
        connection.execute(
            "INSERT INTO episodes(id,workspace_id,task_id,summary,source_ids) VALUES(%s,%s,%s,%s,%s)",
            (uuid4(), workspace_id, task_id, task["result"]["summary"], Jsonb(source_ids)),
        )
        connection.execute("UPDATE tasks SET status='completed',stage='verified',updated_at=now() WHERE id=%s", (task_id,))
        event(connection, task_id, "action.verified", {"receipt_id": str(receipt_id), "payload_hash": expected, "destination": "internal"})
    return {"status": "completed", "receipt_id": receipt_id}


# -- Phase 5: exact approvals for external actions (memory/phase5-acceptance.md) -------------------
ACTION_POLICIES = actions.load_policies(settings.action_policies_file)
ACTION_FIELDS = (
    "id,task_id,proposed_by,supersedes,operation,connection,manifest,manifest_digest,policy_id,policy_version,"
    "expires_at,state,approved_by,approved_at,decided_by,reason,created_at,state_changed_at"
).split(",")
ACTION_SELECT = pgsql.SQL("SELECT {} FROM actions ").format(pgsql.SQL(",").join(map(pgsql.Identifier, ACTION_FIELDS)))
WAITING_STATES = ("proposed", "policy_validated", "awaiting_approval")
UNCERTAIN_STATES = ("outcome_unknown", "referred")


def action_view(row) -> dict:
    waiting = row["state"] in ("awaiting_approval", "approved")
    return {**row, "expired": waiting and row["expires_at"] <= datetime.now(timezone.utc)}


def action_for(connection, user, workspace_id: UUID, action_id: UUID, allowed) -> dict:
    membership(connection, user, workspace_id, allowed)
    row = connection.execute(ACTION_SELECT + pgsql.SQL("WHERE id=%s AND workspace_id=%s FOR UPDATE"), (action_id, workspace_id)).fetchone()
    if not row:
        raise HTTPException(404, "Action unavailable")
    return row


def require_mfa_for_actions(user) -> None:
    if settings.mfa_required_for_owners and not user["mfa_enabled_at"]:
        raise HTTPException(403, "Turn on two-step sign-in before deciding external actions")


def expire_overdue(connection, workspace_id: UUID) -> None:
    """Undecided or unstarted actions past their expiry end as expired, so they stop counting as open."""
    connection.execute(
        "UPDATE actions SET state='expired',reason='Not decided or started before it expired' WHERE id IN ("
        "SELECT id FROM actions WHERE workspace_id=%s AND state IN ('awaiting_approval','approved') AND expires_at<=now() "
        "FOR UPDATE SKIP LOCKED)",
        (workspace_id,),
    )


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/actions", status_code=201)
def propose_action(workspace_id: UUID, data: ActionProposal, user=Depends(authenticated)):
    return create_action(workspace_id, data, user, origin="person")


def create_action(workspace_id: UUID, data: ActionProposal, user, *, origin: str) -> dict:
    """origin is set by the server: "assistant" only through the task-draft endpoint."""
    if data.supersedes and data.task_id:
        raise HTTPException(422, "A change keeps the task of the action it replaces; do not send task_id")
    with database() as connection:
        role = membership(connection, user, workspace_id, EDIT_ROLES)
        expire_overdue(connection, workspace_id)
        account = actions.account_connection(data.connection)
        if account:
            require_account_connection(connection, user, workspace_id, role, *account)
        wanted = set(data.evidence_ids)
        require_shared_evidence(connection, workspace_id, wanted)
        hashes = {
            str(row["id"]): row["content_hash"]
            for row in connection.execute(
                "SELECT id,content_hash FROM documents WHERE workspace_id=%s AND id=ANY(%s) AND active FOR SHARE", (workspace_id, list(wanted))
            ).fetchall()
        }
        if data.task_id and not connection.execute("SELECT 1 FROM tasks WHERE id=%s AND workspace_id=%s", (data.task_id, workspace_id)).fetchone():
            raise HTTPException(404, "Task unavailable")
        if data.task_id and not data.supersedes:
            # Serialises proposals for one task; the partial unique index is the final guard.
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("action-task|" + str(data.task_id),))
            if connection.execute("SELECT 1 FROM actions WHERE task_id=%s AND state=ANY(%s)", (data.task_id, list(actions.TASK_OPEN))).fetchone():
                raise HTTPException(409, "This task already has an open action; change or revoke it instead")
        counted = connection.execute(
            "SELECT count(*) AS n FROM actions WHERE workspace_id=%s AND state=ANY(%s)", (workspace_id, list(WAITING_STATES))
        ).fetchone()
        waiting = counted["n"] if counted else 0
        if waiting >= settings.actions_open_limit and not data.supersedes:
            raise HTTPException(429, "Too many actions are waiting for a decision; decide or revoke some first")
        previous = None
        if data.supersedes:
            previous = action_for(connection, user, workspace_id, data.supersedes, EDIT_ROLES)
            if previous["state"] not in ("awaiting_approval", "approved"):
                raise HTTPException(409, "Only an action that has not started can be changed")
        task_id = previous["task_id"] if previous else data.task_id
        try:
            manifest, _policy = actions.build_manifest(
                ACTION_POLICIES,
                workspace_id=str(workspace_id),
                proposed_by=str(user["user_id"]),
                operation=data.operation,
                connection=data.connection,
                target=data.target,
                fields=data.fields,
                evidence=hashes,
                origin=origin,
                allowed_targets=settings.gmail_allowed_recipients,
            )
        except actions.PolicyError as problem:
            raise HTTPException(422, str(problem)) from problem
        manifest_digest = actions.digest(manifest)
        if previous:
            connection.execute(
                "UPDATE actions SET state='revoked',decided_by=%s,reason='Replaced by a changed proposal' WHERE id=%s",
                (user["user_id"], previous["id"]),
            )
        action_id = uuid4()
        try:
            connection.execute(
                """INSERT INTO actions(id,workspace_id,task_id,proposed_by,supersedes,operation,connection,manifest,manifest_digest,
               policy_id,policy_version,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    action_id,
                    workspace_id,
                    task_id,
                    user["user_id"],
                    data.supersedes,
                    data.operation,
                    data.connection,
                    Jsonb(manifest),
                    manifest_digest,
                    manifest["policy"]["id"],
                    manifest["policy"]["version"],
                    datetime.fromisoformat(manifest["expires_at"]),
                ),
            )
        except errors.UniqueViolation as problem:
            raise HTTPException(409, "This task or action already has an open change; reload and try again") from problem
        # The policy check above passed: record both steps, then wait for a person.
        connection.execute("UPDATE actions SET state='policy_validated' WHERE id=%s", (action_id,))
        connection.execute("UPDATE actions SET state='awaiting_approval' WHERE id=%s", (action_id,))
        audit(
            connection,
            workspace_id,
            user["user_id"],
            "action.proposed",
            {"action_id": str(action_id), "digest": manifest_digest, "origin": origin, "supersedes": str(data.supersedes or "")},
        )
        row = connection.execute(ACTION_SELECT + pgsql.SQL("WHERE id=%s"), (action_id,)).fetchone()
    return action_view(row)


# The agent's task draft is a message; turning it into an external action is always a proposal.
DRAFT_OPERATION = "send_message"


def draft_operation(connection_name: str | None) -> tuple[str, str]:
    """(operation, connection) for a task draft: the simulator by default, or the account operation
    with the same fields (send_email for gmail-<id>) when the person picks their account connection."""
    if not connection_name:
        return DRAFT_OPERATION, ACTION_POLICIES["operations"][DRAFT_OPERATION]["connections"][0]
    account = actions.account_connection(connection_name)
    wanted = set(ACTION_POLICIES["operations"][DRAFT_OPERATION]["fields"])
    for name, policy in ACTION_POLICIES["operations"].items():
        if account and account[0] in policy["connections"] and set(policy["fields"]) == wanted and policy["target"] == "recipient":
            return name, connection_name
    raise HTTPException(422, "A task draft can be sent only through the test simulator or an email account connection")


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/tasks/{task_id}/propose-action", status_code=201)
def propose_from_task(workspace_id: UUID, task_id: UUID, choice: TaskActionChoice | None = None, user=Depends(authenticated)):
    """The assistant may only propose (B9): its draft becomes an action waiting for a person."""
    operation, connection_name = draft_operation(choice.connection if choice else None)
    with database() as connection:
        task_for(connection, user, workspace_id, task_id, allowed=EDIT_ROLES)
        approval = connection.execute(
            "SELECT payload,decision,expires_at<=now() AS lapsed FROM approvals WHERE task_id=%s AND workspace_id=%s", (task_id, workspace_id)
        ).fetchone()
    draft = approval["payload"] if approval else None
    if approval is None or not draft or not draft.get("body"):
        raise HTTPException(409, "This task has no draft to propose")
    if approval["decision"] == "rejected" or (approval["decision"] is None and approval["lapsed"]):
        raise HTTPException(409, "This draft was rejected or expired; it cannot be proposed")
    try:
        data = ActionProposal(
            operation=operation,
            connection=connection_name,
            target=draft["recipient"],
            fields={"subject": draft["subject"], "body": draft["body"]},
            evidence_ids=draft["source_ids"],
            task_id=task_id,
        )
    except ValidationError as problem:
        raise HTTPException(422, "The draft does not fit an external action") from problem
    return create_action(workspace_id, data, user, origin="assistant")


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/actions")
def list_actions(workspace_id: UUID, view: str = "all", user=Depends(authenticated)):
    if view not in ("all", "waiting", "uncertain"):
        raise HTTPException(422, "Unknown view")
    states = {"waiting": list(WAITING_STATES) + ["approved"], "uncertain": list(UNCERTAIN_STATES)}.get(view)
    with database() as connection:
        membership(connection, user, workspace_id)
        expire_overdue(connection, workspace_id)
        rows = connection.execute(
            ACTION_SELECT + pgsql.SQL("WHERE workspace_id=%s AND (%s::text[] IS NULL OR state=ANY(%s)) ORDER BY created_at DESC LIMIT %s"),
            (workspace_id, states, states, settings.history_limit),
        ).fetchall()
    return [action_view(row) for row in rows]


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/actions/{action_id}")
def action_detail(workspace_id: UUID, action_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        row = connection.execute(ACTION_SELECT + pgsql.SQL("WHERE id=%s AND workspace_id=%s"), (action_id, workspace_id)).fetchone()
        if not row:
            raise HTTPException(404, "Action unavailable")
        previous = None
        if row["supersedes"]:
            previous = connection.execute(
                "SELECT id,manifest,manifest_digest,state FROM actions WHERE id=%s AND workspace_id=%s", (row["supersedes"], workspace_id)
            ).fetchone()
        successor = connection.execute("SELECT id FROM actions WHERE supersedes=%s AND workspace_id=%s", (action_id, workspace_id)).fetchone()
        events = connection.execute(
            "SELECT from_state,to_state,actor,detail,created_at FROM action_events WHERE action_id=%s ORDER BY id", (action_id,)
        ).fetchall()
    return {**action_view(row), "previous": previous, "successor": successor["id"] if successor else None, "events": events}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/actions/{action_id}/approve")
def approve_action(workspace_id: UUID, action_id: UUID, data: ActionApproval, user=Depends(authenticated)):
    require_mfa_for_actions(user)
    with database() as connection:
        row = action_for(connection, user, workspace_id, action_id, DECIDE_ROLES)
        if row["state"] != "awaiting_approval":
            raise HTTPException(409, "This action is not waiting for approval")
        if not hmac.compare_digest(row["manifest_digest"], data.manifest_digest) or actions.digest(row["manifest"]) != row["manifest_digest"]:
            raise HTTPException(409, "The action changed after you reviewed it; review it again")
        if row["expires_at"] <= datetime.now(timezone.utc):
            connection.execute("UPDATE actions SET state='expired',reason='Not approved before it expired' WHERE id=%s", (action_id,))
            connection.commit()
            raise HTTPException(409, "This action expired; propose it again")
        if not actions.policy_current(ACTION_POLICIES, row["manifest"]):
            raise HTTPException(409, "The rules for this operation changed; propose it again")
        evidence = row["manifest"]["evidence"]
        current = connection.execute(
            "SELECT id,content_hash FROM documents WHERE workspace_id=%s AND id=ANY(%s::uuid[]) AND active FOR SHARE", (workspace_id, list(evidence))
        ).fetchall()
        if {str(r["id"]): r["content_hash"] for r in current} != evidence:
            raise HTTPException(409, "Evidence changed or was deleted; propose the action again")
        connection.execute(
            "UPDATE actions SET state='approved',approved_by=%s,approved_digest=%s,approved_at=now(),decided_by=%s WHERE id=%s",
            (user["user_id"], row["manifest_digest"], user["user_id"], action_id),
        )
        audit(connection, workspace_id, user["user_id"], "action.approved", {"action_id": str(action_id), "digest": row["manifest_digest"]})
    return {"status": "approved", "manifest_digest": row["manifest_digest"]}


def end_action(workspace_id: UUID, action_id: UUID, user, allowed, states: tuple, state: str, reason: str) -> dict:
    with database() as connection:
        row = action_for(connection, user, workspace_id, action_id, allowed)
        if row["state"] not in states:
            raise HTTPException(409, "This action can no longer be " + state + ("; it has already started" if state == "revoked" else ""))
        connection.execute("UPDATE actions SET state=%s,decided_by=%s,reason=%s WHERE id=%s", (state, user["user_id"], reason or None, action_id))
        audit(connection, workspace_id, user["user_id"], "action." + state, {"action_id": str(action_id)})
    return {"status": state}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/actions/{action_id}/reject")
def reject_action(workspace_id: UUID, action_id: UUID, data: ActionReason, user=Depends(authenticated)):
    return end_action(workspace_id, action_id, user, DECIDE_ROLES, ("awaiting_approval",), "rejected", data.reason)


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/actions/{action_id}/revoke")
def revoke_action(workspace_id: UUID, action_id: UUID, data: ActionReason, user=Depends(authenticated)):
    # Until the executor starts it. A sent action cannot be unsent.
    return end_action(workspace_id, action_id, user, EDIT_ROLES | DECIDE_ROLES, ("awaiting_approval", "approved"), "revoked", data.reason)


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/actions/{action_id}/resolve")
def resolve_action(workspace_id: UUID, action_id: UUID, data: ActionResolution, user=Depends(authenticated)):
    """A person records what happened when the provider could not say (the reconciliation queue)."""
    require_mfa_for_actions(user)
    return end_action(workspace_id, action_id, user, DECIDE_ROLES, ("referred",), data.outcome, data.reason)


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/memory")
def memory(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return {
            # source_deleted: the summary text was erased because a document it was built from is gone.
            "episodes": connection.execute(
                "SELECT e.*, EXISTS (SELECT 1 FROM deletion_tombstones t WHERE t.workspace_id = e.workspace_id"
                " AND jsonb_typeof(e.source_ids) = 'array' AND e.source_ids ? t.document_id::text) AS source_deleted"
                " FROM episodes e WHERE e.workspace_id=%s ORDER BY e.created_at DESC LIMIT %s",
                (workspace_id, settings.history_limit),
            ).fetchall(),
            "commitments": connection.execute(
                "SELECT * FROM commitments WHERE workspace_id=%s ORDER BY created_at DESC LIMIT %s", (workspace_id, settings.history_limit)
            ).fetchall(),
        }


def episode_change(workspace_id: UUID, episode_id: UUID, user, sql: str, values: tuple, action: str) -> dict:
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        row = connection.execute(sql, (*values, user["user_id"], episode_id, workspace_id)).fetchone()
        if not row:
            raise HTTPException(404, "Memory entry unavailable or already expired")
        audit(connection, workspace_id, user["user_id"], action, {"episode_id": str(episode_id)})
    return {"id": str(episode_id), "status": action.removeprefix("memory.")}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/episodes/{episode_id}/correct")
def correct_episode(workspace_id: UUID, episode_id: UUID, data: EpisodeCorrection, user=Depends(authenticated)):
    """Takes effect at the next task start: tasks read memory when they begin (the session boundary)."""
    return episode_change(
        workspace_id,
        episode_id,
        user,
        "UPDATE episodes SET corrected_summary=%s,corrected_at=now(),corrected_by=%s WHERE id=%s AND workspace_id=%s AND expired_at IS NULL RETURNING id",
        (data.summary,),
        "memory.corrected",
    )


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/episodes/{episode_id}/expire")
def expire_episode(workspace_id: UUID, episode_id: UUID, user=Depends(authenticated)):
    return episode_change(
        workspace_id,
        episode_id,
        user,
        "UPDATE episodes SET expired_at=now(),expired_by=%s WHERE id=%s AND workspace_id=%s AND expired_at IS NULL RETURNING id",
        (),
        "memory.expired",
    )


@app.get(settings.api_prefix + "/capabilities")
def capabilities(user=Depends(authenticated)):
    return {
        "engine": "Nous Hermes Agent",
        "revision": settings.hermes_revision,
        "model": settings.model_id,
        "inference_profile": settings.inference_profile,
        "local_only": settings.inference_profile == "local",
        "model_available": available(settings) if settings.inference_profile == "local" else None,
        "limits": {
            "requestChars": settings.max_request_chars,
            "documentChars": settings.max_document_chars,
            "batchItems": batch_item_limit(),
            "bodyBytes": settings.max_http_body_bytes,
            "requestMinChars": REQUEST_MIN_CHARS,
            "evidenceItems": EVIDENCE_MAX_ITEMS,
            "titleChars": TITLE_MAX_CHARS,
            "clientChars": CLIENT_MAX_CHARS,
            "recipientChars": RECIPIENT_MAX_CHARS,
            "recipientMinChars": RECIPIENT_MIN_CHARS,
            # Phase 7: schedule form bounds; the shortest interval a schedule may repeat at.
            "scheduleNameChars": SCHEDULE_NAME_MAX_CHARS,
            "scheduleMinIntervalMinutes": settings.schedule_min_interval_minutes,
            "scheduleMaxIntervalMinutes": SCHEDULE_INTERVAL_MAX_MINUTES,
            "timezoneChars": TIMEZONE_MAX_CHARS,
        },
        "knowledge": {
            "mediaTypes": settings.knowledge_media_types,
            "titleChars": TITLE_MAX_CHARS,
            "sourceChars": SOURCE_MAX_CHARS,
            "documentMinChars": DOCUMENT_MIN_CHARS,
            "questionChars": [QUESTION_MIN_CHARS, QUESTION_MAX_CHARS],
            "correctionChars": [EPISODE_SUMMARY_MIN_CHARS, EPISODE_SUMMARY_MAX_CHARS],
            # True when chunks are also ranked by meaning (embeddings), not only by keywords.
            "semantic": settings.embedding_provider != "none",
            # The documents list holds at most this many: a citation missing from a full list is unknown, not removed.
            "listLimit": settings.history_limit,
            # True when the local model confirms an excerpt states the answer before it is cited.
            "answerCheck": settings.knowledge_answer_check != "off",
        },
        # Deciding external actions (approve, resolve) needs two-step sign-in when this is true.
        "actionsRequireMfa": settings.mfa_required_for_owners,
        "actionLimits": {
            "targetChars": ACTION_TARGET_MAX_CHARS,
            "reasonChars": ACTION_REASON_MAX_CHARS,
            "resolveReasonMinChars": ACTION_RESOLVE_REASON_MIN_CHARS,
            # The operation a task's draft becomes (the task-draft endpoint).
            "draftOperation": DRAFT_OPERATION,
            # Each list view returns at most this many actions, newest first.
            "listLimit": settings.history_limit,
        },
        # Phase 6: account connections. Recipients are the owner-controlled allowlist; the Drive
        # target is the one test folder the executor accepts.
        "accounts": {
            "enabled": settings.connectors_enabled,
            "kinds": {
                kind: {
                    "label": entry["label"],
                    "scopes": entry["scopes"],
                    "read": entry["read"],
                    "write": entry["write"],
                    "limits": entry["limits"],
                }
                for kind, entry in CONNECTOR_REGISTRY["connectors"].items()
            },
            # Private: listed only to workspace members (GET /workspaces/{id}/connections).
            "allowedRecipients": [],
            "driveTarget": ("drive:folder/" + settings.drive_folder_id) if settings.connectors_enabled and settings.drive_folder_id else None,
            "telegramBot": settings.telegram_bot_username or None,
        },
        # Phase 5: what may be proposed, from the one policy file the server and executor enforce.
        # Operations that need an account connection are offered only while connectors are on.
        "actions": {
            name: {
                "connections": policy["connections"],
                "target": policy["target"],
                "targetPattern": policy["targetPattern"],
                "privateAllowlist": bool(policy.get("privateAllowlist")),
                "fields": {field: [bounds["min"], bounds["max"]] for field, bounds in policy["fields"].items()},
                "evidence": [policy["evidence"]["min"], policy["evidence"]["max"]],
                "approvalMinutes": policy["approvalMinutes"],
            }
            for name, policy in ACTION_POLICIES["operations"].items()
            if settings.connectors_enabled or not set(policy["connections"]) <= actions.ACCOUNT_KINDS
        },
        "roles": ["coordinator", "researcher", "operator"],
        "connectors": {
            "internal-drafts": "operational",
            "simulator-mail": "test provider only",
            "simulator-crm": "test provider only",
            # Phase 6: Google Testing mode (listed test users only); per-account health is in /connections.
            "gmail": "test accounts only" if settings.connectors_enabled else "not configured",
            "drive": "test accounts only" if settings.connectors_enabled else "not configured",
            "telegram": "notifications only" if settings.connectors_enabled and settings.telegram_bot_username else "not configured",
            "external-crm": "not configured",
        },
    }


def assistant_allowed(connection, caller: str, limit: int | None = None) -> bool:
    """Per-caller sliding window; only a hash of the caller key is stored."""
    limit = settings.assistant_rate_per_minute if limit is None else limit
    key = digest("assistant|" + caller)
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
    connection.execute("DELETE FROM assistant_requests WHERE happened_at<now()-make_interval(secs=>%s)", (settings.assistant_rate_window_seconds,))
    row = connection.execute(
        "SELECT count(*) AS count FROM assistant_requests WHERE key=%s AND happened_at>now()-make_interval(secs=>%s)",
        (key, settings.assistant_rate_window_seconds),
    ).fetchone()
    if row and row["count"] >= limit:
        return False
    connection.execute("INSERT INTO assistant_requests(key) VALUES(%s)", (key,))
    return True


def assistant_reply(question: assistant.Question, audience: assistant.Audience, request: Request, caller: str | None = None):
    if not settings.assistant_enabled:
        ops.ASSISTANT.add(audience, "disabled")
        return JSONResponse(
            {
                "status": "disabled",
                "contact_url": settings.assistant_contact_url,
                "disclosure": assistant.load(settings.assistant_knowledge_file).disclosure,
            },
            status_code=503,
        )
    with database() as connection:
        # Signed-in callers are limited per user; public callers per client address.
        if not assistant_allowed(connection, caller or "host|" + (request.client.host if request.client else "unknown")):
            ops.ASSISTANT.add(audience, "rate_limited")
            raise HTTPException(429, "Too many questions; try again in a minute")
    timer = Timer()
    prompts = json.loads(settings.prompts_file.read_text())
    result = assistant.answer(settings, question, audience, prompts)
    # Metrics only: never the question or the answer text.
    log_event(
        log,
        "assistant.answered",
        audience=audience,
        mode=result["mode"],
        grounded=result["grounded"],
        citations=len(result["citations"]),
        degraded=result.get("degraded"),
        duration_ms=timer.milliseconds(),
    )
    ops.ASSISTANT.add(audience, ops.outcome_of(result))
    return result


@app.post(settings.api_prefix + "/assistant/ask")
def ask_public(question: assistant.Question, request: Request):
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(403, "Request origin invalid")
    return assistant_reply(question, "public", request)


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/assistant/ask")
def ask_signed_in(workspace_id: UUID, question: assistant.Question, request: Request, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
    # The operator runbook audience belongs to the platform administrator, not to every workspace owner.
    audience: assistant.Audience = "admin" if user["is_admin"] else "signed_in"
    reply = assistant_reply(question, audience, request, caller="user|" + str(user["user_id"]))
    if audience == "admin" and isinstance(reply, dict):
        # Phase 9 (F7): the administrator's answers carry live platform counts (no tenant text).
        reply["liveStatus"] = admin_status()
    return reply


def admin_status() -> dict:
    with system_database() as connection:
        alerts = ops.open_alerts(connection, settings.alerts_file)
        beats = ops.heartbeats(connection)
        queued = connection.execute(
            "SELECT count(*) AS n, extract(epoch FROM now()-min(created_at))::int AS age FROM tasks WHERE status='queued'"
        ).fetchone()
    return {
        "openAlerts": {severity: sum(row["severity"] == severity for row in alerts) for severity in ("critical", "warning")},
        "alertKinds": sorted({row["kind"] for row in alerts}),
        "workerHeartbeatSeconds": beats["worker"],
        "executorHeartbeatSeconds": beats["executor"],
        "queuedTasks": queued["n"] if queued else 0,
        "oldestQueuedSeconds": queued["age"] if queued else None,
    }


# ---------------------------------------------------------------------------
# Workspace access: members, invitations and the signed-in user's second factor.
# ---------------------------------------------------------------------------


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/members")
def members(workspace_id: UUID, user=Depends(authenticated)):
    require_mfa_for_management(user)
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        listed = connection.execute(
            "SELECT m.user_id,u.email,m.role,(u.mfa_enabled_at IS NOT NULL) AS mfa,m.added_at FROM members m JOIN users u ON u.id=m.user_id "
            "WHERE m.workspace_id=%s ORDER BY m.added_at",
            (workspace_id,),
        ).fetchall()
        invitations = connection.execute(
            "SELECT id,email,role,expires_at FROM invitations WHERE workspace_id=%s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at>now() "
            "ORDER BY created_at",
            (workspace_id,),
        ).fetchall()
    return {"members": listed, "invitations": invitations}


def lock_owners(connection, workspace_id, caller) -> int:
    """Lock the owner rows and re-check the caller under that lock.

    membership() reads the caller's role without a lock; if another owner removed or demoted
    this caller while the request was in flight, the locked list no longer contains them.
    """
    rows = connection.execute("SELECT user_id FROM members WHERE workspace_id=%s AND role='owner' FOR UPDATE", (workspace_id,)).fetchall()
    if caller not in {row["user_id"] for row in rows}:
        raise HTTPException(403, "Your role does not allow this action")
    return len(rows)


@app.patch(settings.api_prefix + "/workspaces/{workspace_id}/members/{member_id}")
def change_role(workspace_id: UUID, member_id: UUID, data: RoleChange, user=Depends(authenticated)):
    require_mfa_for_management(user)
    if member_id == user["user_id"]:
        raise HTTPException(409, "You cannot change your own role")
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        owners = lock_owners(connection, workspace_id, user["user_id"])
        current = connection.execute("SELECT role FROM members WHERE workspace_id=%s AND user_id=%s FOR UPDATE", (workspace_id, member_id)).fetchone()
        if not current:
            raise HTTPException(404, "Member unavailable")
        if current["role"] == "owner" and data.role != "owner" and owners <= 1:
            raise HTTPException(409, "A workspace needs at least one owner")
        connection.execute("UPDATE members SET role=%s WHERE workspace_id=%s AND user_id=%s", (data.role, workspace_id, member_id))
        if data.role not in DECIDE_ROLES:
            # Only owners and approvers may hold account connections: a demoted person's end now.
            retire_connections(connection, workspace_id, member_id, "The person who connected it is no longer an owner or approver")
        audit(connection, workspace_id, user["user_id"], "member.role_changed", {"member": str(member_id), "from": current["role"], "to": data.role})
    return {"status": "updated", "role": data.role}


def retire_connections(connection, workspace_id: UUID, member_id: UUID, reason: str) -> None:
    """End a person's account connections in a workspace: unfinished consents fail at once; working
    ones are revoked at the provider by the executor (disconnect_requested)."""
    connection.execute(
        "UPDATE connections SET status='failed',last_error=%s,updated_at=now() WHERE workspace_id=%s AND owner_user_id=%s AND status='pending'",
        (reason, workspace_id, member_id),
    )
    connection.execute(
        "UPDATE connections SET status='disconnect_requested',last_error=%s,updated_at=now()"
        " WHERE workspace_id=%s AND owner_user_id=%s AND status IN ('active','needs_reconnect')",
        (reason, workspace_id, member_id),
    )


@app.delete(settings.api_prefix + "/workspaces/{workspace_id}/members/{member_id}")
def remove_member(workspace_id: UUID, member_id: UUID, user=Depends(authenticated)):
    require_mfa_for_management(user)
    if member_id == user["user_id"]:
        raise HTTPException(409, "You cannot remove yourself")
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        owners = lock_owners(connection, workspace_id, user["user_id"])
        removed = connection.execute("DELETE FROM members WHERE workspace_id=%s AND user_id=%s RETURNING role", (workspace_id, member_id)).fetchone()
        if not removed:
            raise HTTPException(404, "Member unavailable")
        if removed["role"] == "owner" and owners <= 1:
            raise HTTPException(409, "A workspace needs at least one owner")
        # Phase 6: the person's accounts leave with them. Working ones are revoked by the executor
        # (which also refuses to use a connection whose owner is no longer an owner or approver).
        retire_connections(connection, workspace_id, member_id, "The person who connected it left the workspace")
        connection.execute(
            "UPDATE telegram_chats SET removed_at=now() WHERE workspace_id=%s AND user_id=%s AND removed_at IS NULL", (workspace_id, member_id)
        )
        # Access ends at the next request: every request re-checks membership.
        audit(connection, workspace_id, user["user_id"], "member.removed", {"member": str(member_id), "role": removed["role"]})
    return {"status": "removed"}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/invitations", status_code=201)
def invite(workspace_id: UUID, data: InvitationInput, user=Depends(authenticated)):
    require_mfa_for_management(user)
    email = data.email.lower()
    token = secrets.token_urlsafe(32)
    invitation_id = uuid4()
    expires = datetime.now(timezone.utc) + timedelta(seconds=settings.invitation_seconds)
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        lock_owners(connection, workspace_id, user["user_id"])
        already = connection.execute(
            "SELECT 1 FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=%s AND u.email=%s", (workspace_id, email)
        ).fetchone()
        if already:
            raise HTTPException(409, "Already a member")
        connection.execute(
            "UPDATE invitations SET revoked_at=now() WHERE workspace_id=%s AND email=%s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at<=now()",
            (workspace_id, email),
        )
        if connection.execute(
            "SELECT 1 FROM invitations WHERE workspace_id=%s AND email=%s AND accepted_at IS NULL AND revoked_at IS NULL", (workspace_id, email)
        ).fetchone():
            raise HTTPException(409, "An open invitation already exists; revoke it first")
        try:
            connection.execute(
                "INSERT INTO invitations(id,workspace_id,email,role,token_hash,invited_by,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (invitation_id, workspace_id, email, data.role, digest(token), user["user_id"], expires),
            )
        except errors.UniqueViolation:
            # A concurrent request created the open invitation first.
            raise HTTPException(409, "An open invitation already exists; revoke it first") from None
        audit(connection, workspace_id, user["user_id"], "invitation.created", {"invitation": str(invitation_id), "role": data.role})
    # The token is returned once and stored only as a hash.
    return {"id": invitation_id, "token": token, "expires_at": expires}


@app.delete(settings.api_prefix + "/workspaces/{workspace_id}/invitations/{invitation_id}")
def revoke_invitation(workspace_id: UUID, invitation_id: UUID, user=Depends(authenticated)):
    require_mfa_for_management(user)
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        lock_owners(connection, workspace_id, user["user_id"])
        if not connection.execute(
            "UPDATE invitations SET revoked_at=now() WHERE id=%s AND workspace_id=%s AND accepted_at IS NULL AND revoked_at IS NULL RETURNING id",
            (invitation_id, workspace_id),
        ).fetchone():
            raise HTTPException(404, "Invitation unavailable")
        audit(connection, workspace_id, user["user_id"], "invitation.revoked", {"invitation": str(invitation_id)})
    return {"status": "revoked"}


@app.post(settings.api_prefix + "/invitations/accept")
def accept_invitation(data: AcceptInvitation, request: Request):
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(403, "Request origin invalid")
    email = data.email.lower()
    key = digest("invite|" + (request.client.host if request.client else "unknown"))
    # The token is the only authority here, so the lookup runs in system scope and every
    # failure answers the same way to avoid revealing which part was wrong.
    unavailable = HTTPException(404, "Invitation unavailable or expired")
    with system_database() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        attempts = connection.execute(
            "SELECT count(*) AS count FROM login_attempts WHERE key=%s AND happened_at>now()-make_interval(secs=>%s)",
            (key, settings.login_window_seconds),
        ).fetchone()
        if attempts and attempts["count"] >= settings.login_max_attempts:
            raise HTTPException(429, "Too many attempts; try later")
        connection.execute("INSERT INTO login_attempts(key) VALUES(%s)", (key,))
        connection.commit()
        invitation = connection.execute(
            "SELECT * FROM invitations WHERE token_hash=%s AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at>now() FOR UPDATE",
            (digest(data.token),),
        ).fetchone()
        if not invitation or not hmac.compare_digest(invitation["email"], email):
            raise unavailable
        account = connection.execute("SELECT * FROM users WHERE email=%s FOR UPDATE", (email,)).fetchone()
        if account:
            if not verify_password(data.password, account["password_hash"]):
                raise HTTPException(401, "Email or password incorrect")
            user_id = account["id"]
        else:
            if len(data.password) < settings.password_min_chars:
                raise HTTPException(422, f"Choose a password of at least {settings.password_min_chars} characters")
            user_id = uuid4()
            try:
                connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,%s,%s)", (user_id, email, password_hash(data.password)))
            except errors.UniqueViolation:
                # Another invitation for the same address created the account at the same moment.
                raise HTTPException(409, "This account was just created; accept the invitation again with its password") from None
        if connection.execute("SELECT 1 FROM members WHERE user_id=%s AND workspace_id=%s", (user_id, invitation["workspace_id"])).fetchone():
            raise HTTPException(409, "Already a member")
        connection.execute(
            "INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,%s)", (user_id, invitation["workspace_id"], invitation["role"])
        )
        connection.execute("UPDATE invitations SET accepted_at=now(),accepted_by=%s WHERE id=%s", (user_id, invitation["id"]))
        audit(
            connection, invitation["workspace_id"], user_id, "invitation.accepted", {"invitation": str(invitation["id"]), "role": invitation["role"]}
        )
    return {"status": "joined", "workspace_id": invitation["workspace_id"], "role": invitation["role"]}


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/audit")
def audit_trail(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return connection.execute(
            "SELECT action,detail,actor_id,created_at FROM audit_log WHERE workspace_id=%s ORDER BY id DESC LIMIT %s",
            (workspace_id, settings.history_limit),
        ).fetchall()


@app.get(settings.api_prefix + "/mfa")
def mfa_status(user=Depends(authenticated)):
    with database() as connection:
        scope_user(connection, user["user_id"])
        owns = connection.execute("SELECT 1 FROM members WHERE user_id=%s AND role='owner' LIMIT 1", (user["user_id"],)).fetchone()
    return {"enabled": bool(user["mfa_enabled_at"]), "required": bool(owns) and settings.mfa_required_for_owners}


@app.post(settings.api_prefix + "/mfa/enroll")
def mfa_enroll(user=Depends(authenticated)):
    if user["mfa_enabled_at"]:
        raise HTTPException(409, "Two-step sign-in is already on")
    secret = mfa.new_secret()
    with database() as connection:
        connection.execute(
            "UPDATE users SET mfa_secret=%s,mfa_last_step=NULL WHERE id=%s AND mfa_enabled_at IS NULL",
            (mfa.encrypt(secret, settings.mfa_key.get_secret_value()), user["user_id"]),
        )
    # Shown once so the user can add it to an authenticator; stored only encrypted.
    return {"secret": secret, "uri": mfa.provisioning_uri(secret, user["email"], settings.mfa_issuer)}


@app.post(settings.api_prefix + "/mfa/confirm")
def mfa_confirm(data: SecondFactor, user=Depends(authenticated)):
    with database() as connection:
        account = connection.execute("SELECT * FROM users WHERE id=%s FOR UPDATE", (user["user_id"],)).fetchone()
        if not account or account["mfa_enabled_at"] or not account["mfa_secret"]:
            raise HTTPException(409, "Start two-step sign-in setup first")
        if not data.code.isdigit() or not second_factor_valid(connection, account, data.code):
            raise HTTPException(422, "Code incorrect; check the authenticator's time and try again")
        codes = mfa.recovery_codes()
        connection.execute("DELETE FROM recovery_codes WHERE user_id=%s", (user["user_id"],))
        for code in codes:
            connection.execute("INSERT INTO recovery_codes(user_id,code_hash) VALUES(%s,%s)", (user["user_id"], mfa.code_hash(code)))
        connection.execute("UPDATE users SET mfa_enabled_at=now() WHERE id=%s", (user["user_id"],))
        # Other sessions were created without the second factor; end them.
        connection.execute("DELETE FROM sessions WHERE user_id=%s AND token_hash<>%s", (user["user_id"], user["token_hash"]))
    return {"recovery_codes": codes}


# -- Phase 6 connectors (memory/phase6-design.md) ------------------------------------------------
#
# The API starts consent and records what Google returns; it never holds the client secret or a
# provider token and never calls a provider. The executor redeems codes, revokes on disconnect and
# does all provider work. The session cookie is SameSite=Strict, so Google's redirect to the
# callback carries no session. The callback is authorized by the single-use state (bound to the
# person and workspace when consent started, ten minutes, stored only as a hash) together with a
# one-time cookie set in the browser that started consent (SameSite=Lax, so Google's top-level
# redirect carries it; only its hash is stored): a consent link handed to someone else connects
# nothing (RFC 6749 10.12, RFC 9700). PKCE S256 binds the code to the verifier the executor holds.

CONNECTOR_REGISTRY = json.loads(settings.connectors_file.read_text(encoding="utf-8"))
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_LENGTH = 8
CONSENT_COOKIE = "praxis_consent_"  # + the first 16 hex of the state's hash: one per consent attempt
CONSENT_COOKIE_PATH = settings.api_prefix + "/connectors/google/callback"


def connectors_on() -> None:
    if not settings.connectors_enabled:
        raise HTTPException(404, "Account connections are not available in this release")


def require_account_connection(connection, user, workspace_id: UUID, role: str, kind: str, connection_id: str) -> None:
    """A proposal through an account: active, this workspace, and proposed by the person who
    connected it or by someone who may decide (C4)."""
    connectors_on()
    row = connection.execute(
        "SELECT owner_user_id,kind,status FROM connections WHERE id=%s AND workspace_id=%s", (connection_id, workspace_id)
    ).fetchone()
    if not row or row["kind"] != kind:
        raise HTTPException(404, "Connection unavailable")
    if row["status"] != "active":
        raise HTTPException(409, "This connection is not active; connect the account again")
    if str(row["owner_user_id"]) != str(user["user_id"]) and role not in DECIDE_ROLES:
        raise HTTPException(403, "Only the person who connected this account, an owner or an approver can use it")


def connection_view(row: dict) -> dict:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "account": row["account"],
        "status": row["status"],
        "lastError": row["last_error"],
        "healthCheckedAt": row["health_checked_at"],
        "createdAt": row["created_at"],
        "ownerEmail": row["owner_email"],
        "mine": row["mine"],
    }


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/connections")
def list_connections(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        role = membership(connection, user, workspace_id)
        rows = connection.execute(
            "SELECT c.*,u.email AS owner_email,(c.owner_user_id=%s) AS mine FROM connections c JOIN users u ON u.id=c.owner_user_id"
            " WHERE c.workspace_id=%s AND c.status<>'disconnected' ORDER BY c.created_at DESC LIMIT %s",
            (user["user_id"], workspace_id, settings.history_limit),
        ).fetchall()
        chats = connection.execute(
            "SELECT t.id,t.paired_at,u.email,(t.user_id=%s) AS mine FROM telegram_chats t JOIN users u ON u.id=t.user_id"
            " WHERE t.workspace_id=%s AND t.removed_at IS NULL ORDER BY t.paired_at DESC",
            (user["user_id"], workspace_id),
        ).fetchall()
        staged = connection.execute(
            "SELECT count(*) FILTER (WHERE ingested_at IS NULL) AS waiting, count(*) AS total, max(received_at) AS last"
            " FROM inbound_messages WHERE workspace_id=%s AND NOT skipped",
            (workspace_id,),
        ).fetchone()
    return {
        "enabled": settings.connectors_enabled,
        "connections": [connection_view(row) for row in rows],
        "telegram": {
            "bot": settings.telegram_bot_username or None,
            "chats": [{"id": row["id"], "pairedAt": row["paired_at"], "email": row["email"], "mine": row["mine"]} for row in chats],
        },
        "inbound": {
            "waiting": staged["waiting"] if staged else 0,
            "total": staged["total"] if staged else 0,
            "last": staged["last"] if staged else None,
        },
        # The owner-controlled recipients, shown only to members of a workspace (never in capabilities).
        "allowedRecipients": settings.gmail_allowed_recipients if settings.connectors_enabled and role in (EDIT_ROLES | DECIDE_ROLES) else [],
    }


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/connections", status_code=201)
def start_connection(workspace_id: UUID, data: ConnectionStart, response: Response, user=Depends(authenticated)):
    """Begin Google consent for a Gmail or Drive account; returns the URL to open."""
    connectors_on()
    require_mfa_for_actions(user)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    browser = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    connection_id = uuid4()
    with database() as connection:
        membership(connection, user, workspace_id, DECIDE_ROLES)
        # One live connection of a kind per person: a pending attempt is abandoned, an account that
        # needs reconnecting is disconnected (its token revoked) before the new consent.
        connection.execute(
            "UPDATE connections SET status='failed',last_error='Replaced by a new connection attempt',updated_at=now()"
            " WHERE workspace_id=%s AND owner_user_id=%s AND kind=%s AND status='pending'",
            (workspace_id, user["user_id"], data.kind),
        )
        connection.execute(
            "UPDATE connections SET status='disconnect_requested',updated_at=now()"
            " WHERE workspace_id=%s AND owner_user_id=%s AND kind=%s AND status='needs_reconnect'",
            (workspace_id, user["user_id"], data.kind),
        )
        # The replaced connection is revoked in the background; only a working one blocks a new consent.
        if connection.execute(
            "SELECT 1 FROM connections WHERE workspace_id=%s AND owner_user_id=%s AND kind=%s AND status='active'",
            (workspace_id, user["user_id"], data.kind),
        ).fetchone():
            raise HTTPException(409, "You already have this account connected; disconnect it first")
        connection.execute(
            "INSERT INTO connections(id,workspace_id,kind,owner_user_id,scopes) VALUES(%s,%s,%s,%s,%s)",
            (connection_id, workspace_id, data.kind, user["user_id"], CONNECTOR_REGISTRY["connectors"][data.kind]["scopes"]),
        )
        connection.execute(
            "INSERT INTO oauth_states(state_hash,connection_id,workspace_id,user_id,code_verifier,browser_hash,expires_at)"
            " VALUES(%s,%s,%s,%s,%s,%s,now()+make_interval(mins=>%s))",
            (digest(state), connection_id, workspace_id, user["user_id"], verifier, digest(browser), settings.oauth_state_minutes),
        )
    # Lax (not Strict): Google's top-level redirect back to the callback must carry it. Named per
    # attempt, so a Gmail and a Drive consent started in two tabs do not overwrite each other.
    response.set_cookie(
        CONSENT_COOKIE + digest(state)[:16],
        browser,
        max_age=settings.oauth_state_minutes * 60,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path=CONSENT_COOKIE_PATH,
    )
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.google_redirect_uri,
            "response_type": "code",
            "scope": " ".join(CONNECTOR_REGISTRY["connectors"][data.kind]["scopes"]),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # A refresh token is needed for work after this visit; consent is shown every time so
            # Google returns one even for an account connected before.
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    with database() as connection:
        membership(connection, user, workspace_id, DECIDE_ROLES)
        audit(connection, workspace_id, user["user_id"], "connection.consent_started", {"connection_id": str(connection_id), "kind": data.kind})
    log_event(log, "connector.consent_started", workspace_id=str(workspace_id), kind=data.kind)
    return {"id": connection_id, "url": settings.google_auth_url + "?" + query, "expiresInMinutes": settings.oauth_state_minutes}


@app.get(settings.api_prefix + "/connectors/google/callback")
def google_callback(request: Request):
    """Google's redirect after consent. Records the code for the executor; never echoes it."""
    connectors_on()
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    denied = request.query_params.get("error", "")
    browser = request.cookies.get(CONSENT_COOKIE + digest(state)[:16], "") if state else ""
    outcome = "invalid"
    if 20 <= len(state) <= 200 and len(code) <= 2048 and 20 <= len(browser) <= 200:
        with system_database() as connection:
            # Only from the browser that started this consent: a forwarded link changes nothing.
            row = connection.execute(
                "UPDATE oauth_states SET used_at=now() WHERE state_hash=%s AND browser_hash=%s AND used_at IS NULL AND expires_at>now()"
                " RETURNING connection_id",
                (digest(state), digest(browser)),
            ).fetchone()
            if row and denied:
                connection.execute(
                    "UPDATE connections SET status='failed',last_error='Consent was not given',updated_at=now() WHERE id=%s AND status='pending'",
                    (row["connection_id"],),
                )
                outcome = "declined"
            elif row and code:
                connection.execute("UPDATE oauth_states SET code=%s WHERE state_hash=%s", (code, digest(state)))
                outcome = "pending"
            if row and outcome in ("declined", "pending"):
                owner = connection.execute("SELECT workspace_id,owner_user_id FROM connections WHERE id=%s", (row["connection_id"],)).fetchone()
                if owner:
                    audit(
                        connection,
                        owner["workspace_id"],
                        owner["owner_user_id"],
                        "connection.consent_declined" if outcome == "declined" else "connection.consent_given",
                        {"connection_id": str(row["connection_id"])},
                    )
    log_event(log, "connector.callback", outcome=outcome)
    # A wrong, replayed or expired state changes nothing; the console shows the connection's own status.
    redirect = RedirectResponse(settings.origin + "/operations/?connection=" + outcome, status_code=303)
    if state:
        redirect.delete_cookie(
            CONSENT_COOKIE + digest(state)[:16], path=CONSENT_COOKIE_PATH, secure=settings.cookie_secure, httponly=True, samesite="lax"
        )
    return redirect


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/connections/{connection_id}/disconnect")
def disconnect_connection(workspace_id: UUID, connection_id: UUID, user=Depends(authenticated)):
    connectors_on()
    with database() as connection:
        role = membership(connection, user, workspace_id)
        row = connection.execute(
            "SELECT owner_user_id,status FROM connections WHERE id=%s AND workspace_id=%s FOR UPDATE", (connection_id, workspace_id)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Connection unavailable")
        # The person who connected it, or the workspace owner, may disconnect it.
        if str(row["owner_user_id"]) != str(user["user_id"]) and role != "owner":
            raise HTTPException(403, "Only the person who connected this account or the workspace owner can disconnect it")
        if row["status"] in ("disconnected", "disconnect_requested", "failed"):
            return {"status": row["status"]}
        status = "failed" if row["status"] == "pending" else "disconnect_requested"
        connection.execute("UPDATE connections SET status=%s,updated_at=now() WHERE id=%s", (status, connection_id))
        audit(connection, workspace_id, user["user_id"], "connection.disconnect_requested", {"connection_id": str(connection_id)})
    log_event(log, "connector.disconnect_requested", workspace_id=str(workspace_id))
    return {"status": status}


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/telegram/pairing", status_code=201)
def telegram_pairing(workspace_id: UUID, user=Depends(authenticated)):
    """A one-time code for "/pair CODE" in the bot chat. Pairing only receives notifications."""
    connectors_on()
    code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_LENGTH))
    with database() as connection:
        membership(connection, user, workspace_id, DECIDE_ROLES)
        connection.execute(
            "INSERT INTO telegram_pairings(code_hash,workspace_id,user_id,expires_at) VALUES(%s,%s,%s,now()+make_interval(mins=>%s))",
            (hashlib.sha256(code.encode()).hexdigest(), workspace_id, user["user_id"], settings.telegram_pairing_minutes),
        )
        audit(connection, workspace_id, user["user_id"], "telegram.pairing_started", {})
    return {"code": code, "bot": settings.telegram_bot_username or None, "expiresInMinutes": settings.telegram_pairing_minutes}


@app.delete(settings.api_prefix + "/workspaces/{workspace_id}/telegram/chats/{chat_id}")
def telegram_unpair(workspace_id: UUID, chat_id: UUID, user=Depends(authenticated)):
    connectors_on()
    with database() as connection:
        role = membership(connection, user, workspace_id)
        row = connection.execute(
            "SELECT user_id FROM telegram_chats WHERE id=%s AND workspace_id=%s AND removed_at IS NULL", (chat_id, workspace_id)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Chat unavailable")
        if str(row["user_id"]) != str(user["user_id"]) and role != "owner":
            raise HTTPException(403, "Only the person who paired this chat or the workspace owner can remove it")
        connection.execute("UPDATE telegram_chats SET removed_at=now() WHERE id=%s", (chat_id,))
        audit(connection, workspace_id, user["user_id"], "telegram.chat_removed", {"chat_id": str(chat_id)})
    return {"removed": True}


# ---------------------------------------------------------------------------
# Phase 7: assistant feedback, schedules, health, diagnostics and metrics.
# ---------------------------------------------------------------------------


def record_feedback(audience: str, data: AssistantFeedback, caller: str) -> dict:
    with database() as connection:
        # Bounded like questions: feedback cannot be used to fill the table.
        if not assistant_allowed(connection, "feedback|" + caller):
            raise HTTPException(429, "Too many replies; try again in a minute")
        connection.execute(
            "INSERT INTO assistant_feedback(audience,knowledge_version,helpful,grounded) VALUES(%s,%s,%s,%s)",
            (audience, data.knowledge_version, data.helpful, data.grounded),
        )
    return {"recorded": True}


@app.post(settings.api_prefix + "/assistant/feedback", status_code=201)
def feedback_public(data: AssistantFeedback, request: Request):
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(403, "Request origin invalid")
    return record_feedback("public", data, "host|" + (request.client.host if request.client else "unknown"))


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/assistant/feedback", status_code=201)
def feedback_signed_in(workspace_id: UUID, data: AssistantFeedback, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
    return record_feedback("admin" if user["is_admin"] else "signed_in", data, "user|" + str(user["user_id"]))


def database_now(connection):
    row = connection.execute("SELECT now() AS now").fetchone()
    if row is None:
        raise RuntimeError("Database clock unavailable")
    return row["now"]


def schedule_rule(data: ScheduleInput, anchor) -> Rule:
    if data.cadence == "interval" and (data.interval_minutes or 0) < settings.schedule_min_interval_minutes:
        raise HTTPException(422, f"Run at most every {settings.schedule_min_interval_minutes} minutes")
    if data.cadence != "interval" and data.at_time is None:
        raise HTTPException(422, "A daily or weekly schedule needs a time of day")
    if data.cadence == "weekly" and data.weekday is None:
        raise HTTPException(422, "A weekly schedule needs a weekday")
    try:
        return Rule(
            data.cadence,
            data.timezone,
            interval_minutes=data.interval_minutes if data.cadence == "interval" else None,
            at=data.at_time.replace(second=0, microsecond=0) if data.at_time and data.cadence != "interval" else None,
            weekday=data.weekday if data.cadence == "weekly" else None,
            anchor=anchor if data.cadence == "interval" else None,
        )
    except (ValueError, KeyError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Unknown time zone or incomplete schedule") from None


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/schedules")
def schedules(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return connection.execute(
            "SELECT id,name,template,cadence,interval_minutes,at_time,weekday,timezone,missed_policy,paused,next_run_at,last_run_at,created_at,updated_at FROM schedules WHERE workspace_id=%s AND deleted_at IS NULL ORDER BY created_at",
            (workspace_id,),
        ).fetchall()


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/schedules", status_code=201)
def create_schedule(workspace_id: UUID, data: ScheduleInput, user=Depends(authenticated)):
    if len(data.template.request) > settings.max_request_chars:
        raise HTTPException(422, "Bounded request required")
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(workspace_id),))
        now = database_now(connection)
        rule = schedule_rule(data, now)
        require_shared_evidence(connection, workspace_id, set(data.template.document_ids))
        active = connection.execute("SELECT count(*) AS n FROM schedules WHERE workspace_id=%s AND deleted_at IS NULL", (workspace_id,)).fetchone()
        if active and active["n"] >= settings.schedules_per_workspace:
            raise HTTPException(429, f"A workspace holds at most {settings.schedules_per_workspace} schedules")
        created = connection.execute(
            "INSERT INTO schedules(id,workspace_id,owner_id,name,template,cadence,interval_minutes,at_time,weekday,timezone,anchor,missed_policy,next_run_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING "
            "id,name,template,cadence,interval_minutes,at_time,weekday,timezone,missed_policy,paused,next_run_at,last_run_at,created_at,updated_at",
            (
                uuid4(),
                workspace_id,
                user["user_id"],
                data.name,
                Jsonb(data.template.model_dump(mode="json")),
                rule.cadence,
                rule.interval_minutes,
                rule.at,
                rule.weekday,
                rule.zone,
                now,
                data.missed_policy,
                next_after(rule, now),
            ),
        ).fetchone()
        if created is None:
            raise RuntimeError("Schedule insert returned nothing")
        audit(connection, workspace_id, user["user_id"], "schedule.created", {"schedule_id": str(created["id"]), "cadence": rule.cadence})
        return created


def schedule_for(connection, workspace_id, schedule_id):
    row = connection.execute(
        "SELECT * FROM schedules WHERE id=%s AND workspace_id=%s AND deleted_at IS NULL FOR UPDATE", (schedule_id, workspace_id)
    ).fetchone()
    if not row:
        raise HTTPException(404, "Schedule unavailable")
    return row


@app.patch(settings.api_prefix + "/workspaces/{workspace_id}/schedules/{schedule_id}")
def change_schedule(workspace_id: UUID, schedule_id: UUID, data: ScheduleChange, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        row = schedule_for(connection, workspace_id, schedule_id)
        now = database_now(connection)
        # Resuming starts from now: runs that fell inside the pause are not made up.
        next_run = row["next_run_at"] if data.paused else next_after(scheduler.rule_for(row), now)
        changed = connection.execute(
            "UPDATE schedules SET paused=%s,next_run_at=%s,updated_at=now() WHERE id=%s RETURNING "
            "id,name,template,cadence,interval_minutes,at_time,weekday,timezone,missed_policy,paused,next_run_at,last_run_at,created_at,updated_at",
            (data.paused, next_run, schedule_id),
        ).fetchone()
        audit(connection, workspace_id, user["user_id"], "schedule.paused" if data.paused else "schedule.resumed", {"schedule_id": str(schedule_id)})
        return changed


@app.delete(settings.api_prefix + "/workspaces/{workspace_id}/schedules/{schedule_id}", status_code=204)
def delete_schedule(workspace_id: UUID, schedule_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id, EDIT_ROLES)
        schedule_for(connection, workspace_id, schedule_id)
        connection.execute("UPDATE schedules SET deleted_at=now(),paused=true,updated_at=now() WHERE id=%s", (schedule_id,))
        audit(connection, workspace_id, user["user_id"], "schedule.deleted", {"schedule_id": str(schedule_id)})
    return Response(status_code=204)


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/health")
def workspace_health(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        membership(connection, user, workspace_id)
        return ops.workspace_health(connection, settings, workspace_id)


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/export")
def workspace_export(workspace_id: UUID, user=Depends(authenticated)):
    """Phase 8 (E8): the owner's export of the workspace's business records (two-step sign-in)."""
    require_mfa_for_management(user)
    refused = False
    if not exports.EXPORT_SLOT.acquire(blocking=False):
        raise HTTPException(429, "Another export is running; try again in a minute")
    try:
        with database() as connection:
            # One consistent, read-only snapshot for every section (set before the first statement).
            connection.isolation_level = IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            membership(connection, user, workspace_id, MANAGE_ROLES)
            try:
                body = exports.workspace_export(connection, workspace_id, settings.export_max_bytes)
            except exports.ExportTooLarge:
                refused = True
    finally:
        exports.EXPORT_SLOT.release()
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        if refused:
            audit(connection, workspace_id, user["user_id"], "workspace.export_refused", {"reason": "too_large"})
        else:
            audit(connection, workspace_id, user["user_id"], "workspace.exported", {"bytes": len(body)})
    if refused:
        raise HTTPException(413, "The workspace is larger than the export limit; ask the operator for a database export")
    return Response(
        body,
        media_type="application/json",
        headers={"content-disposition": f'attachment; filename="praxisforge-workspace-{workspace_id}.json"', "cache-control": "no-store"},
    )


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/health/export")
def diagnostic_export(workspace_id: UUID, user=Depends(authenticated)):
    schema = schema_status()
    knowledge_version = assistant.with_registry(settings.assistant_knowledge_file, settings.connectors_file).version
    with database() as connection:
        membership(connection, user, workspace_id, MANAGE_ROLES)
        exported = ops.diagnostics(connection, settings, workspace_id, schema, knowledge_version)
        audit(connection, workspace_id, user["user_id"], "diagnostics.exported", {})
    return JSONResponse(
        json.loads(json.dumps(exported, default=str)),
        headers={"content-disposition": f'attachment; filename="praxisforge-diagnostics-{workspace_id}.json"', "cache-control": "no-store"},
    )


@app.get(settings.api_prefix + "/metrics")
def metrics(user=Depends(authenticated)):
    """Platform metrics for the administrator (D6). Counts and states only."""
    if not settings.metrics_enabled:
        raise HTTPException(404, "Not found")
    if not user["is_admin"]:
        raise HTTPException(403, "Only the platform administrator can read platform metrics")
    with system_database() as connection:
        text = ops.metrics_text(connection, settings)
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4", headers={"cache-control": "no-store"})


# ---------------------------------------------------------------------------
# Phase 9: versioned workflow-role prompts ("skills") and the promotion gate.
# ---------------------------------------------------------------------------


def skill_admin(user) -> None:
    """Skills are platform-wide: only the platform administrator, with two-step sign-in, manages them."""
    if not user["is_admin"]:
        raise HTTPException(403, "Only the platform administrator manages skills")
    if not user["mfa_enabled_at"]:
        raise HTTPException(403, "Turn on two-step sign-in before managing skills")


def skill_call(work):
    """Every skills request first seeds version 1 of each role (idempotent), so a role never lacks an approved version."""
    try:
        with system_database() as connection:
            skills.seed(connection, settings.prompts_file)
            return work(connection)
    except skills.SkillRefused as refused:
        raise HTTPException(refused.status, str(refused)) from None


@app.get(settings.api_prefix + "/skills")
def skill_versions(user=Depends(authenticated)):
    skill_admin(user)

    def listed(connection):
        return {
            "evaluationSet": settings.skill_eval_set_sha256 or None,
            "evaluationSetCases": settings.skill_eval_set_cases,
            "promotionFloor": settings.skill_promotion_floor,
            "versions": connection.execute(
                # evaluation: the full run on the configured set (the gate's input), else that set, else the newest one.
                "SELECT v.id,v.role,v.version,v.digest,v.body,v.parent_id,v.state,v.created_at,v.tested_at,v.approved_at,v.retired_at,"
                "(SELECT jsonb_build_object('set',e.set_name,'set_sha256',e.set_sha256,'cases',e.cases,'repeats',e.repeats,"
                "'score',e.score::float,'run_at',e.run_at) FROM skill_evaluations e WHERE e.skill_id=v.id "
                "ORDER BY (e.set_sha256=%s AND e.cases=%s) DESC, (e.set_sha256=%s) DESC, e.recorded_at DESC LIMIT 1) AS evaluation "
                "FROM skill_versions v ORDER BY v.role,v.version DESC",
                (settings.skill_eval_set_sha256, settings.skill_eval_set_cases, settings.skill_eval_set_sha256),
            ).fetchall(),
        }

    return skill_call(listed)


@app.post(settings.api_prefix + "/skills", status_code=201)
def create_skill(data: SkillCandidate, user=Depends(authenticated)):
    skill_admin(user)
    return skill_call(lambda connection: skills.create(connection, data.role, data.body, user["user_id"], settings.skill_contracts_file))


@app.post(settings.api_prefix + "/skills/{skill_id}/promote")
def promote_skill(skill_id: UUID, data: SkillPromotion, user=Depends(authenticated)):
    skill_admin(user)
    return skill_call(lambda connection: skills.promote(connection, skill_id, data.digest, user["user_id"], settings))


@app.post(settings.api_prefix + "/skills/{skill_id}/reject")
def reject_skill(skill_id: UUID, data: SkillRejection, user=Depends(authenticated)):
    skill_admin(user)
    skill_call(lambda connection: skills.reject(connection, skill_id, user["user_id"], data.note))
    return {"rejected": str(skill_id)}


@app.post(settings.api_prefix + "/skills/rollback")
def rollback_skill(data: SkillRollback, user=Depends(authenticated)):
    skill_admin(user)
    return skill_call(lambda connection: skills.rollback(connection, data.role, user["user_id"]))


@app.post(settings.api_prefix + "/skills/{skill_id}/evaluation")
def record_skill_evaluation(skill_id: UUID, data: SkillEvaluation, user=Depends(authenticated)):
    """Record an evaluation-runner result for the exact version it ran (digest-bound)."""
    skill_admin(user)

    def recorded(connection):
        row = connection.execute("SELECT digest FROM skill_versions WHERE id=%s", (skill_id,)).fetchone()
        if not row:
            raise skills.SkillRefused("Skill version unavailable", 404)
        if row["digest"] != data.digest:
            raise skills.SkillRefused("The evaluation was run on a different version")
        record = data.model_dump(mode="json", exclude={"digest"})
        skills.record_evaluation(connection, skill_id, record, user["user_id"], settings)
        return {"id": str(skill_id), "score": data.score, "set_sha256": data.set_sha256}

    return skill_call(recorded)


@app.post(settings.api_prefix + "/workspaces/{workspace_id}/evaluation-tasks", status_code=202)
def create_evaluation_task(workspace_id: UUID, data: EvaluationTaskInput, request: Request, user=Depends(authenticated)):
    """Evaluation stack only (SKILL_EVALUATION_ENABLED): a workflow pinned to candidate skill versions."""
    if not settings.skill_evaluation_enabled:
        raise HTTPException(404, "Not found")
    skill_admin(user)
    override = {role: str(skill_id) for role, skill_id in data.skill_override.items()}
    return queue_task(workspace_id, data.model_dump(mode="json", exclude={"skill_override"}), request, user, override)


# Phase 9 (F5): permission-aware relationships (client -> tasks -> commitments -> documents), read through the
# runtime role, so row policies and document role restrictions apply exactly as in the rest of the console.
def valid_uuids(values) -> set[str]:
    """Only well-formed ids (stored JSON may hold anything), so the primary-key index can be used."""
    found = set()
    for value in values:
        try:
            found.add(str(UUID(str(value))))
        except ValueError:
            continue
    return found


@app.get(settings.api_prefix + "/workspaces/{workspace_id}/relationships")
def relationships(workspace_id: UUID, user=Depends(authenticated)):
    with database() as connection:
        role = membership(connection, user, workspace_id)
        tasks_found = connection.execute(
            "SELECT id,status,request->>'client' AS client,request->'document_ids' AS document_ids,created_at FROM tasks "
            "WHERE workspace_id=%s ORDER BY created_at DESC LIMIT %s",
            (workspace_id, settings.history_limit),
        ).fetchall()
        task_ids = [row["id"] for row in tasks_found]
        commitments_found = connection.execute(
            "SELECT id,task_id,description,source_ids,created_at FROM commitments WHERE workspace_id=%s AND task_id = ANY(%s) ORDER BY created_at",
            (workspace_id, task_ids),
        ).fetchall()
        # Only the documents these tasks and commitments name (bounded by the task limit). A version the
        # task used stays listed even if a newer version replaced it: that is what the task read.
        referenced = {str(document) for row in tasks_found for document in (row["document_ids"] or [])}
        referenced |= {str(source) for row in commitments_found for source in row["source_ids"]}
        documents_found = connection.execute(
            "SELECT id,title,created_at FROM documents WHERE workspace_id=%s AND id = ANY(%s::uuid[]) AND deleted_at IS NULL AND %s = ANY(allowed_roles)",
            (workspace_id, sorted(valid_uuids(referenced)), role),
        ).fetchall()
    visible = {str(row["id"]): {"title": row["title"], "createdAt": row["created_at"]} for row in documents_found}
    by_task: dict[str, list] = {}
    for row in commitments_found:
        by_task.setdefault(str(row["task_id"]), []).append(
            {
                "id": row["id"],
                "description": row["description"],
                "createdAt": row["created_at"],
                "sourceIds": [source for source in row["source_ids"] if source in visible],
            }
        )
    clients: dict[str, list] = {}
    for row in tasks_found:
        clients.setdefault(row["client"] or "Unnamed client", []).append(
            {
                "id": row["id"],
                "status": row["status"],
                "createdAt": row["created_at"],
                "documentIds": [document for document in (row["document_ids"] or []) if document in visible],
                "commitments": by_task.get(str(row["id"]), []),
            }
        )
    return {
        "clients": [{"name": name, "tasks": items} for name, items in sorted(clients.items(), key=lambda item: item[0].casefold())],
        "documents": visible,
        "limit": settings.history_limit,
    }
