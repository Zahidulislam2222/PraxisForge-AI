"""Versioned schema migrations, run only by the one-shot migration identity.

The runtime role used by the API and worker never holds DDL rights or table
ownership. Applied migrations are checksummed; a changed file is schema drift
and stops the run instead of being silently re-applied.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql

from .settings import MigrationSettings, get_migration_settings

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
FILE_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
# Session advisory lock key shared by every migration run; one migrator at a time.
LOCK_KEY = 7350281
VERSION_TABLE = "schema_versions"
# Runtime privileges withdrawn per table (fixed literals, never user input):
# - migration history is read-only to the runtime;
# - the spend ledger is append-and-settle only, so the runtime can never erase what the cap counts;
# - the access audit trail is append-only: the runtime records, never rewrites or erases;
# - deletion tombstones are append-only, so a deleted document can never be quietly revived;
# - action executions (claims, idempotency reservations, provider replies) belong to the executor
#   alone: the database tells the executor apart by this privilege (migration 0007, action_actor);
# - action events are written only by the guard trigger, and the transition table is fixed;
# - Phase 6: provider tokens, sync cursors and Telegram update ids belong to the executor alone;
#   notifications are written only by their trigger; staged inbound messages are written only by
#   the executor (the worker reads them and records the document it made).
# - Phase 9: skill versions are never deleted; their history and evaluation results are append-only.
RESTRICTED_TABLES = {
    VERSION_TABLE: "INSERT,UPDATE,DELETE,TRUNCATE",
    "inference_spend": "DELETE,TRUNCATE",
    "audit_log": "UPDATE,DELETE,TRUNCATE",
    "deletion_tombstones": "UPDATE,DELETE,TRUNCATE",
    "action_executions": "SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER",
    "action_events": "INSERT,UPDATE,DELETE,TRUNCATE",
    "action_transitions": "INSERT,UPDATE,DELETE,TRUNCATE",
    "executor_heartbeats": "INSERT,UPDATE,DELETE,TRUNCATE",
    "connector_tokens": "SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER",
    "sync_cursors": "SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER",
    "telegram_updates": "SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER",
    "notifications": "INSERT,UPDATE,DELETE,TRUNCATE",
    "inbound_messages": "INSERT,DELETE,TRUNCATE",
    # Chats are paired by the executor only; the API may remove one (removed_at), never add one.
    "telegram_chats": "INSERT,DELETE,TRUNCATE",
    # Phase 9: skill versions are never deleted (their content is guarded by a trigger, 0010) and the
    # skill history is append-only.
    "skill_versions": "DELETE,TRUNCATE",
    "skill_events": "UPDATE,DELETE,TRUNCATE",
    "skill_evaluations": "UPDATE,DELETE,TRUNCATE",
}
# SECURITY DEFINER functions run as the non-login schema owner, never as the migration login.
DEFINER_FUNCTIONS = ("action_guard()", "action_proposed()", "action_notify()", "alert_notify()")
# The executor role (Phase 5) gets only what claiming and recording an action needs.
# Exactly what the executor needs: roles for the recheck, the actions it moves and its own records.
# It reads no user, workspace or business table, and needs no sequence (events are written by the
# SECURITY DEFINER guard).
EXECUTOR_GRANTS = {
    "members": "SELECT",
    VERSION_TABLE: "SELECT",
    "actions": "SELECT,UPDATE",
    "action_transitions": "SELECT",
    "action_events": "SELECT",
    "action_executions": "SELECT,INSERT,UPDATE",
    "executor_heartbeats": "SELECT,INSERT,UPDATE",
    # Phase 6: redeem consent, keep tokens and cursors, stage synthetic messages, pair chats, notify.
    "connections": "SELECT,UPDATE",
    "oauth_states": "SELECT,UPDATE",
    "connector_tokens": "SELECT,INSERT,UPDATE,DELETE",
    "sync_cursors": "SELECT,INSERT,UPDATE",
    # INSERT ... ON CONFLICT needs SELECT on the conflict columns only, never on the message text.
    "inbound_messages": "SELECT(connection_id,provider_message_id,provider_time),INSERT",
    "telegram_pairings": "SELECT,UPDATE",
    "telegram_chats": "SELECT,INSERT",
    "telegram_updates": "SELECT,INSERT",
    "notifications": "SELECT,UPDATE",
    # Phase 7: the executor reports a stopped worker (worker_stale) and sends alert notifications.
    "worker_heartbeats": "SELECT",
    "alerts": "SELECT,INSERT,UPDATE",
}


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    text: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = FILE_NAME.match(path.name)
        if not match:
            raise RuntimeError("Unexpected migration file name: " + path.name)
        found.append(Migration(int(match.group(1)), path.name, path.read_text(encoding="utf-8")))
    if [m.version for m in found] != list(range(1, len(found) + 1)):
        raise RuntimeError("Migration versions must be contiguous from 0001")
    return found


def latest_version(directory: Path = MIGRATIONS_DIR) -> int:
    return len(discover(directory))


def apply(settings: MigrationSettings | None = None, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations and reassert privileges. Returns names applied now."""
    settings = settings or get_migration_settings()
    applied_now: list[str] = []
    with psycopg.connect(settings.migration_database_url.get_secret_value()) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            connection.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(f"{settings.migration_lock_timeout_ms}ms")))
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_versions(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            connection.execute("ALTER TABLE schema_versions ADD COLUMN IF NOT EXISTS name text, ADD COLUMN IF NOT EXISTS checksum text")
            connection.commit()
            recorded = {row[0]: row[1] for row in connection.execute("SELECT version,checksum FROM schema_versions").fetchall()}
            for migration in discover(directory):
                if migration.version in recorded:
                    previous = recorded[migration.version]
                    if previous is None:
                        # Adopt the pre-framework baseline: record what it was.
                        connection.execute(
                            "UPDATE schema_versions SET name=%s,checksum=%s WHERE version=%s",
                            (migration.name, migration.checksum, migration.version),
                        )
                    elif previous != migration.checksum:
                        raise RuntimeError("Applied migration changed after deployment (schema drift): " + migration.name)
                    connection.commit()
                    continue
                # One transaction per migration: it applies completely or not at all.
                connection.execute(migration.text.encode())
                connection.execute(
                    "INSERT INTO schema_versions(version,name,checksum) VALUES(%s,%s,%s)",
                    (migration.version, migration.name, migration.checksum),
                )
                connection.commit()
                applied_now.append(migration.name)
            enforce_privileges(connection, settings)
            connection.commit()
        finally:
            connection.rollback()
            connection.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            connection.commit()
    return applied_now


def enforce_privileges(connection: psycopg.Connection, settings: MigrationSettings) -> None:
    owner = sql.Identifier(settings.db_owner_role)
    runtime = sql.Identifier(settings.db_runtime_role)
    exists = connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (settings.db_owner_role,)).fetchone()
    if not exists:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(owner))
    if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (settings.db_runtime_role,)).fetchone():
        raise RuntimeError("Configured runtime role does not exist; create it with its own login first")
    tables = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()
    for (table,) in tables:
        connection.execute(sql.SQL("ALTER TABLE public.{} OWNER TO {}").format(sql.Identifier(table), owner))
    for function in DEFINER_FUNCTIONS:
        found = connection.execute("SELECT to_regprocedure(%s)", ("public." + function,)).fetchone()
        if found and found[0]:
            connection.execute(sql.SQL("ALTER FUNCTION public.{} OWNER TO {}").format(sql.SQL(function), owner))
    connection.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC, {}").format(runtime))
    connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(runtime))
    connection.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO {}").format(runtime))
    connection.execute(sql.SQL("GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(runtime))
    present = {table for (table,) in tables}
    for table, privileges in RESTRICTED_TABLES.items():
        # Applied after every run; a table appears once the migration that creates it has run.
        if table in present:
            connection.execute(sql.SQL("REVOKE {} ON {} FROM {}").format(sql.SQL(privileges), sql.Identifier(table), runtime))
    if settings.db_executor_role:
        if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (settings.db_executor_role,)).fetchone():
            raise RuntimeError("Configured executor role does not exist; create it with its own login first")
        executor = sql.Identifier(settings.db_executor_role)
        connection.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(executor))
        connection.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(executor))
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(executor))
        for table, privileges in EXECUTOR_GRANTS.items():
            if table in present:
                connection.execute(sql.SQL("GRANT {} ON {} TO {}").format(sql.SQL(privileges), sql.Identifier(table), executor))


def main() -> None:
    names = apply()
    print("Migrations applied: " + (", ".join(names) if names else "none pending") + f"; schema version {latest_version()}")


if __name__ == "__main__":
    main()
