"""Real PostgreSQL integration fixtures. Refuse every database except the disposable QA name.

Two identities, as in production: the migration identity owns the schema and
creates the runtime login for this disposable database; the application under
test connects only as the runtime role.
"""

from urllib.parse import unquote, urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from praxis import migrate
from praxis.settings import get_bootstrap_settings, get_migration_settings, get_settings

QA_DATABASE = "/praxis_qa"
# Synthetic password for the disposable executor login (Phase 5); never used outside praxis_qa.
EXECUTOR_TEST_PASSWORD = "test-only-executor-password"


def executor_url(runtime_url: str, role: str) -> str:
    """The runtime URL with the executor login in place of the runtime login."""
    parts = urlsplit(runtime_url)
    host = parts.hostname or ""
    netloc = role + ":" + EXECUTOR_TEST_PASSWORD + "@" + host + (":" + str(parts.port) if parts.port else "")
    return parts._replace(netloc=netloc).geturl()


def _require_disposable(url: str) -> None:
    if urlsplit(url).path != QA_DATABASE:
        raise RuntimeError("Integration tests require the disposable praxis_qa database")


@pytest.fixture(scope="session")
def migrated():
    settings, migration = get_settings(), get_migration_settings()
    runtime_url = settings.database_url.get_secret_value()
    _require_disposable(runtime_url)
    _require_disposable(migration.migration_database_url.get_secret_value())
    parts = urlsplit(runtime_url)
    if unquote(parts.username or "") != migration.db_runtime_role:
        raise RuntimeError("Runtime URL must log in as the configured runtime role")
    with psycopg.connect(migration.migration_database_url.get_secret_value(), autocommit=True) as connection:
        if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (migration.db_runtime_role,)).fetchone():
            connection.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                    sql.Identifier(migration.db_runtime_role), sql.Literal(unquote(parts.password or ""))
                )
            )
        connection.execute(sql.SQL("GRANT CONNECT ON DATABASE praxis_qa TO {}").format(sql.Identifier(migration.db_runtime_role)))
        if migration.db_executor_role:
            if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (migration.db_executor_role,)).fetchone():
                connection.execute(
                    sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                        sql.Identifier(migration.db_executor_role), sql.Literal(EXECUTOR_TEST_PASSWORD)
                    )
                )
            connection.execute(sql.SQL("GRANT CONNECT ON DATABASE praxis_qa TO {}").format(sql.Identifier(migration.db_executor_role)))
    migrate.apply(migration)
    return migration


def reset_business_data(migration) -> None:
    # TRUNCATE is a migration-identity privilege; the runtime role is never granted it.
    with psycopg.connect(migration.migration_database_url.get_secret_value(), autocommit=True) as connection:
        connection.execute("TRUNCATE users,workspaces,login_attempts,assistant_requests,inference_spend,alerts,assistant_feedback CASCADE")


@pytest.fixture
def client(migrated):
    reset_business_data(migrated)
    from praxis.api import app

    with TestClient(app, base_url=get_settings().origin) as instance:
        yield instance


@pytest.fixture
def owner(client):
    settings = get_settings()
    bootstrap = get_bootstrap_settings()
    response = client.post(
        settings.api_prefix + "/login",
        headers={"origin": settings.origin},
        json={"email": bootstrap.admin_email, "password": bootstrap.admin_password.get_secret_value()},
    )
    if response.status_code != 200:
        raise RuntimeError("Fixture owner login failed")
    session = client.get(settings.api_prefix + "/session").json()
    headers = {"origin": settings.origin, "x-csrf-token": session["csrf"]}
    path = settings.api_prefix + "/workspaces/" + session["workspaces"][0]["id"]
    return client, path, headers


@pytest.fixture
def admin(client):
    """The bootstrap owner with two-step sign-in on, and their first workspace (shared by identity and batch tests)."""
    from test_identity import enable_mfa, sign_in

    bootstrap = get_bootstrap_settings()
    headers = sign_in(client, bootstrap.admin_email, bootstrap.admin_password.get_secret_value())
    secret = enable_mfa(client, headers)
    workspace = client.get("/api/session").json()["workspaces"][0]["id"]
    return client, headers, workspace, secret
