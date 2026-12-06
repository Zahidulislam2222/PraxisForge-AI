"""Phase 6 connectors, executor side: the only code that holds provider credentials.

Google (Gmail, Drive) and Telegram are reached only from the executor, only at the fixed endpoints
in ExecutorSettings.google_endpoints / telegram_api_base, through egress.call (pinned address,
total deadline, bounded answer, no redirects). Nothing here reads documents or users.

- Consent: the API recorded the authorization code against a single-use state; the executor
  redeems it with the client secret and the PKCE verifier, confirms the granted scopes and the
  account, stores the refresh token encrypted (AES-256-GCM, the connection id as associated data,
  key id kept for rotation) and blanks the verifier and the code.
- Disconnect: revoke at Google, delete the token, keep cursors and action evidence.
- Gmail read: the search itself asks only for the test marker from owner-controlled senders, so
  other mail is never listed. Each listed message is first read as metadata (subject, sender,
  authentication) and only a message that passes every check is read in full; one that fails is
  remembered by id only. Staged once per message (unique), resumed from the newest message time.
- Gmail send / Drive upload: exactly the approved manifest; the action key travels with the
  message (Message-ID) or file (appProperties) so a lost answer is settled by searching for it,
  never by sending again. A search that finds nothing is not proof that nothing was sent (search
  may lag), so it never fails an action: after the configured attempts a person decides.
- Telegram: short polling for "/pair CODE" (one-time, ten minutes) and fixed-text notifications to
  paired chats. Pairing never approves anything.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import egress, watchdog
from .observability import log_event
from .settings import ExecutorSettings

log = logging.getLogger("praxis.connectors")
# Protocol constants.
MESSAGE_DOMAIN = "praxisforge.invalid"  # reserved (RFC 2606): a Message-ID that never routes
DIGEST_HEADER = "X-PraxisForge-Digest"
# Gmail may replace a client-supplied Message-ID, but keeps X- headers: the action key travels here
# too, so a sent message is always recognisable by reading it.
ACTION_HEADER = "X-PraxisForge-Action"
ACTION_PROPERTY = "praxisAction"
DIGEST_PROPERTY = "praxisDigest"
# A provider answer we accept: a message body is at most this many bytes.
MAX_PROVIDER_BYTES = 2 * 1024 * 1024
MAX_STAGED_BODY = 100_000
# Reading asks for messages after the cursor minus this overlap (Gmail's after: is coarse); messages
# already seen are skipped by id, so the overlap costs a listing, never a second copy.
SYNC_OVERLAP_SECONDS = 3600
# Headers read before a message body is ever fetched.
METADATA_HEADERS = ["Subject", "From", "Authentication-Results", "X-PraxisForge-Action"]
# How far back the very first read of a new connection looks (later reads continue from the cursor).
INITIAL_LOOKBACK_SECONDS = 7 * 24 * 3600
# Gmail's own receiving server stamps this first Authentication-Results header.
GOOGLE_AUTHSERV = "mx.google.com"

PAIR_COMMAND = re.compile(r"^/pair(?:@[A-Za-z0-9_]+)?\s+([A-Z0-9]{8})\s*$")
TELEGRAM_REPLIES = {
    "paired": "Paired with your PraxisForge workspace. You will get notifications here; approvals stay in the console with two-step sign-in.",
    "unknown_code": "That pairing code is not valid or has expired. Create a new one in the console.",
    "help": "This bot only sends notifications. Pair with /pair CODE from the console; approvals happen in the console.",
}
NOTIFICATION_TEXT = {
    "approval_waiting": "PraxisForge: an action is waiting for approval. Review it in the console.",
    "needs_person": "PraxisForge: an action needs a person to confirm what happened. Review it in the console.",
}


class TelegramError(httpx.HTTPError):
    """Telegram refused or failed a request; `retry_after` is its own wait hint, when given."""

    def __init__(self, method: str, status: int, retry_after: int | None) -> None:
        super().__init__("telegram " + method + " " + str(status))
        self.retry_after = retry_after


class TokenError(RuntimeError):
    """A provider token cannot be used: the connection needs a person to reconnect."""


class TokenBox:
    """AES-256-GCM for provider tokens; the connection id is bound as associated data, so a token
    copied to another connection's row does not open."""

    def __init__(self, key_b64: str, key_id: str, previous: dict[str, str] | None = None) -> None:
        self.key_id = key_id
        self.keys = {key_id: AESGCM(base64.b64decode(key_b64, validate=True))}
        for old_id, old_key in (previous or {}).items():
            self.keys.setdefault(old_id, AESGCM(base64.b64decode(old_key, validate=True)))

    def seal(self, connection_id: str, secret: str) -> tuple[str, bytes, bytes]:
        nonce = os.urandom(12)  # 96 random bits per message, as AES-GCM expects
        return self.key_id, nonce, self.keys[self.key_id].encrypt(nonce, secret.encode(), connection_id.encode())

    def open(self, connection_id: str, key_id: str, nonce: bytes, ciphertext: bytes) -> str:
        aead = self.keys.get(key_id)
        if aead is None:
            raise TokenError("The token was encrypted with a key that is no longer configured; reconnect the account")
        try:
            return aead.decrypt(bytes(nonce), bytes(ciphertext), connection_id.encode()).decode()
        except Exception as problem:  # cryptography raises InvalidTag; never show token material
            raise TokenError("The stored token could not be opened; reconnect the account") from problem


