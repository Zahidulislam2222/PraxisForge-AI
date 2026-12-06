"""Phase 1 foundation: migrations, runtime privileges, readiness and correlation."""

import json
import logging
import sys
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from helpers import check, check_status
from psycopg import errors, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from praxis import migrate
from praxis.db import database, require_current_schema
from praxis.observability import JsonFormatter, accept_request_id
from praxis.settings import get_settings


def test_migrations_are_recorded_with_checksums(migrated):
    expected = migrate.discover()
    with psycopg.connect(migrated.migration_database_url.get_secret_value()) as connection:
        rows = connection.execute("SELECT version,name,checksum FROM schema_versions ORDER BY version").fetchall()
    check([r[0] for r in rows] == [m.version for m in expected], "every shipped migration is recorded once")
    check(all(r[2] == m.checksum for r, m in zip(rows, expected)), "recorded checksums match shipped files")


def test_reapplying_is_a_no_op(migrated):
    check(migrate.apply(migrated) == [], "second run applies nothing")


def test_changed_applied_migration_is_refused(migrated, tmp_path):
    for item in migrate.discover():
        (tmp_path / item.name).write_text(item.text + "\n-- edited after deployment\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="schema drift"):
        migrate.apply(migrated, directory=tmp_path)


def test_bad_migration_file_names_are_refused(tmp_path):
    (tmp_path / "0001_ok.sql").write_text("SELECT 1;")
    (tmp_path / "0003_gap.sql").write_text("SELECT 1;")
    with pytest.raises(RuntimeError, match="contiguous"):
        migrate.discover(tmp_path)


def test_runtime_role_cannot_change_schema(migrated):
    with database() as connection:
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute("CREATE TABLE runtime_should_not_create(id int)")
    with database() as connection:
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute("ALTER TABLE tasks ADD COLUMN runtime_should_not_alter int")
    with database() as connection:
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute("DELETE FROM schema_versions")
    with database() as connection:
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute("TRUNCATE events")


def test_runtime_role_does_not_own_tables(migrated):
    with database() as connection:
        owners = {row["tableowner"] for row in connection.execute("SELECT tableowner FROM pg_tables WHERE schemaname='public'").fetchall()}
    check(owners == {migrated.db_owner_role}, f"tables owned only by the schema owner role, saw {owners}")


def test_schema_mismatch_blocks_startup_and_readiness(client, migrated):
    settings = get_settings()
    check_status(client.get(settings.api_prefix + "/ready"), 200)
    with psycopg.connect(migrated.migration_database_url.get_secret_value(), autocommit=True) as connection:
        connection.execute("INSERT INTO schema_versions(version,name,checksum) VALUES(9999,'future','x')")
    try:
        response = client.get(settings.api_prefix + "/ready")
        check_status(response, 503)
        check(response.json()["status"] == "schema_mismatch", "readiness names the mismatch")
        with pytest.raises(RuntimeError, match="run migrations"):
            require_current_schema()
    finally:
        with psycopg.connect(migrated.migration_database_url.get_secret_value(), autocommit=True) as connection:
            connection.execute("DELETE FROM schema_versions WHERE version=9999")


def test_statement_timeout_bounds_runtime_queries(migrated):
    with database() as connection:
        setting = connection.execute("SHOW statement_timeout").fetchone()
    check(setting is not None and setting["statement_timeout"] != "0", "runtime sessions carry a statement timeout")


def test_request_id_is_echoed_or_minted(client):
    settings = get_settings()
    supplied = "edge-" + uuid4().hex
    check(client.get(settings.api_prefix + "/health", headers={"x-request-id": supplied}).headers["x-request-id"] == supplied, "valid ID kept")
    minted = client.get(settings.api_prefix + "/health", headers={"x-request-id": "bad id\n"}).headers["x-request-id"]
    check(minted != "bad id\n" and len(minted) == 32, "malformed ID replaced")


def test_task_events_carry_the_request_id(owner):
    client, path, headers = owner
    rid = "trace-" + uuid4().hex
    document = client.post(
        path + "/documents",
        headers={**headers, "x-request-id": rid},
        json={"title": "Correlation", "content": "Alex owns the proposal and will send it on Friday afternoon.", "source": "Synthetic notes"},
    )
    check_status(document, 201)
    created = client.post(
        path + "/tasks",
        headers={**headers, "x-request-id": rid, "idempotency-key": str(uuid4())},
        json={
            "request": "Prepare a follow-up for the client about the proposal.",
            "client": "Synthetic client",
            "recipient": "client@example.test",
            "account": "internal-drafts",
            "document_ids": [document.json()["id"]],
        },
    )
    check_status(created, 202)
    detail = client.get(path + "/tasks/" + created.json()["id"]).json()
    queued = [e for e in detail["events"] if e["kind"] == "task.queued"]
    check(queued and queued[0]["detail"]["request_id"] == rid, "queued event joins the request log")


def test_real_request_logs_are_json_without_payloads(client, capsys):
    from praxis import observability

    observability.configure()
    capsys.readouterr()
    query_marker = "querymarker-6d1f2a"
    body_marker = "bodymarker-91c3e4"
    settings = get_settings()
    client.post(
        settings.api_prefix + "/login?token=" + query_marker,
        headers={"origin": settings.origin, "x-request-id": "trace-abcdefgh"},
        json={"email": "nobody@example.test", "password": body_marker},
    )
    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    check(lines, "the request produced log output")
    records = [json.loads(line) for line in lines]
    check(any(r.get("event") == "http.request" and r.get("request_id") == "trace-abcdefgh" for r in records), "request line carries the upstream ID")
    joined = " ".join(lines)
    check(query_marker not in joined and body_marker not in joined and "nobody@example.test" not in joined, "no query, body or email in logs")
    check(accept_request_id(None) != accept_request_id(None), "minted IDs are unique")


def test_exception_logs_keep_only_the_class():
    try:
        raise ValueError("customer@example.test leaked in a message")
    except ValueError:
        record = logging.LogRecord("praxis.api", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    line = json.loads(JsonFormatter().format(record))
    check(line["error"] == "ValueError" and "customer@example.test" not in json.dumps(line), "exception text never logged")


def test_unhandled_errors_return_the_request_id(client):
    from praxis.api import app

    def boom():
        raise RuntimeError("customer@example.test")

    app.add_api_route("/api/test-boom", boom)
    try:
        response = client.get("/api/test-boom", headers={"x-request-id": "trace-boom-123"})
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/api/test-boom"]
    check_status(response, 500)
    check(response.headers.get("x-request-id") == "trace-boom-123", "500 responses carry the correlation ID")
    check("customer@example.test" not in response.text, "500 body is generic")


def test_runtime_cannot_erase_the_spend_ledger(migrated):
    with database() as connection:
        with pytest.raises(errors.InsufficientPrivilege):
            connection.execute("DELETE FROM inference_spend")


def test_runtime_cannot_rewrite_the_access_audit_trail(migrated):
    for statement in ["UPDATE audit_log SET action='x'", "DELETE FROM audit_log", "TRUNCATE audit_log"]:
        with database() as connection:
            with pytest.raises(errors.InsufficientPrivilege):
                connection.execute(statement)


def test_upgrade_from_version_three_renames_member_roles(migrated, tmp_path):
    """A version-3 database with a legacy 'member' row upgrades cleanly to the four roles."""
    name = "praxis_upgrade_" + uuid4().hex[:12]
    admin_url = migrated.migration_database_url.get_secret_value()
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        parts = urlsplit(admin_url)
        target = migrated.model_copy(update={"migration_database_url": SecretStr(urlunsplit(parts._replace(path="/" + name)))})
        for item in migrate.discover()[:3]:
            (tmp_path / item.name).write_text(item.text, encoding="utf-8")
        check(len(migrate.apply(target, directory=tmp_path)) == 3, "version 3 baseline applied")
        user, space = uuid4(), uuid4()
        with psycopg.connect(target.migration_database_url.get_secret_value()) as connection:
            connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,'legacy@example.test','x')", (user,))
            connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,'Legacy')", (space,))
            connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,'member')", (user, space))
        check(migrate.apply(target) == [m.name for m in migrate.discover()[3:]], "remaining migrations applied")
        with psycopg.connect(target.migration_database_url.get_secret_value()) as connection:
            role = connection.execute("SELECT role FROM members WHERE user_id=%s", (user,)).fetchone()
        check(role is not None and role[0] == "operator", "legacy member became operator")
    finally:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def test_upgrade_from_version_five_keeps_documents_and_backfills_their_chunks(migrated, tmp_path):
    """Migration 0006 on a version-5 database with a document: pgvector, ACL defaults, then chunking."""
    from praxis import knowledge

    name = "praxis_upgrade_" + uuid4().hex[:12]
    admin_url = migrated.migration_database_url.get_secret_value()
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        parts = urlsplit(admin_url)
        target = migrated.model_copy(update={"migration_database_url": SecretStr(urlunsplit(parts._replace(path="/" + name)))})
        for item in migrate.discover()[:5]:
            (tmp_path / item.name).write_text(item.text, encoding="utf-8")
        check(len(migrate.apply(target, directory=tmp_path)) == 5, "version 5 baseline applied")
        user, space, document = uuid4(), uuid4(), uuid4()
        text = "Legacy notes written before chunking existed. " * 60
        with psycopg.connect(target.migration_database_url.get_secret_value()) as connection:
            connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,'legacy@example.test','x')", (user,))
            connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,'Legacy')", (space,))
            connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,'owner')", (user, space))
            connection.execute(
                "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash) VALUES(%s,%s,'Legacy',%s,'s',1,%s)",
                (document, space, text, "a" * 64),
            )
        check(migrate.apply(target) == [m.name for m in migrate.discover()[5:]], "migration 0006 applied")
        with psycopg.connect(target.migration_database_url.get_secret_value(), row_factory=dict_row) as connection:
            row = connection.execute("SELECT allowed_roles,media_type FROM documents WHERE id=%s", (document,)).fetchone()
            check(
                row["allowed_roles"] == ["owner", "operator", "approver", "auditor"] and row["media_type"] == "text/plain",
                "existing documents stay readable by every role",
            )
            check(knowledge.chunk_pending(connection, get_settings()) == 1, "the pre-0006 document is backfilled")
            check(
                connection.execute("SELECT count(*) AS n FROM document_chunks WHERE document_id=%s", (document,)).fetchone()["n"] > 1, "chunks stored"
            )
    finally:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def test_the_deletion_ledger_applies_to_a_version_five_rollback_copy(migrated, tmp_path):
    """Release rollback swaps in a schema-5 copy: deletions made after its backup must still apply
    there with the shared ledger SQL (no chunks, tombstones or episode expiry in that schema)."""
    from praxis import tombstones

    name = "praxis_rollback_" + uuid4().hex[:12]
    admin_url = migrated.migration_database_url.get_secret_value()
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        parts = urlsplit(admin_url)
        target = migrated.model_copy(update={"migration_database_url": SecretStr(urlunsplit(parts._replace(path="/" + name)))})
        for item in migrate.discover()[:5]:
            (tmp_path / item.name).write_text(item.text, encoding="utf-8")
        check(len(migrate.apply(target, directory=tmp_path)) == 5, "version 5 schema")
        user, space, document, kept, task = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        with psycopg.connect(target.migration_database_url.get_secret_value(), row_factory=dict_row) as connection:
            connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,'rollback@example.test','x')", (user,))
            connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,'Rollback')", (space,))
            connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,'owner')", (user, space))
            for doc, text in ((document, "Deleted after the backup was taken."), (kept, "Still wanted.")):
                connection.execute(
                    "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash) VALUES(%s,%s,'Doc',%s,'s',1,%s)",
                    (doc, space, text, "a" * 64),
                )
            connection.execute(
                "INSERT INTO tasks(id,workspace_id,owner_id,idempotency_key,input_hash,request,status) VALUES(%s,%s,%s,'k',%s,%s,'completed')",
                (task, space, user, "h" * 64, json.dumps({"request": "x"})),
            )
            connection.execute(
                "INSERT INTO episodes(id,workspace_id,task_id,summary,source_ids) VALUES(%s,%s,%s,'Quotes the deleted text.',%s)",
                (uuid4(), space, task, Jsonb([str(document)])),
            )
            connection.execute(
                "INSERT INTO commitments(id,task_id,workspace_id,description,source_ids) VALUES(%s,%s,%s,'Follow up',%s)",
                (uuid4(), task, space, Jsonb([str(document)])),
            )
            record = {
                "document_id": str(document),
                "workspace_id": str(space),
                "content_hash": "a" * 64,
                "deleted_by": str(user),
                "deleted_at": "2026-12-06T10:00:00+00:00",
            }
            counts = tombstones.apply(connection, [record])
            rows = {str(r["id"]): r for r in connection.execute("SELECT id,active,content FROM documents").fetchall()}
            summary = connection.execute("SELECT summary FROM episodes").fetchone()["summary"]
            left = connection.execute("SELECT count(*) AS n FROM commitments").fetchone()["n"]
        check(
            counts == {"records": 1, "documentsErased": 1, "episodesExpired": 1, "commitmentsRemoved": 1},
            f"the older schema gets the parts it has: {counts}",
        )
        check(not rows[str(document)]["active"] and rows[str(document)]["content"] == "", "the deleted text is gone")
        check(rows[str(kept)]["active"] and rows[str(kept)]["content"], "other documents are untouched")
        check(summary == "" and left == 0, "derived memory is gone too")
    finally:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.mark.parametrize("stored", ["", "no-separator", ":only-key", "only-salt:", "synthetic-hash"])
def test_malformed_stored_password_is_a_failed_check_not_an_error(stored):
    from praxis.security import password_hash, verify_password

    check(verify_password("any password", stored) is False, f"malformed {stored!r} rejected without raising")
    good = password_hash("correct horse")
    check(verify_password("correct horse", good) and not verify_password("wrong", good), "well-formed hashes still verify")
