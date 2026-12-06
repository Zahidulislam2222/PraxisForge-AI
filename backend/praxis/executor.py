"""Phase 5 action executor: the only process that contacts a provider.

It runs in its own container with its own database login (told apart by the database through its
privilege on action_executions) and the only connector credential. One unit of work at a time:

1. recover: an action left in `executing` past its lease (the executor stopped mid-submission)
   becomes outcome_unknown, never a blind resend;
2. claim: an approved action is rechecked (expiry, policy version, digest, connection, the
   requester's and approver's roles) and its idempotency key is reserved in the same transaction
   that moves it to executing, before any provider call;
3. send: exactly the approved canonical manifest, to a pinned allowlisted address;
4. reconcile: outcome_unknown asks the provider what happened to the key; when the provider cannot
   answer after the configured attempts the action goes to a person (referred);
5. verify: accepted becomes verified only when the provider confirms the same digest; after the
   configured attempts without confirmation it stays accepted and is no longer checked.

Every provider call has a total deadline (not only per-read timeouts) and a bounded answer size;
an answer that cannot be read is treated as no answer, never as a crash.
"""

from __future__ import annotations

import json
import logging
import signal
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row

from . import actions, connectors, egress, watchdog
from .contracts import DECIDE_ROLES, EDIT_ROLES
from .observability import configure, log_event
from .settings import ExecutorSettings, get_executor_settings

log = logging.getLogger("praxis.executor")
SEND_PATH = "/v1/actions"
RECORD_PATH = "/v1/records"
# Provider answers that settle the outcome: the provider refused, nothing was done.
DEFINITE_REFUSALS = frozenset(range(400, 500)) - {408, 425, 429}
# A provider status answer is a small JSON object; anything larger is not an answer.
MAX_ANSWER_BYTES = 65536


def _nfc(value: Any) -> Any:
    """Fields compared after Unicode normalization (a provider may store either form of an accent)."""
    if isinstance(value, dict):
        return {key: unicodedata.normalize("NFC", item) if isinstance(item, str) else item for key, item in value.items()}
    return value


def parsed(body: bytes) -> dict[str, Any]:
    """The provider's JSON object, or {} for anything else (not JSON, not an object)."""
    try:
        value = json.loads(body)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


@contextmanager
def executor_database(settings: ExecutorSettings) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    options = f"-c statement_timeout={settings.db_statement_timeout_ms} -c lock_timeout={settings.db_lock_timeout_ms} -c app.scope=system"
    with psycopg.connect(
        settings.executor_database_url.get_secret_value(),
        row_factory=dict_row,
        options=options,
        connect_timeout=settings.db_connect_timeout_seconds,
    ) as connection:
        yield connection