@dataclass(frozen=True)
class Found:
    """What a provider search says about an action key: the reference and the digest it carries."""

    reference: str
    digest: str | None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def message_id(key: str) -> str:
    return f"<{key}@{MESSAGE_DOMAIN}>"


def build_email(sender: str, manifest: dict[str, Any], key: str, digest: str) -> bytes:
    """The exact approved message; the action key is its Message-ID, the digest a header."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = manifest["recipient"]
    message["Subject"] = manifest["fields"]["subject"]
    message["Message-ID"] = message_id(key)
    message[ACTION_HEADER] = key
    message[DIGEST_HEADER] = digest
    message.set_content(manifest["fields"]["body"])
    return message.as_bytes()


def _text_part(payload: dict[str, Any]) -> str:
    """The first text/plain part of a Gmail message payload, decoded."""
    stack = [payload]
    while stack:
        part = stack.pop(0)
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return _unb64url(part["body"]["data"]).decode("utf-8", errors="replace")
        stack.extend(part.get("parts", []) or [])
    return ""


def _header(payload: dict[str, Any], name: str) -> str:
    for header in payload.get("headers", []) or []:
        if str(header.get("name", "")).lower() == name.lower():
            return str(header.get("value", ""))
    return ""


class Connectors:
    def __init__(
        self,
        settings: ExecutorSettings,
        client: httpx.Client,
        database: Callable[[], Any],
        resolve: egress.Resolver = egress.system_resolver,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.settings = settings
        self.client = client
        self.database = database
        self.resolve = resolve
        self.clock = clock
        self.box = TokenBox(
            settings.token_key.get_secret_value(),
            settings.token_key_id,
            {key_id: key.get_secret_value() for key_id, key in settings.token_previous_keys.items()},
        )
        self.allowed_accounts = {address.lower() for address in settings.google_allowed_accounts}
        self.allowed_senders = self.allowed_accounts | {address.lower() for address in settings.gmail_allowed_recipients}
        self.allowlist = {**settings.google_endpoints, "telegram": settings.telegram_api_base}
        # Access tokens live only in memory and only until shortly before they expire.
        self.access: dict[str, tuple[str, datetime]] = {}

    # -- HTTP ----------------------------------------------------------------------------------

    def _call(self, method: str, endpoint: str, path: str, *, limit: float | None = None, **kwargs: Any) -> tuple[int, bytes]:
        base = self.allowlist[endpoint]
        return egress.call(
            self.client,
            method,
            base,
            path,
            allowlist=self.allowlist,
            private_hosts=[],
            resolve=self.resolve,
            limit_seconds=limit or self.settings.executor_provider_timeout_seconds,
            max_bytes=MAX_PROVIDER_BYTES,
            **kwargs,
        )

    @staticmethod
    def _json(body: bytes) -> dict[str, Any]:
        try:
            value = json.loads(body)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    # -- tokens --------------------------------------------------------------------------------

    def _store_token(self, connection, connection_id: str, refresh_token: str) -> None:
        key_id, nonce, ciphertext = self.box.seal(connection_id, refresh_token)
        connection.execute(
            """INSERT INTO connector_tokens(connection_id,key_id,nonce,ciphertext) VALUES(%s,%s,%s,%s)
               ON CONFLICT(connection_id) DO UPDATE SET key_id=EXCLUDED.key_id,nonce=EXCLUDED.nonce,
               ciphertext=EXCLUDED.ciphertext,updated_at=now()""",
            (connection_id, key_id, nonce, ciphertext),
        )

    def _refresh_token(self, connection_id: str) -> str:
        with self.database() as connection:
            row = connection.execute("SELECT key_id,nonce,ciphertext FROM connector_tokens WHERE connection_id=%s", (connection_id,)).fetchone()
        if not row:
            raise TokenError("No token is stored for this connection; reconnect the account")
        token = self.box.open(connection_id, row["key_id"], row["nonce"], row["ciphertext"])
        if row["key_id"] != self.box.key_id:
            # Opened with an earlier key: store it again under the current one.
            with self.database() as connection:
                self._store_token(connection, connection_id, token)
        return token

    def access_token(self, connection_id: str) -> str:
        cached = self.access.get(connection_id)
        if cached and cached[1] > self.clock():
            return cached[0]
        status, body = self._call(
            "POST",
            "token",
            "",
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token(connection_id),
                "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret.get_secret_value(),
            },
        )
        answer = self._json(body)
        if status == 400 and answer.get("error") in {"invalid_grant", "unauthorized_client"}:
            # Revoked, expired or the user removed access: a person reconnects; nothing retries.
            self.mark(connection_id, "needs_reconnect", "Google no longer accepts this connection's token; reconnect the account", only_from=("active",))
            raise TokenError("Google refused the stored token")
        if status != 200 or not isinstance(answer.get("access_token"), str):
            raise httpx.HTTPStatusError(
                "Token refresh failed (" + str(status) + ")", request=httpx.Request("POST", "https://token"), response=httpx.Response(status)
            )
        lifetime = int(answer.get("expires_in", 0) or 0)
        # Renew a minute early so a request never starts with a token about to expire.
        self.access[connection_id] = (answer["access_token"], self.clock() + timedelta(seconds=max(lifetime - 60, 0)))
        return answer["access_token"]

    def _google(self, method: str, endpoint: str, path: str, connection_id: str, **kwargs: Any) -> tuple[int, bytes]:
        headers = {"authorization": "Bearer " + self.access_token(connection_id), **kwargs.pop("headers", {})}
        status, body = self._call(method, endpoint, path, headers=headers, **kwargs)
        if status == 401:
            # The access token was revoked early: forget it; the next call refreshes once.
            self.access.pop(connection_id, None)
        return status, body

    def mark(self, connection_id: str, status: str, error: str | None = None, only_from: tuple[str, ...] | None = None) -> None:
        """Set a connection's status; with `only_from`, only when it is currently one of those (a
        disconnect requested meanwhile, or a newer reconnect, is never overwritten)."""
        with self.database() as connection:
            connection.execute(
                "UPDATE connections SET status=%s,last_error=%s,health_checked_at=now(),updated_at=now()"
                " WHERE id=%s AND (%s::text[] IS NULL OR status=ANY(%s::text[]))",
                (status, error, connection_id, list(only_from) if only_from else None, list(only_from) if only_from else None),
            )
        log_event(log, "connector.status", connection_id=connection_id, status=status)

    # -- consent -------------------------------------------------------------------------------

    def redeem_one(self, required_scopes: dict[str, list[str]]) -> str | None:
        """Redeem one recorded authorization code; returns the outcome or None when none waits."""
        with self.database() as connection:
            row = connection.execute(
                """SELECT s.state_hash,s.code,s.code_verifier,s.expires_at,c.id,c.kind FROM oauth_states s
                   JOIN connections c ON c.id=s.connection_id
                   WHERE s.code IS NOT NULL AND s.redeemed_at IS NULL AND c.status='pending'
                   ORDER BY s.used_at LIMIT 1 FOR UPDATE OF s,c SKIP LOCKED"""
            ).fetchone()
            if not row:
                return None
            # Blank the verifier and code first: a crash during the exchange never leaves them reusable.
            connection.execute(
                "UPDATE oauth_states SET code=NULL,code_verifier=NULL,redeemed_at=now() WHERE state_hash=%s",
                (row["state_hash"],),
            )
        connection_id, kind = str(row["id"]), row["kind"]
        if row["expires_at"] + timedelta(minutes=5) < self.clock():
            self.mark(connection_id, "failed", "The consent took too long; connect again")
            return "expired"
        try:
            status, body = self._call(
                "POST",
                "token",
                "",
                data={
                    "grant_type": "authorization_code",
                    "code": row["code"],
                    "code_verifier": row["code_verifier"],
                    "client_id": self.settings.google_client_id,
                    "client_secret": self.settings.google_client_secret.get_secret_value(),
                    "redirect_uri": self.settings.google_redirect_uri,
                },
            )
        except (httpx.HTTPError, egress.EgressRefused) as problem:
            self.mark(connection_id, "failed", "Google could not be reached to finish the consent (" + type(problem).__name__ + "); connect again")
            return "failed"
        answer = self._json(body)
        granted = set(str(answer.get("scope", "")).split())
        if status != 200 or not answer.get("refresh_token") or not answer.get("access_token"):
            self.mark(connection_id, "failed", "Google did not complete the consent; connect again")
            return "failed"
        if not set(required_scopes[kind]) <= granted:
            # A partial grant (a box unticked on the consent screen) is not a working connection.
            self._revoke(answer["refresh_token"])
            self.mark(connection_id, "failed", "Not every requested permission was granted; connect again and allow all of them")
            return "failed"
        self.access[connection_id] = (answer["access_token"], self.clock() + timedelta(seconds=max(int(answer.get("expires_in", 0) or 0) - 60, 0)))
        # From here a live refresh token exists at Google: any failure revokes it, so nothing is left
        # that no one can see or disconnect.
        try:
            account = self._account(kind, connection_id)
            if not account:
                return self._abandon(connection_id, answer["refresh_token"], "Google did not confirm which account was connected; connect again")
            if account.lower() not in self.allowed_accounts:
                return self._abandon(connection_id, answer["refresh_token"], "This Google account is not on the owner's list of accounts that may be connected")
            with self.database() as connection:
                activated = connection.execute(
                    "UPDATE connections SET status='active',account=%s,last_error=NULL,health_checked_at=now(),updated_at=now() WHERE id=%s AND status='pending'",
                    (account, connection_id),
                ).rowcount
                if activated:
                    self._store_token(connection, connection_id, answer["refresh_token"])
        except Exception as problem:  # noqa: BLE001 - revoke whatever went wrong; the type is logged, never details
            return self._abandon(
                connection_id, answer["refresh_token"], "Finishing the connection failed (" + type(problem).__name__ + "); connect again"
            )
        if not activated:
            # Cancelled (a new attempt, a disconnect, the person left) while the code was redeemed:
            # the token just issued is revoked, never kept where nothing can reach it.
            self._revoke(answer["refresh_token"])
            self.access.pop(connection_id, None)
            log_event(log, "connector.redeemed_after_cancel", connection_id=connection_id)
            return "cancelled"
        log_event(log, "connector.connected", connection_id=connection_id, kind=kind)
        return "active"

    def expire_pending(self) -> int:
        """Consents never finished (no code came back in time) end as failed, not pending forever."""
        with self.database() as connection:
            return int(
                connection.execute(
                    """UPDATE connections c SET status='failed',last_error='The consent was not finished in time; connect again',updated_at=now()
                       WHERE c.status='pending' AND EXISTS (SELECT 1 FROM oauth_states s WHERE s.connection_id=c.id
                         AND s.code IS NULL AND s.redeemed_at IS NULL AND s.expires_at < now()-interval '5 minutes')"""
                ).rowcount
                or 0
            )

    def _abandon(self, connection_id: str, refresh_token: str, reason: str) -> str:
        """Revoke a just-issued token, drop anything stored for it and fail the connection."""
        revoked = self._revoke(refresh_token)
        self.access.pop(connection_id, None)
        with self.database() as connection:
            connection.execute("DELETE FROM connector_tokens WHERE connection_id=%s", (connection_id,))
        self.mark(
            connection_id,
            "failed",
            reason if revoked else reason + " (Google did not confirm the revocation; remove access in the Google account too)",
        )
        return "failed"

    def _account(self, kind: str, connection_id: str) -> str | None:
        """The provider-confirmed account address, or None when the provider did not confirm one."""
        if kind == "gmail":
            status, body = self._google("GET", "gmail", "/users/me/profile", connection_id)
            address = self._json(body).get("emailAddress") if status == 200 else None
        else:
            status, body = self._google("GET", "drive", "/about", connection_id, params={"fields": "user(emailAddress)"})
            address = (self._json(body).get("user") or {}).get("emailAddress") if status == 200 else None
        return address if isinstance(address, str) and len(address) <= 320 and "@" in address else None

    def _revoke(self, token: str) -> bool:
        try:
            status, _ = self._call("POST", "revoke", "", data={"token": token})
        except (httpx.HTTPError, egress.EgressRefused):
            return False
        # 400 here means Google already considers the token invalid: access is gone either way.
        return status in {200, 400}

    def disconnect_one(self) -> str | None:
        with self.database() as connection:
            row = connection.execute(
                "SELECT id FROM connections WHERE status='disconnect_requested' ORDER BY updated_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ).fetchone()
        if not row:
            return None
        connection_id = str(row["id"])
        try:
            revoked = self._revoke(self._refresh_token(connection_id))
        except TokenError:
            revoked = True  # nothing usable is stored
        with self.database() as connection:
            connection.execute("DELETE FROM connector_tokens WHERE connection_id=%s", (connection_id,))
            connection.execute(
                "UPDATE connections SET status='disconnected',last_error=%s,updated_at=now() WHERE id=%s",
                (
                    None
                    if revoked
                    else "The token was deleted here, but Google did not confirm the revocation; remove access in the Google account too",
                    connection_id,
                ),
            )
        self.access.pop(connection_id, None)
        log_event(log, "connector.disconnected", connection_id=connection_id, revoked=revoked)
        return "disconnected"

    # -- Gmail read ----------------------------------------------------------------------------

    def sync_one(self) -> str | None:
        """Read new test messages for one Gmail connection whose sync is due."""
        with self.database() as connection:
            row = connection.execute(
                """SELECT c.id,c.workspace_id,c.account,k.cursor FROM connections c LEFT JOIN sync_cursors k ON k.connection_id=c.id
                   WHERE c.kind='gmail' AND c.status='active'
                     AND (k.synced_at IS NULL OR k.synced_at < now()-make_interval(secs=>%s))
                   ORDER BY k.synced_at NULLS FIRST LIMIT 1 FOR UPDATE OF c SKIP LOCKED""",
                (self.settings.gmail_sync_seconds,),
            ).fetchone()
            if not row:
                return None
            # Claimed for one interval even if the read fails: a failing provider is not polled in a loop.
            connection.execute(
                """INSERT INTO sync_cursors(connection_id,cursor) VALUES(%s,%s)
                   ON CONFLICT(connection_id) DO UPDATE SET synced_at=now()""",
                (row["id"], row["cursor"] or ""),
            )
        connection_id, workspace_id = str(row["id"]), str(row["workspace_id"])
        account = str(row["account"] or "").lower()
        cursor = row["cursor"] if str(row["cursor"] or "").isdigit() else ""
        try:
            ids, complete = self._new_message_ids(connection_id, cursor, account)
            fresh = self._unseen(connection_id, ids)
            staged = 0
            for provider_id in fresh[: self.settings.gmail_sync_batch]:
                staged += self._stage(connection_id, workspace_id, provider_id, account)
        except TokenError:
            return "needs_reconnect"
        except (httpx.HTTPError, egress.EgressRefused) as problem:
            with self.database() as connection:
                connection.execute(
                    "UPDATE connections SET last_error=%s,health_checked_at=now() WHERE id=%s",
                    ("Reading Gmail failed (" + type(problem).__name__ + "); retried at the next interval", connection_id),
                )
            return "sync_failed"
        # Every message looked at is recorded (staged, or skipped by id), so the next interval
        # continues with the rest instead of reading the same first ones again. The cursor moves only
        # once the whole listing was looked at.
        with self.database() as connection:
            if len(fresh) <= self.settings.gmail_sync_batch:
                # The newest receive time of everything looked at so far: it never moves backwards.
                connection.execute(
                    """UPDATE sync_cursors SET cursor=COALESCE((SELECT max(provider_time)::text FROM inbound_messages
                       WHERE connection_id=%s AND provider_time>0), cursor),synced_at=now() WHERE connection_id=%s""",
                    (connection_id, connection_id),
                )
            # A listing cut at gmail_list_max read only the newest matching messages: say so, never loop on it.
            notice = None if complete else f"More than {self.settings.gmail_list_max} test messages matched; only the newest were read"
            connection.execute("UPDATE connections SET last_error=%s,health_checked_at=now() WHERE id=%s", (notice, connection_id))
        log_event(log, "connector.synced", connection_id=connection_id, staged=staged, looked_at=min(len(fresh), self.settings.gmail_sync_batch))
        return "synced"

    def _senders(self, account: str) -> list[str]:
        return sorted(self.allowed_senders | ({account} if account else set()))

    def _query(self, account: str, cursor: str) -> str:
        """Gmail search for received test messages from owner-controlled senders only, after the
        cursor (or, on the first read, within a bounded look-back window)."""
        senders = " OR ".join(address.replace('"', "") for address in self._senders(account))
        query = 'in:inbox subject:"' + self.settings.gmail_test_subject.replace('"', "") + '" from:(' + senders + ")"
        start = int(cursor) - SYNC_OVERLAP_SECONDS if cursor else int(self.clock().timestamp()) - INITIAL_LOOKBACK_SECONDS
        return query + " after:" + str(max(start, 0))

    def _new_message_ids(self, connection_id: str, cursor: str, account: str) -> tuple[list[str], bool]:
        """Ids the search lists (newest first), page by page up to gmail_list_max; and whether the
        listing was complete. Other mail is never listed, so it is never fetched."""
        ids: list[str] = []
        page = ""
        while True:
            params = {"q": self._query(account, cursor), "maxResults": "100"} | ({"pageToken": page} if page else {})
            status, body = self._google("GET", "gmail", "/users/me/messages", connection_id, params=params)
            if status != 200:
                raise httpx.HTTPStatusError("list " + str(status), request=httpx.Request("GET", "https://gmail"), response=httpx.Response(status))
            answer = self._json(body)
            ids.extend(str(item["id"]) for item in answer.get("messages", []) or [] if isinstance(item, dict) and item.get("id"))
            page = str(answer.get("nextPageToken") or "")
            if not page:
                return list(dict.fromkeys(ids)), True
            if len(ids) >= self.settings.gmail_list_max:
                return list(dict.fromkeys(ids))[: self.settings.gmail_list_max], False

    def _unseen(self, connection_id: str, ids: list[str]) -> list[str]:
        """Listed ids not looked at before (staged or skipped), oldest-listed last as Gmail lists."""
        wanted = [item for item in ids if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", item)]
        if not wanted:
            return []
        with self.database() as connection:
            seen = {
                row["provider_message_id"]
                for row in connection.execute(
                    "SELECT provider_message_id FROM inbound_messages WHERE connection_id=%s AND provider_message_id=ANY(%s)",
                    (connection_id, wanted),
                ).fetchall()
            }
        return [item for item in wanted if item not in seen]

    def _refusal(self, meta: dict[str, Any], account: str) -> str | None:
        """Why a listed message is not read: the marker, the sender or its authentication."""
        payload = meta.get("payload") or {}
        if self.settings.gmail_test_subject not in _header(payload, "Subject"):
            return "subject"
        if _header(payload, ACTION_HEADER):
            return "own_action"  # an approved action this connector sent; never read back as evidence
        sender = parseaddr(_header(payload, "From"))[1].lower()
        if sender not in self._senders(account):
            return "sender"
        # The connected account's own sent mail cannot be forged from outside; anything else must
        # carry Gmail's own receiving-server verdict (its first Authentication-Results) with DMARC pass.
        if sender == account and "SENT" in (meta.get("labelIds") or []):
            return None
        verdict = _header(payload, "Authentication-Results").strip()
        if not (verdict.split(";", 1)[0].strip().lower() == GOOGLE_AUTHSERV and re.search(r"\bdmarc=pass\b", verdict.lower())):
            return "unauthenticated"
        return None

    def _stage(self, connection_id: str, workspace_id: str, provider_id: str, account: str) -> int:
        """Stage one listed message (1), or remember it by id only (0)."""
        status, body = self._google(
            "GET", "gmail", "/users/me/messages/" + provider_id, connection_id, params={"format": "metadata", "metadataHeaders": METADATA_HEADERS}
        )
        if status == 404:
            return 0  # deleted since it was listed
        if status != 200:
            raise httpx.HTTPStatusError("message " + str(status), request=httpx.Request("GET", "https://gmail"), response=httpx.Response(status))
        meta = self._json(body)
        when = int(str(meta.get("internalDate") or "0")) // 1000 if str(meta.get("internalDate") or "0").isdigit() else 0
        refusal = self._refusal(meta, account)
        if refusal is None:
            status, body = self._google("GET", "gmail", "/users/me/messages/" + provider_id, connection_id, params={"format": "full"})
            if status != 200:
                raise httpx.HTTPStatusError("message " + str(status), request=httpx.Request("GET", "https://gmail"), response=httpx.Response(status))
            full = self._json(body)
            # Checked again on the full copy: what is stored is exactly what passed.
            refusal = self._refusal(full, account)
        if refusal is not None:
            with self.database() as connection:
                connection.execute(
                    """INSERT INTO inbound_messages(id,connection_id,workspace_id,provider_message_id,provider_time,skipped,subject,body,ingested_at)
                       VALUES(%s,%s,%s,%s,%s,true,'','',now()) ON CONFLICT(connection_id,provider_message_id) DO NOTHING""",
                    (uuid.uuid4(), connection_id, workspace_id, provider_id, when),
                )
            log_event(log, "connector.message_skipped", connection_id=connection_id, reason=refusal)
            return 0
        payload = full.get("payload") or {}
        sender = parseaddr(_header(payload, "From"))[1].lower()
        text = _text_part(payload)[:MAX_STAGED_BODY]
        with self.database() as connection:
            done = connection.execute(
                """INSERT INTO inbound_messages(id,connection_id,workspace_id,provider_message_id,provider_time,sender,subject,body)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(connection_id,provider_message_id) DO NOTHING""",
                (uuid.uuid4(), connection_id, workspace_id, provider_id, when, sender[:320], _header(payload, "Subject")[:500], text),
            ).rowcount
        return int(done or 0)

    # -- Gmail send / Drive upload ---------------------------------------------------------------

    def connection_row(self, connection_id: str) -> dict[str, Any] | None:
        with self.database() as connection:
            row: dict[str, Any] | None = connection.execute(
                "SELECT id,workspace_id,kind,owner_user_id,account,status FROM connections WHERE id=%s", (connection_id,)
            ).fetchone()
        return row

    def send(self, kind: str, connection_id: str, job: dict[str, Any]) -> tuple[int, str | None]:
        """Submit the approved manifest; (HTTP status, provider reference)."""
        manifest, key, digest = job["manifest"], job["idempotency_key"], job["manifest_digest"]
        if kind == "gmail":
            row = self.connection_row(connection_id) or {}
            raw = build_email(str(row.get("account") or ""), manifest, key, digest)
            status, body = self._google(
                "POST",
                "gmail",
                "/users/me/messages/send",
                connection_id,
                content=json.dumps({"raw": _b64url(raw)}).encode(),
                headers={"content-type": "application/json"},
            )
            return status, self._json(body).get("id") if status == 200 else None
        folder = manifest["resource"].split("/", 1)[1]
        boundary = "praxisforge-" + key
        metadata = {
            "name": manifest["fields"]["name"],
            "parents": [folder],
            "mimeType": "text/plain",
            "appProperties": {ACTION_PROPERTY: key, DIGEST_PROPERTY: digest},
        }
        content = (
            f"--{boundary}\r\ncontent-type: application/json; charset=UTF-8\r\n\r\n{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\ncontent-type: text/plain; charset=UTF-8\r\n\r\n{manifest['fields']['content']}\r\n--{boundary}--\r\n"
        ).encode()
        status, body = self._google(
            "POST",
            "drive_upload",
            "/files",
            connection_id,
            params={"uploadType": "multipart", "fields": "id"},
            content=content,
            headers={"content-type": f"multipart/related; boundary={boundary}"},
        )
        return status, self._json(body).get("id") if status == 200 else None

    def _gmail_sent(self, connection_id: str, reference: str, key: str) -> Found | None:
        """Read one Gmail message back: Found when it carries this action key (and its digest)."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", reference):
            return None
        status, body = self._google(
            "GET", "gmail", "/users/me/messages/" + reference, connection_id, params={"format": "metadata", "metadataHeaders": [ACTION_HEADER, DIGEST_HEADER]}
        )
        if status == 404:
            return None
        if status != 200:
            raise httpx.HTTPStatusError("read back " + str(status), request=httpx.Request("GET", "https://gmail"), response=httpx.Response(status))
        payload = self._json(body).get("payload") or {}
        if _header(payload, ACTION_HEADER) != key:
            return None
        return Found(reference, _header(payload, DIGEST_HEADER) or None)

    def find(self, kind: str, connection_id: str, key: str, reference: str | None = None, manifest: dict[str, Any] | None = None) -> Found | None:
        """What the provider holds for the action key, or None when nothing is found yet. Gmail: read
        the returned message id back when it is known; otherwise search (the Message-ID first, then
        sent mail with the approved subject) and recognise the message by its action header."""
        if kind == "gmail":
            if reference:
                return self._gmail_sent(connection_id, reference, key)
            queries = ["rfc822msgid:" + message_id(key).strip("<>")]
            subject = str((manifest or {}).get("fields", {}).get("subject", "")).replace('"', "")
            if subject:
                queries.append('in:sent subject:"' + subject + '" newer_than:7d')
            for query in queries:
                status, body = self._google("GET", "gmail", "/users/me/messages", connection_id, params={"q": query, "includeSpamTrash": "true", "maxResults": "20"})
                if status != 200:
                    raise httpx.HTTPStatusError("search " + str(status), request=httpx.Request("GET", "https://gmail"), response=httpx.Response(status))
                for item in self._json(body).get("messages", []) or []:
                    found = self._gmail_sent(connection_id, str(item.get("id", "")), key) if isinstance(item, dict) else None
                    if found:
                        return found
            return None
        query = f"appProperties has {{ key='{ACTION_PROPERTY}' and value='{key}' }} and trashed=false"
        status, body = self._google("GET", "drive", "/files", connection_id, params={"q": query, "fields": "files(id,appProperties)"})
        if status != 200:
            raise httpx.HTTPStatusError("search " + str(status), request=httpx.Request("GET", "https://drive"), response=httpx.Response(status))
        files = self._json(body).get("files", []) or []
        if not files:
            return None
        return Found(str(files[0].get("id", "")), (files[0].get("appProperties") or {}).get(DIGEST_PROPERTY))

    def content_matches(self, connection_id: str, reference: str, manifest: dict[str, Any]) -> bool:
        """Drive verification reads the file back: its content is exactly what was approved."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", reference):
            return False
        status, body = self._google("GET", "drive", "/files/" + reference, connection_id, params={"alt": "media"})
        return status == 200 and hashlib.sha256(body).digest() == hashlib.sha256(manifest["fields"]["content"].encode()).digest()

    # -- Telegram ------------------------------------------------------------------------------

    def _telegram(self, method: str, payload: dict[str, Any], limit: float | None = None) -> dict[str, Any]:
        token = self.settings.telegram_bot_token.get_secret_value()
        status, body = self._call(
            "POST",
            "telegram",
            "/bot" + token + "/" + method,
            limit=limit,
            content=json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
        )
        answer = self._json(body)
        if status != 200 or answer.get("ok") is not True:
            wait = (answer.get("parameters") or {}).get("retry_after") if isinstance(answer.get("parameters"), dict) else None
            raise TelegramError(method, status, wait if isinstance(wait, int) and 0 < wait <= 3600 else None)
        return answer

    def poll_telegram(self) -> int:
        """Handle new updates once each; returns how many were new."""
        with self.database() as connection:
            last = connection.execute("SELECT max(update_id) AS last FROM telegram_updates").fetchone()["last"]
        timeout = self.settings.telegram_poll_timeout_seconds
        request: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"], "limit": self.settings.telegram_updates_per_poll}
        if last is not None:
            # Confirms every earlier update to Telegram, so it is not delivered again.
            request["offset"] = last + 1
        answer = self._telegram(
            "getUpdates",
            request,
            limit=self.settings.executor_provider_timeout_seconds + timeout,
        )
        handled = 0
        for update in answer.get("result", []) or []:
            update_id = update.get("update_id")
            if not isinstance(update_id, int):
                continue
            with self.database() as connection:
                new = connection.execute("INSERT INTO telegram_updates(update_id) VALUES(%s) ON CONFLICT DO NOTHING", (update_id,)).rowcount
            if not new:
                continue  # a duplicate delivery: already handled
            handled += 1
            message = update.get("message") or {}
            chat = (message.get("chat") or {}).get("id")
            text = str(message.get("text") or "").strip()
            # Only a pairing attempt in a private chat gets an answer: any other message is dropped,
            # so strangers writing to the bot cannot make the executor spend time replying.
            if isinstance(chat, int) and (message.get("chat") or {}).get("type") == "private" and text.startswith("/pair"):
                self._telegram("sendMessage", {"chat_id": chat, "text": TELEGRAM_REPLIES[self._pair(chat, text)]})
        return handled

    def _pair(self, chat: int, text: str) -> str:
        match = PAIR_COMMAND.fullmatch(text.strip())
        if not match:
            return "help"
        code_hash = hashlib.sha256(match.group(1).encode()).hexdigest()
        with self.database() as connection:
            pairing = connection.execute(
                """UPDATE telegram_pairings SET used_at=now() WHERE code_hash=%s AND used_at IS NULL AND expires_at>now()
                   RETURNING workspace_id,user_id""",
                (code_hash,),
            ).fetchone()
            if not pairing:
                return "unknown_code"
            live = connection.execute(
                "SELECT 1 FROM telegram_chats WHERE workspace_id=%s AND chat_id=%s AND removed_at IS NULL",
                (pairing["workspace_id"], chat),
            ).fetchone()
            if not live:
                connection.execute(
                    "INSERT INTO telegram_chats(id,workspace_id,user_id,chat_id) VALUES(%s,%s,%s,%s)",
                    (uuid.uuid4(), pairing["workspace_id"], pairing["user_id"], chat),
                )
        log_event(log, "connector.telegram_paired")
        return "paired"

    def notification_text(self, row: dict[str, Any]) -> str:
        """Fixed texts only: an alert names its kind's catalog title, never its subject."""
        if row["kind"] != "alert":
            return NOTIFICATION_TEXT[row["kind"]]
        catalog = watchdog.catalog(self.settings.alerts_file)
        # A kind a later catalog no longer lists still gets the catalog's generic text, never a crash.
        entry = catalog["kinds"].get(row["alert_kind"], catalog["unknownKind"])
        return f"PraxisForge alert: {entry['title']}. {entry['action']}"

    def notify_one(self) -> str | None:
        with self.database() as connection:
            row = connection.execute(
                """SELECT n.id,n.kind,n.attempts,c.chat_id,a.kind AS alert_kind,a.resolved_at AS alert_resolved_at
                   FROM notifications n JOIN telegram_chats c ON c.id=n.telegram_chat LEFT JOIN alerts a ON a.id=n.alert_id
                   JOIN members m ON m.workspace_id=c.workspace_id AND m.user_id=c.user_id AND m.role IN ('owner','approver')
                   WHERE n.sent_at IS NULL AND n.given_up_at IS NULL AND c.removed_at IS NULL
                     AND (n.next_attempt_at IS NULL OR n.next_attempt_at <= now())
                   ORDER BY n.created_at LIMIT 1 FOR UPDATE OF n SKIP LOCKED"""
            ).fetchone()
            if not row:
                return None
            if row["kind"] == "alert" and row["alert_resolved_at"] is not None:
                # Recovered before it was delivered: nothing left to act on, so it is not sent.
                connection.execute("UPDATE notifications SET given_up_at=now() WHERE id=%s", (row["id"],))
                return "alert_resolved"
            connection.execute("UPDATE notifications SET attempts=attempts+1 WHERE id=%s", (row["id"],))
        try:
            self._telegram("sendMessage", {"chat_id": row["chat_id"], "text": self.notification_text(row)})
        except (httpx.HTTPError, egress.EgressRefused) as problem:
            with self.database() as connection:
                if row["attempts"] + 1 >= self.settings.notification_attempts:
                    connection.execute("UPDATE notifications SET given_up_at=now() WHERE id=%s", (row["id"],))
                    return "given_up"
                # Wait before the next try, so a short outage or a 429 cannot use up every attempt at once.
                wait = getattr(problem, "retry_after", None) or self.settings.notification_backoff_seconds * 2 ** row["attempts"]
                connection.execute(
                    "UPDATE notifications SET next_attempt_at=now()+make_interval(secs=>%s) WHERE id=%s", (min(wait, 3600), row["id"])
                )
            # Not "work done": the executor's loop sleeps instead of picking the same row again at once.
            return None
        with self.database() as connection:
            connection.execute("UPDATE notifications SET sent_at=now() WHERE id=%s", (row["id"],))
        return "sent"


def required_scopes(registry: dict[str, Any]) -> dict[str, list[str]]:
    return {kind: list(registry["connectors"][kind]["scopes"]) for kind in ("gmail", "drive")}
