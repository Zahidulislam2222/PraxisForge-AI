"""Phase 9 (F1–F3): versioned workflow-role prompts ("skills") and their promotion gate.

A version is immutable once stored (body and digest never change). Its state moves:
    candidate --contract tests--> tested --evaluation runner--> evaluated --admin review--> approved
and any non-approved version may be rejected; an approved version is retired when another is
approved, and rejected when it is rolled back (so a second rollback walks further back, never flips). The server enforces every step, so a regressive candidate cannot be
promoted by any client. Exactly one version per role is approved (unique index), and each task
records the digests it ran with (tasks.skill_digests), so rollback never rewrites provenance.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

ROLES = ("coordinator", "researcher", "operator")
EDITABLE = ("tested", "evaluated")


class SkillRefused(Exception):
    """A request the promotion rules do not allow; the message is safe to show."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@lru_cache
def contracts(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if set(data["roles"]) != set(ROLES):
        raise ValueError("Skill contracts must cover exactly the workflow roles")
    return data


def contract_failures(role: str, body: str, contracts_file: Path) -> list[str]:
    spec = contracts(contracts_file)["roles"][role]
    failures = [f"missing required phrase: {phrase}" for phrase in spec["required"] if phrase not in body]
    if len(body) > spec["maxChars"]:
        failures.append(f"longer than {spec['maxChars']} characters")
    return failures


def event(connection, skill_id, actor_id, from_state: str | None, to_state: str, note: str | None = None) -> None:
    connection.execute(
        "INSERT INTO skill_events(skill_id,actor_id,from_state,to_state,note) VALUES(%s,%s,%s,%s,%s)",
        (skill_id, actor_id, from_state, to_state, (note or None) and note[:300]),
    )


def seed(connection, prompts_file: Path) -> int:
    """Version 1 of each role from the shipped prompts, approved, when the role has no versions yet."""
    prompts = json.loads(Path(prompts_file).read_text(encoding="utf-8"))
    connection.execute("SELECT pg_advisory_xact_lock(hashtext('skill-seed'))")
    seeded = 0
    for role in ROLES:
        if connection.execute("SELECT 1 FROM skill_versions WHERE role=%s", (role,)).fetchone():
            continue
        skill_id = uuid4()
        connection.execute(
            "INSERT INTO skill_versions(id,role,version,digest,body,state,tested_at,approved_at) VALUES(%s,%s,1,%s,%s,'approved',now(),now())",
            (skill_id, role, digest(prompts[role]), prompts[role]),
        )
        event(connection, skill_id, None, None, "approved", "seeded from the shipped prompts")
        seeded += 1
    return seeded


def approved(connection) -> dict[str, dict[str, Any]]:
    rows = connection.execute("SELECT id,role,version,digest,body FROM skill_versions WHERE state='approved'").fetchall()
    found = {row["role"]: row for row in rows}
    if set(found) != set(ROLES):
        raise RuntimeError("Every workflow role needs exactly one approved skill version")
    return found


def for_task(connection, override: dict | None, evaluation_enabled: bool) -> dict[str, dict[str, Any]]:
    """The versions a task runs with: the approved map, or pinned candidates on the eval stack only."""
    chosen = approved(connection)
    if not override:
        return chosen
    if not evaluation_enabled:
        raise SkillRefused("Pinned skill versions run only where skill evaluation is enabled")
    for role, skill_id in override.items():
        if role not in ROLES:
            raise SkillRefused("Unknown workflow role")
        row = connection.execute(
            "SELECT id,role,version,digest,body FROM skill_versions WHERE id=%s AND role=%s AND state IN ('tested','evaluated','approved')",
            (UUID(str(skill_id)), role),
        ).fetchone()
        if not row:
            raise SkillRefused("Pinned skill version unavailable")
        chosen[role] = row
    return chosen


def create(connection, role: str, body: str, actor_id, contracts_file: Path) -> dict[str, Any]:
    if role not in ROLES:
        raise SkillRefused("Unknown workflow role", 422)
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("skill|" + role,))
    if connection.execute("SELECT 1 FROM skill_versions WHERE role=%s AND digest=%s", (role, digest(body))).fetchone():
        raise SkillRefused("This exact version already exists")
    parent = connection.execute("SELECT id FROM skill_versions WHERE role=%s AND state='approved'", (role,)).fetchone()
    number = connection.execute("SELECT coalesce(max(version),0)+1 AS n FROM skill_versions WHERE role=%s", (role,)).fetchone()
    failures = contract_failures(role, body, contracts_file)
    state = "rejected" if failures else "tested"
    skill_id = uuid4()
    row = connection.execute(
        "INSERT INTO skill_versions(id,role,version,digest,body,parent_id,state,created_by,tested_at) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='tested' THEN now() END) "
        "RETURNING id,role,version,digest,state,parent_id,created_at,tested_at",
        (skill_id, role, number["n"] if number else 1, digest(body), body, parent["id"] if parent else None, state, actor_id, state),
    ).fetchone()
    event(connection, skill_id, actor_id, None, "candidate")
    event(connection, skill_id, actor_id, "candidate", state, "; ".join(failures) or "contract tests passed")
    return dict(row) | {"contract_failures": failures}