class Executor:
    def __init__(
        self,
        settings: ExecutorSettings,
        client: httpx.Client,
        policies: dict[str, Any] | None = None,
        resolve: egress.Resolver = egress.system_resolver,
        accounts: connectors.Connectors | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.policies = policies if policies is not None else actions.load_policies(settings.action_policies_file)
        self.resolve = resolve
        # Phase 6 account connections (Gmail, Drive) and Telegram; None when connectors are off.
        self.accounts = accounts
        registry = json.loads(settings.connectors_file.read_text(encoding="utf-8"))
        self.scopes = connectors.required_scopes(registry) if accounts else {}
        # C9: connections whose effect is verified by reading the changed record back.
        self.read_back = {name for name, entry in registry["connectors"].items() if entry.get("verify") == "record"}

    # -- database steps -------------------------------------------------------------------------

    def _move(self, connection, action_id, state: str, reason: str | None = None) -> None:
        # The reason describes this move only (NULL when there is none), never an older one.
        connection.execute("UPDATE actions SET state=%s,reason=%s WHERE id=%s", (state, reason, action_id))

    def recover(self) -> str | None:
        with executor_database(self.settings) as connection:
            row = connection.execute(
                """SELECT a.id FROM actions a JOIN action_executions e ON e.action_id=a.id
                   WHERE a.state='executing' AND e.lease_until<now() ORDER BY e.lease_until LIMIT 1
                   FOR UPDATE OF a,e SKIP LOCKED"""
            ).fetchone()
            if not row:
                return None
            self._move(connection, row["id"], "outcome_unknown", "The executor stopped during submission; asking the provider")
            # The provider may still be working on it: ask after the reconcile interval, not at once.
            connection.execute(
                "UPDATE action_executions SET next_check_at=now()+make_interval(secs=>%s),updated_at=now() WHERE action_id=%s",
                (self.settings.executor_reconcile_seconds, row["id"]),
            )
        log_event(log, "executor.recovered", action_id=str(row["id"]))
        return "recovered"

    def _still_allowed(self, connection, action: dict[str, Any]) -> str | None:
        """Why this approved action may not run now, or None. Checked immediately before sending."""
        manifest = action["manifest"]
        if action["expires_at"] <= connection.execute("SELECT now() AS now").fetchone()["now"]:
            return "expired"
        if actions.digest(manifest) != action["manifest_digest"] or action["approved_digest"] != action["manifest_digest"]:
            return "The manifest does not match its approval"
        if not actions.policy_current(self.policies, manifest):
            return "The policy changed after approval"
        account = actions.account_connection(action["connection"])
        if account:
            refusal = self._account_refusal(connection, action, *account)
            if refusal:
                return refusal
        elif action["connection"] not in self.settings.executor_connections:
            return "The connection is no longer active"
        roles = {
            str(row["user_id"]): row["role"]
            for row in connection.execute(
                "SELECT user_id,role FROM members WHERE workspace_id=%s AND user_id IN (%s,%s)",
                (action["workspace_id"], action["proposed_by"], action["approved_by"]),
            ).fetchall()
        }
        if roles.get(str(action["proposed_by"])) not in EDIT_ROLES or roles.get(str(action["approved_by"])) not in DECIDE_ROLES:
            return "The requester or approver no longer holds their role"
        return None

    def _account_refusal(self, connection, action: dict[str, Any], kind: str, connection_id: str) -> str | None:
        """An account connection may send only while active, in the action's own workspace, and
        only to the owner-controlled destinations configured here (checked again after approval)."""
        if self.accounts is None:
            return "Account connections are switched off"
        row = connection.execute(
            """SELECT c.workspace_id,c.kind,c.status,EXISTS(SELECT 1 FROM members m WHERE m.workspace_id=c.workspace_id
               AND m.user_id=c.owner_user_id AND m.role IN ('owner','approver')) AS owner_member FROM connections c WHERE c.id=%s""",
            (connection_id,),
        ).fetchone()
        if not row or row["kind"] != kind or str(row["workspace_id"]) != str(action["workspace_id"]):
            return "The connection does not belong to this workspace"
        if row["status"] != "active":
            return "The connection is not active (" + row["status"] + ")"
        if not row["owner_member"]:
            return "The person who connected this account is no longer an owner or approver of the workspace"
        manifest = action["manifest"]
        if kind == "gmail":
            allowed = {address.lower() for address in self.settings.gmail_allowed_recipients}
            if str(manifest.get("recipient", "")).lower() not in allowed:
                return "The recipient is not on the owner-controlled allowlist"
        if kind == "drive" and manifest.get("resource") != "drive:folder/" + self.settings.drive_folder_id:
            return "Files may be uploaded only to the configured test folder"
        return None

    def claim(self) -> dict[str, Any] | None:
        with executor_database(self.settings) as connection:
            action = connection.execute(
                "SELECT * FROM actions WHERE state='approved' ORDER BY state_changed_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ).fetchone()
            if not action:
                return None
            refusal = self._still_allowed(connection, action)
            if refusal == "expired":
                self._move(connection, action["id"], "expired", "The approval expired before execution")
                return {"id": action["id"], "outcome": "expired"}
            if refusal:
                self._move(connection, action["id"], "failed", refusal)
                return {"id": action["id"], "outcome": "failed"}
            key = "act-" + str(action["id"])
            # The reservation commits with the move to executing, before the provider is contacted.
            connection.execute(
                """INSERT INTO action_executions(action_id,idempotency_key,lease_owner,lease_until)
                   VALUES(%s,%s,%s,now()+make_interval(secs=>%s))""",
                (action["id"], key, self.settings.executor_id, self.settings.executor_lease_seconds),
            )
            self._move(connection, action["id"], "executing")
        return {**action, "idempotency_key": key, "outcome": "claimed"}

    def _record(self, action_id, state: str, reason: str | None = None, reference: str | None = None, digest: str | None = None) -> None:
        with executor_database(self.settings) as connection:
            current = connection.execute("SELECT state FROM actions WHERE id=%s FOR UPDATE", (action_id,)).fetchone()
            if current and current["state"] != state:
                self._move(connection, action_id, state, reason)
            connection.execute(
                """UPDATE action_executions SET provider_reference=COALESCE(%s,provider_reference),
                   provider_digest=COALESCE(%s,provider_digest),last_error=%s,
                   next_check_at=now()+make_interval(secs=>%s),updated_at=now() WHERE action_id=%s""",
                (reference, digest, reason if state in {"outcome_unknown", "failed"} else None, self.settings.executor_reconcile_seconds, action_id),
            )

    # -- provider calls -------------------------------------------------------------------------

    def _request(self, method: str, connection_name: str, path: str, **kwargs: Any) -> tuple[int, bytes]:
        """(status, body) from the simulator connection within one total deadline (egress.call)."""
        headers = {"authorization": "Bearer " + self.settings.connector_token.get_secret_value(), **kwargs.pop("headers", {})}
        return egress.call(
            self.client,
            method,
            self.settings.executor_connections[connection_name],
            path,
            allowlist=self.settings.executor_connections,
            private_hosts=self.settings.executor_private_hosts,
            resolve=self.resolve,
            limit_seconds=self.settings.executor_provider_timeout_seconds,
            max_bytes=MAX_ANSWER_BYTES,
            headers=headers,
            **kwargs,
        )

    def send(self, job: dict[str, Any]) -> str:
        account = actions.account_connection(job["connection"])
        if account:
            return self._send_account(job, *account)
        action_id, manifest = job["id"], job["manifest"]
        body = actions.canonical(manifest)
        try:
            status, answer_body = self._request(
                "POST",
                job["connection"],
                SEND_PATH,
                content=body,
                headers={"idempotency-key": job["idempotency_key"], "content-type": "application/json"},
            )
        except egress.EgressRefused as refused:
            # Refused before any connection: nothing left this process.
            self._record(action_id, "failed", "Destination refused: " + str(refused))
            return "failed"
        except httpx.HTTPError as problem:
            self._record(action_id, "outcome_unknown", "No provider answer (" + type(problem).__name__ + "); asking the provider")
            return "outcome_unknown"
        return self._settle(action_id, job["manifest_digest"], status, answer_body)

    def _send_account(self, job: dict[str, Any], kind: str, connection_id: str) -> str:
        if self.accounts is None:  # _still_allowed refused the claim otherwise
            raise RuntimeError("Account connectors are not configured")
        action_id = job["id"]
        try:
            # Its own step: if Google's token service fails here, nothing was sent.
            self.accounts.access_token(connection_id)
        except connectors.TokenError as problem:
            self._record(action_id, "failed", str(problem))
            return "failed"
        except (httpx.HTTPError, egress.EgressRefused) as problem:
            self._record(action_id, "failed", "Google's token service did not answer before sending (" + type(problem).__name__ + "); nothing was sent")
            return "failed"
        try:
            status, reference = self.accounts.send(kind, connection_id, job)
        except connectors.TokenError as problem:
            # Nothing was sent: the token could not be used before the request.
            self._record(action_id, "failed", str(problem))
            return "failed"
        except egress.EgressRefused as refused:
            self._record(action_id, "failed", "Destination refused: " + str(refused))
            return "failed"
        except httpx.HTTPError as problem:
            self._record(action_id, "outcome_unknown", "No provider answer (" + type(problem).__name__ + "); searching for the action key")
            return "outcome_unknown"
        if status in DEFINITE_REFUSALS:
            self._record(action_id, "failed", f"The provider refused the request ({status})")
            return "failed"
        if status != 200 or not reference:
            self._record(action_id, "outcome_unknown", f"Provider answer {status}; searching for the action key")
            return "outcome_unknown"
        self._record(action_id, "accepted", reference=str(reference)[:200], digest=job["manifest_digest"])
        return self.verify_one(action_id) or "accepted"

    def _account_status(self, row: dict[str, Any]) -> connectors.Found | None:
        """What the provider shows for the action key (raises when it cannot be asked)."""
        if self.accounts is None:
            raise RuntimeError("Account connectors are not configured")
        kind, connection_id = actions.account_connection(row["connection"]) or ("", "")
        return self.accounts.find(kind, connection_id, row["idempotency_key"], row.get("provider_reference"), row.get("manifest"))

    def _settle(self, action_id, manifest_digest: str, status: int, body: bytes) -> str:
        if status in DEFINITE_REFUSALS:
            self._record(action_id, "failed", f"Provider refused the request ({status})")
            return "failed"
        if status != 200:
            # 3xx (never followed), 408, 425, 429 and 5xx: the provider may have acted.
            self._record(action_id, "outcome_unknown", f"Provider answer {status}; asking the provider")
            return "outcome_unknown"
        answer = parsed(body)
        if answer.get("status") != "accepted" or answer.get("digest") != manifest_digest:
            self._record(action_id, "outcome_unknown", "Provider answer did not confirm this manifest; asking the provider")
            return "outcome_unknown"
        self._record(action_id, "accepted", reference=str(answer.get("reference", ""))[:200], digest=manifest_digest)
        return self.verify_one(action_id) or "accepted"

    def _status(self, row: dict[str, Any]) -> tuple[int, bytes]:
        return self._request("GET", row["connection"], SEND_PATH + "/" + row["idempotency_key"])

    def reconcile(self) -> str | None:
        with executor_database(self.settings) as connection:
            row = connection.execute(
                """SELECT a.id,a.connection,a.manifest,a.manifest_digest,e.idempotency_key,e.reconcile_attempts
                   FROM actions a JOIN action_executions e ON e.action_id=a.id
                   WHERE a.state='outcome_unknown' AND e.next_check_at<=now() ORDER BY e.next_check_at LIMIT 1
                   FOR UPDATE OF a,e SKIP LOCKED"""
            ).fetchone()
            if not row:
                return None
            # The next check is scheduled with the claim, so a crash during the call cannot make it run at once.
            connection.execute(
                """UPDATE action_executions SET reconcile_attempts=reconcile_attempts+1,lease_owner=%s,
                   next_check_at=now()+make_interval(secs=>%s),updated_at=now() WHERE action_id=%s""",
                (self.settings.executor_id, self.settings.executor_reconcile_seconds, row["id"]),
            )
        if actions.account_connection(row["connection"]):
            return self._reconcile_account(row)
        try:
            status, body = self._status(row)
        except (httpx.HTTPError, egress.EgressRefused) as problem:
            return self._unanswered(row, "No status answer (" + type(problem).__name__ + ")")
        if status == 404:
            self._record(row["id"], "failed", "The provider has no record of this key; nothing was sent")
            return "failed"
        if status == 200:
            answer = parsed(body)
            if answer.get("digest") == row["manifest_digest"]:
                self._record(row["id"], "accepted", reference=str(answer.get("reference", ""))[:200], digest=row["manifest_digest"])
                return self.verify_one(row["id"]) or "accepted"
            return self._unanswered(row, "The provider did not confirm this content for the key")
        return self._unanswered(row, f"Status answer {status}")

    def _reconcile_account(self, row: dict[str, Any]) -> str:
        """Search for the key. Not found is never proof that nothing was sent (search may lag):
        after the configured attempts a person decides, and nothing is ever sent twice."""
        if self.accounts is None:
            return self._unanswered(row, "Account connections are switched off")
        try:
            found = self._account_status(row)
        except (httpx.HTTPError, egress.EgressRefused, connectors.TokenError) as problem:
            return self._unanswered(row, "The provider could not be searched (" + type(problem).__name__ + ")")
        if found is None:
            return self._unanswered(row, "The provider shows nothing for this action key yet")
        if found.digest == row["manifest_digest"]:
            self._record(row["id"], "accepted", reference=found.reference[:200], digest=row["manifest_digest"])
            return self.verify_one(row["id"]) or "accepted"
        self._record(row["id"], "referred", "The provider holds different content under this action key; a person must check it")
        return "referred"

    def _unanswered(self, row: dict[str, Any], reason: str) -> str:
        if row["reconcile_attempts"] + 1 >= self.settings.executor_reconcile_attempts:
            self._record(row["id"], "referred", reason + "; a person must confirm what happened")
            return "referred"
        self._record(row["id"], "outcome_unknown", reason)
        return "outcome_unknown"

    VERIFY_QUERY = """SELECT a.id,a.connection,a.manifest,a.manifest_digest,e.idempotency_key,e.verify_attempts,e.provider_reference FROM actions a
        JOIN action_executions e ON e.action_id=a.id WHERE a.state='accepted' AND {}
        -- An outcome a person recorded (referred -> accepted) is theirs: the executor does not re-check it.
        AND NOT EXISTS (SELECT 1 FROM action_events v WHERE v.action_id=a.id AND v.from_state='referred')
        ORDER BY e.next_check_at LIMIT 1 FOR UPDATE OF a,e SKIP LOCKED"""

    def verify_one(self, action_id=None) -> str | None:
        """accepted -> verified once the provider confirms the same digest for the key; bounded attempts."""
        with executor_database(self.settings) as connection:
            if action_id is None:
                row = connection.execute(self.VERIFY_QUERY.format("e.next_check_at<=now()")).fetchone()
            else:
                row = connection.execute(self.VERIFY_QUERY.format("a.id=%s"), (action_id,)).fetchone()
            if not row:
                return None
            connection.execute(
                """UPDATE action_executions SET verify_attempts=verify_attempts+1,
                   next_check_at=now()+make_interval(secs=>%s),updated_at=now() WHERE action_id=%s""",
                (self.settings.executor_reconcile_seconds, row["id"]),
            )
        status, body = 0, b""
        if actions.account_connection(row["connection"]):
            outcome = self._verify_account(row)
            if outcome:
                return outcome
            confirmed = False
        else:
            try:
                status, body = self._status(row)
                confirmed = status == 200 and parsed(body).get("digest") == row["manifest_digest"]
                if confirmed and row["connection"] in self.read_back:
                    applied = self._record_applied(row)
                    if applied is False:
                        self._record(row["id"], "referred", "The record does not show the approved change; a person must check it")
                        return "referred"
                    confirmed = applied is True
            except (httpx.HTTPError, egress.EgressRefused):
                confirmed = False
        if confirmed:
            self._record(row["id"], "verified")
            return "verified"
        if status == 200 and parsed(body).get("digest") not in (None, row["manifest_digest"]):
            # The key carries other content at the provider: never settle that automatically.
            self._record(row["id"], "referred", "The provider reports different content for this key; a person must check it")
            return "referred"
        if row["verify_attempts"] + 1 >= self.settings.executor_reconcile_attempts:
            # The provider took it but never confirmed: stays accepted, with no further automatic checks.
            with executor_database(self.settings) as connection:
                connection.execute(
                    """UPDATE action_executions SET next_check_at=NULL,
                       last_error='The provider accepted it but did not confirm it; no further checks',updated_at=now()
                       WHERE action_id=%s""",
                    (row["id"],),
                )
            return "unconfirmed"
        return "accepted"

    def _record_applied(self, row: dict[str, Any]) -> bool | None:
        """Read the changed record back. True: the record's history shows this key with exactly the
        approved fields. False: it shows this key with other fields. None: not readable yet."""
        manifest = row["manifest"]
        resource = str(manifest.get("resource", ""))
        if not resource.startswith("crm:") or "/" not in resource:
            return False
        kind, record_id = resource[len("crm:") :].split("/", 1)
        status, body = self._request("GET", row["connection"], f"{RECORD_PATH}/{kind}/{record_id}")
        if status != 200:
            return None
        entry = next((item for item in parsed(body).get("history", []) if isinstance(item, dict) and item.get("key") == row["idempotency_key"]), None)
        if entry is None:
            return None
        return _nfc(entry.get("fields")) == _nfc(manifest.get("fields"))

    def _verify_account(self, row: dict[str, Any]) -> str | None:
        """verified when the provider holds the same digest under the key (Drive: and the file
        reads back as the approved content); referred when it holds different content."""
        if self.accounts is None:
            return None
        try:
            found = self._account_status(row)
            if found is None:
                return None
            if found.digest != row["manifest_digest"]:
                self._record(row["id"], "referred", "The provider reports different content for this key; a person must check it")
                return "referred"
            kind, connection_id = actions.account_connection(row["connection"]) or ("", "")
            if kind == "drive":
                with executor_database(self.settings) as connection:
                    action = connection.execute("SELECT manifest FROM actions WHERE id=%s", (row["id"],)).fetchone()
                if not action or not self.accounts.content_matches(connection_id, found.reference, action["manifest"]):
                    return None
        except (httpx.HTTPError, egress.EgressRefused, connectors.TokenError):
            return None
        self._record(row["id"], "verified")
        return "verified"

    def housekeeping(self) -> str | None:
        """Phase 6 connector work, after action work: consent, disconnects, reading, Telegram."""
        if self.accounts is None:
            return None
        for step in (
            lambda: ("consents_expired" if self.accounts.expire_pending() else None) if self.accounts else None,
            lambda: self.accounts.redeem_one(self.scopes) if self.accounts else None,
            lambda: self.accounts.disconnect_one() if self.accounts else None,
            lambda: self.accounts.notify_one() if self.accounts else None,
            lambda: self.accounts.sync_one() if self.accounts else None,
        ):
            outcome = step()
            if outcome:
                return outcome
        return None

    # -- loop -----------------------------------------------------------------------------------

    def beat(self) -> None:
        with executor_database(self.settings) as connection:
            connection.execute(
                "INSERT INTO executor_heartbeats VALUES(%s,now()) ON CONFLICT(executor_id) DO UPDATE SET updated_at=now()",
                (self.settings.executor_id,),
            )

    def run_once(self) -> str | None:
        """One unit of work, or None when there is nothing to do. Paused: no action, consent, disconnect
        or sync work; owner notifications (fixed texts of every kind, alerts and approvals waiting) still
        go out to paired chats, and Telegram pairing replies continue, since a pause is usually an
        incident and the owner must still hear about it."""
        if self.settings.executor_paused:
            return self.accounts.notify_one() if self.accounts else None
        outcome = self.recover()
        if outcome:
            return outcome
        job = self.claim()
        if job:
            if job["outcome"] != "claimed":
                return job["outcome"]
            log_event(log, "executor.claimed", action_id=str(job["id"]))
            outcome = self.send(job)
            log_event(log, "executor.sent", action_id=str(job["id"]), outcome=outcome)
            return outcome
        return self.reconcile() or self.verify_one() or self.housekeeping()


def main() -> None:
    configure()
    settings = get_executor_settings()
    stopping = False

    def stop(_signal, _frame) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log_event(log, "executor.started", paused=settings.executor_paused, connections=sorted(settings.executor_connections))
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        accounts = None
        if settings.connectors_enabled:
            accounts = connectors.Connectors(settings, client, lambda: executor_database(settings))
        executor = Executor(settings, client, accounts=accounts)
        telegram_due = 0.0
        sweep_due = 0.0
        while not stopping:
            try:
                executor.beat()
                # The executor watches the worker (and the worker the executor): one stopped
                # process is still reported by the other (D7).
                if time.monotonic() >= sweep_due:
                    sweep_due = time.monotonic() + settings.alert_check_seconds
                    swept = watchdog.sweep_with(lambda: executor_database(settings), settings, watchdog.EXECUTOR_KINDS)
                    if any(swept.values()):
                        log_event(log, "watchdog.sweep", **swept)
                outcome = executor.run_once()
                # Telegram is read on its own cadence: pairing replies are not urgent, actions are.
                if accounts and settings.telegram_bot_token.get_secret_value() and time.monotonic() >= telegram_due:
                    telegram_due = time.monotonic() + settings.telegram_poll_seconds
                    try:
                        if accounts.poll_telegram():
                            outcome = outcome or "telegram"
                    except (httpx.HTTPError, egress.EgressRefused) as problem:
                        log_event(log, "executor.telegram_unreachable", error_type=type(problem).__name__)
            except psycopg.Error as problem:
                log_event(log, "executor.database_error", error_type=type(problem).__name__)
                outcome = None
            except Exception as problem:  # one bad unit of work must not stop the executor or spin it
                log.exception("executor.unexpected_error")
                log_event(log, "executor.unexpected_error", error_type=type(problem).__name__)
                outcome = None
            if outcome is None:
                time.sleep(settings.executor_poll_seconds)


def health_limit(settings: ExecutorSettings) -> float:
    """Longest silence that is still healthy: one poll plus a whole claim lease, plus slack."""
    return settings.executor_poll_seconds + settings.executor_lease_seconds + 30


def health() -> None:
    """Container check: this executor wrote its heartbeat recently."""
    settings = get_executor_settings()
    with executor_database(settings) as connection:
        row = connection.execute(
            "SELECT updated_at>now()-make_interval(secs=>%s) AS healthy FROM executor_heartbeats WHERE executor_id=%s",
            (health_limit(settings), settings.executor_id),
        ).fetchone()
    raise SystemExit(0 if row and row["healthy"] else 1)


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["health"]:
        health()
    else:
        main()
