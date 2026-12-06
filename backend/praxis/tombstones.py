"""Deletion records that outlive a backup restore (Phase 4, criterion A5).

A restored backup taken before a deletion brings the deleted text back with no tombstone. The
records are therefore exported (ids and content hashes only, never text) and kept beside the
backups, then re-applied to the restored database before it serves traffic:

    python -m praxis.tombstones export > tombstones.json      (from the database being replaced)
    python -m praxis.tombstones apply tombstones.json          (on the restored database)

Applying is idempotent: chunks go, the text is emptied, memory derived from the document expires
(commitments go) and the tombstone is recorded again. The backup helper writes the export beside
every backup and the restore helper applies it before a restored database is promoted.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import ledger
from .db import system_database

EXPORT_SQL = "SELECT document_id,workspace_id,content_hash,deleted_by,deleted_at FROM deletion_tombstones ORDER BY deleted_at,document_id"


def export(connection) -> list[dict[str, Any]]:
    return [
        {
            "document_id": str(row["document_id"]),
            "workspace_id": str(row["workspace_id"]),
            "content_hash": row["content_hash"],
            "deleted_by": str(row["deleted_by"]),
            "deleted_at": row["deleted_at"].isoformat(),
        }
        for row in connection.execute(EXPORT_SQL).fetchall()
    ]


def apply(connection, records: list[dict[str, Any]]) -> dict[str, int]:
    """Erase every recorded document that exists in this database (the shared ledger statement)."""
    connection.execute(ledger.RESET)
    connection.execute(ledger.PARAMETER_LOAD, {"ledger": json.dumps(ledger.valid(records))})
    connection.execute(ledger.APPLY)
    counts = {row["name"]: row["n"] for row in connection.execute(ledger.RESULT).fetchall()}
    connection.execute(ledger.RESET)
    return {"records": len(records)} | counts


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "export":
        with system_database() as connection:
            print(json.dumps(export(connection), indent=2))
        return
    if len(sys.argv) == 3 and sys.argv[1] == "apply":
        records = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise SystemExit("Expected a list of tombstone records")
        with system_database() as connection:
            print(json.dumps(apply(connection, records)))
        return
    raise SystemExit("usage: python -m praxis.tombstones export | apply FILE")


if __name__ == "__main__":
    main()
