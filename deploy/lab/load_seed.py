"""Phase 7 D10: seed the LAB database with synthetic load-test accounts (lab only).

Runs inside the lab api container, which has the lab-only owner connection (deploy/lab/compose.yaml):
    docker compose -f deploy/lab/compose.yaml exec -T -e LOAD_USERS=500 -e LOAD_PASSWORD=<lab-only value> \
        api python - < deploy/lab/load_seed.py

Creates lab-load-NNNN@example.test (reserved test domain) as operators of the administrator's first
workspace, all with the same lab-only password, hashed once. Idempotent. It refuses to run against any
database other than the lab's own `praxis_lab`.
"""

import os

import psycopg

from praxis.security import password_hash

LAB_DATABASE = "praxis_lab"

users = int(os.environ.get("LOAD_USERS", "500"))
if not 1 <= users <= 2000:
    raise SystemExit("LOAD_USERS must be between 1 and 2000")
hashed = password_hash(os.environ["LOAD_PASSWORD"])
with psycopg.connect(os.environ["PRAXIS_MIGRATION_DATABASE_URL"]) as connection:
    database = connection.execute("SELECT current_database()").fetchone()
    if not database or database[0] != LAB_DATABASE:
        raise SystemExit("Refused: this is not the lab database")
    workspace = connection.execute(
        "SELECT m.workspace_id FROM members m JOIN users u ON u.id=m.user_id JOIN workspaces w ON w.id=m.workspace_id "
        "WHERE u.is_admin ORDER BY w.created_at LIMIT 1"
    ).fetchone()
    if not workspace:
        raise SystemExit("The lab administrator has no workspace yet (start the api once first)")
    for number in range(users):
        email = f"lab-load-{number:04d}@example.test"
        row = connection.execute(
            "INSERT INTO users(id,email,password_hash) VALUES(gen_random_uuid(),%s,%s) "
            "ON CONFLICT (email) DO UPDATE SET password_hash=EXCLUDED.password_hash RETURNING id",
            (email, hashed),
        ).fetchone()
        if row is None:
            raise SystemExit("Could not create " + email)
        connection.execute(
            "INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,'operator') ON CONFLICT DO NOTHING",
            (row[0], workspace[0]),
        )
print({"seededUsers": users, "workspace": str(workspace[0])})