def evaluation_for(connection, skill_id, set_sha256: str, cases: int | None = None) -> dict[str, Any] | None:
    """The recorded result of this version on this set (with exactly `cases` cases when given, else the
    run with the most cases), in the runner's shape, or None."""
    return connection.execute(
        "SELECT set_name AS set,set_sha256,cases,repeats,score::float AS score,run_at FROM skill_evaluations "
        "WHERE skill_id=%s AND set_sha256=%s AND (%s::int IS NULL OR cases=%s::int) ORDER BY cases DESC LIMIT 1",
        (skill_id, set_sha256, cases, cases),
    ).fetchone()


def record_evaluation(connection, skill_id, evaluation: dict[str, Any], actor_id, settings) -> None:
    """Recorded by the administrator from the evaluation runner's result file (known limit: the score is
    submitted, not computed by the server; the run's result file is the evidence). One result per
    version, set and case count, append-only (skill_evaluations; the runtime cannot update or delete
    it), so a baseline can never be lowered, raised or cleared after the fact. A run on the configured
    set must have run every case, or it is refused before it is stored; a partial run recorded before a
    set was configured is kept under its own case count and never blocks the later full run."""
    required = {"set", "set_sha256", "cases", "repeats", "score", "run_at"}
    if set(evaluation) != required or not 0 <= float(evaluation["score"]) <= 1:
        raise SkillRefused("Evaluation record is incomplete", 422)
    # Stored as numeric(6,4): a finer score would be rounded (0.79996 -> 0.8) before the floor check.
    if round(float(evaluation["score"]), 4) != float(evaluation["score"]):
        raise SkillRefused("The score has more than four decimal places", 422)
    if evaluation["set_sha256"] == settings.skill_eval_set_sha256 and int(evaluation["cases"]) != settings.skill_eval_set_cases:
        raise SkillRefused("The evaluation did not run every case of the development set", 422)
    row = connection.execute("SELECT state FROM skill_versions WHERE id=%s FOR UPDATE", (skill_id,)).fetchone()
    if not row or row["state"] not in ("tested", "evaluated", "approved"):
        raise SkillRefused("Only tested, evaluated or approved versions take an evaluation")
    stored = connection.execute(
        "INSERT INTO skill_evaluations(skill_id,set_name,set_sha256,cases,repeats,score,run_at,recorded_by) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (skill_id,set_sha256,cases) DO NOTHING RETURNING id",
        (
            skill_id,
            evaluation["set"],
            evaluation["set_sha256"],
            int(evaluation["cases"]),
            int(evaluation["repeats"]),
            float(evaluation["score"]),
            evaluation["run_at"],
            actor_id,
        ),
    ).fetchone()
    if not stored:
        raise SkillRefused("This version already has an evaluation of this size on this set; results are never overwritten")
    if row["state"] == "tested":
        connection.execute("UPDATE skill_versions SET state='evaluated' WHERE id=%s", (skill_id,))
    event(connection, skill_id, actor_id, row["state"], "evaluated" if row["state"] == "tested" else row["state"], f"score {evaluation['score']}")


