"""Business state lives in PostgreSQL, never conversational memory.

The API and worker connect as the runtime role: data access only, bounded by
statement and lock timeouts. Schema changes belong to praxis.migrate.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .migrate import latest_version
from .settings import get_settings


@contextmanager
def database(system: bool = False) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """A runtime connection. Request scope sees no workspace rows until the API sets
    app.user_id and app.workspace_id after its membership check; system scope (worker,
    bootstrap, invitation acceptance) sees every workspace and must be used deliberately."""
    settings = get_settings()
    options = f"-c statement_timeout={settings.db_statement_timeout_ms} -c lock_timeout={settings.db_lock_timeout_ms}"
    if system:
        options += " -c app.scope=system"
    with psycopg.connect(
        settings.database_url.get_secret_value(), row_factory=dict_row, options=options, connect_timeout=settings.db_connect_timeout_seconds
    ) as connection:
        yield connection


def system_database():
    return database(system=True)


def scope_user(connection, user_id) -> None:
    """Transaction-local: lets row policies show this user's own memberships."""
    connection.execute("SELECT set_config('app.user_id', %s, true)", (str(user_id),))


def scope_workspace(connection, workspace_id) -> None:
    """Transaction-local: call only after the caller's membership has been verified."""
    connection.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),))


def schema_status() -> dict[str, int | bool]:
    """Compare the database schema version with the migrations shipped in this build."""
    expected = latest_version()
    with database() as connection:
        row = connection.execute("SELECT COALESCE(max(version),0) AS version FROM schema_versions").fetchone()
    current = row["version"] if row else 0
    return {"expected": expected, "current": current, "ready": current == expected}


def require_current_schema() -> None:
    status = schema_status()
    if not status["ready"]:
        raise RuntimeError(f"Database schema version {status['current']} does not match build version {status['expected']}; run migrations first")
