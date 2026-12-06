"""Phase 9 (F5): the relationships view respects workspaces, document roles and deletions."""

from __future__ import annotations

import json
from uuid import uuid4

from helpers import check, check_status
from test_identity import browser, invite_and_join, sign_in

from praxis.db import system_database


def add(client, headers, workspace, title):
    created = client.post(f"/api/workspaces/{workspace}/documents", headers=headers, json={"title": title, "content": "Synthetic notes: Robin will send the plan.", "source": "Synthetic"})
    check_status(created, 201)
    return created.json()["id"]


def queue(client, headers, workspace, documents, name="Harbour Bakery"):
    created = client.post(
        f"/api/workspaces/{workspace}/tasks",
        headers={**headers, "idempotency-key": str(uuid4())},
        json={"request": "Prepare the follow-up draft from the shared notes.", "client": name, "recipient": "robin@example.test", "account": "internal-drafts", "document_ids": documents},
    )
    check_status(created, 202)
    return created.json()["id"]


def commit(task_id, workspace, description, sources):
    with system_database() as connection:
        connection.execute(
            "INSERT INTO commitments(id,task_id,workspace_id,description,source_ids) VALUES(%s,%s,%s,%s,%s)",
            (uuid4(), task_id, workspace, description, json.dumps(sources)),
        )


def test_relationships_link_clients_tasks_commitments_and_documents(admin):
    client, headers, workspace, _ = admin
    open_doc, private_doc, gone_doc = (add(client, headers, workspace, title) for title in ("Open notes", "Owner notes", "Removed notes"))
    task = queue(client, headers, workspace, [open_doc, private_doc, gone_doc])
    commit(task, workspace, "Robin sends the plan by Friday", [open_doc, private_doc])
    with system_database() as connection:
        connection.execute("UPDATE documents SET allowed_roles=ARRAY['owner'] WHERE id=%s", (private_doc,))
        connection.execute("UPDATE documents SET deleted_at=now() WHERE id=%s", (gone_doc,))
    other = client.post("/api/workspaces", headers=headers, json={"name": "Other client"}).json()["id"]
    queue(client, headers, other, [add(client, headers, other, "Elsewhere")], name="Other Co")

    seen = client.get(f"/api/workspaces/{workspace}/relationships", headers=headers)
    check_status(seen, 200)
    body = seen.json()
    check([item["name"] for item in body["clients"]] == ["Harbour Bakery"], "only this workspace's clients")
    entry = body["clients"][0]["tasks"][0]
    check(entry["id"] == task and set(entry["documentIds"]) == {open_doc, private_doc}, "deleted documents are not linked")
    check(entry["commitments"][0]["sourceIds"] == [open_doc, private_doc], "commitments keep their visible sources")

    email, password = invite_and_join(admin, "auditor")
    with browser() as auditor:
        auditor_headers = sign_in(auditor, email, password)
        limited = auditor.get(f"/api/workspaces/{workspace}/relationships", headers=auditor_headers).json()
        task_view = limited["clients"][0]["tasks"][0]
        check(private_doc not in limited["documents"] and task_view["documentIds"] == [open_doc], "role-restricted documents are hidden")
        check(task_view["commitments"][0]["sourceIds"] == [open_doc], "hidden sources are not revealed through commitments")
        check_status(auditor.get(f"/api/workspaces/{other}/relationships", headers=auditor_headers), 404)