def promote(connection, skill_id, expected_digest: str, actor_id, settings) -> dict[str, Any]:
    """The gate (F2): evaluated on the configured dev set (every case), at or above the floor, and not
    worse than the approved version on the same set; bound to the exact digest the reviewer saw."""
    found = connection.execute("SELECT role FROM skill_versions WHERE id=%s", (skill_id,)).fetchone()
    if not found:
        raise SkillRefused("Skill version unavailable", 404)
    # One promotion or rollback per role at a time: a concurrent one waits, then sees the new state.
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("skill|" + found["role"],))
    row = connection.execute("SELECT * FROM skill_versions WHERE id=%s FOR UPDATE", (skill_id,)).fetchone()
    if row["digest"] != expected_digest:
        raise SkillRefused("The version changed since it was reviewed")
    if not settings.skill_eval_set_sha256 or not settings.skill_eval_set_cases:
        raise SkillRefused("The evaluation did not use the configured development set")
    evaluation = evaluation_for(connection, skill_id, settings.skill_eval_set_sha256, settings.skill_eval_set_cases)
    if row["state"] != "evaluated" or not evaluation:
        raise SkillRefused("Only a version evaluated on the configured development set can be promoted")
    if int(evaluation["cases"]) != settings.skill_eval_set_cases:
        raise SkillRefused("The evaluation did not run every case of the development set")
    if float(evaluation["score"]) < settings.skill_promotion_floor:
        raise SkillRefused("The evaluation score is below the promotion floor")
    current = connection.execute("SELECT * FROM skill_versions WHERE role=%s AND state='approved' FOR UPDATE", (row["role"],)).fetchone()
    if current:
        baseline = evaluation_for(connection, current["id"], settings.skill_eval_set_sha256, settings.skill_eval_set_cases)
        if not baseline or int(baseline["cases"]) != settings.skill_eval_set_cases:
            raise SkillRefused("Evaluate the approved version on the same full development set first")
        if float(evaluation["score"]) < float(baseline["score"]):
            raise SkillRefused("The candidate scores lower than the approved version: regression refused")
        connection.execute("UPDATE skill_versions SET state='retired',retired_at=now() WHERE id=%s", (current["id"],))
        event(connection, current["id"], actor_id, "approved", "retired", "replaced")
    connection.execute("UPDATE skill_versions SET state='approved',approved_at=now(),reviewed_by=%s WHERE id=%s", (actor_id, skill_id))
    event(connection, skill_id, actor_id, "evaluated", "approved")
    return {"id": str(skill_id), "role": row["role"], "state": "approved", "replaced": str(current["id"]) if current else None}


def reject(connection, skill_id, actor_id, note: str) -> None:
    row = connection.execute("SELECT state FROM skill_versions WHERE id=%s FOR UPDATE", (skill_id,)).fetchone()
    if not row:
        raise SkillRefused("Skill version unavailable", 404)
    if row["state"] not in EDITABLE:
        raise SkillRefused("Only tested or evaluated versions can be rejected")
    connection.execute("UPDATE skill_versions SET state='rejected' WHERE id=%s", (skill_id,))
    event(connection, skill_id, actor_id, row["state"], "rejected", note)


def rollback(connection, role: str, actor_id) -> dict[str, Any]:
    """Re-approve the most recently retired, previously approved version of the role. The rolled-back
    version becomes rejected (it was found wanting), so repeated rollbacks walk back through history
    instead of flipping between the last two versions."""
    if role not in ROLES:
        raise SkillRefused("Unknown workflow role", 422)
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("skill|" + role,))
    current = connection.execute("SELECT id FROM skill_versions WHERE role=%s AND state='approved' FOR UPDATE", (role,)).fetchone()
    previous = connection.execute(
        "SELECT id FROM skill_versions WHERE role=%s AND state='retired' AND approved_at IS NOT NULL ORDER BY retired_at DESC LIMIT 1 FOR UPDATE",
        (role,),
    ).fetchone()
    if not current or not previous:
        raise SkillRefused("No earlier approved version to roll back to")
    connection.execute("UPDATE skill_versions SET state='rejected',retired_at=now() WHERE id=%s", (current["id"],))
    event(connection, current["id"], actor_id, "approved", "rejected", "rolled back")
    connection.execute("UPDATE skill_versions SET state='approved',approved_at=now(),retired_at=NULL WHERE id=%s", (previous["id"],))
    event(connection, previous["id"], actor_id, "retired", "approved", "rollback")
    return {"role": role, "approved": str(previous["id"]), "rejected": str(current["id"])}
