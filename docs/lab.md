# Engineering lab

An on-demand local stack for experiments, evaluations, load tests and drills ([deploy/lab/compose.yaml](../deploy/lab/compose.yaml), Compose project `praxisforge-lab`). It has its own database, synthetic data only, the local model, and no connector or provider access. Values are either the public example (`backend/.env.public.example`) or lab-only literals in the compose file; it reads no private file.

## Prerequisites

1. **Static site:** `npm ci && npm run build` (the lab web server serves `out/`).
2. **A local core image.** List the tags with `docker images praxisforge-core`, or build one: `python3 scripts/prepare-core-build.py` writes the context to the `outputDirectory` in `config/core-build.json` (for example `build/core-10`). Build from that folder with the `PYTHON_IMAGE` build argument taken from its `build-manifest.json` ([configuration](configuration.md)). Export the tag. Compose needs it for every command, including `ps`, `logs` and `down`:

   ```sh
   export PRAXIS_LAB_CORE_IMAGE=praxisforge-core:<tag>
   ```

3. **Model weights:** the external volume `praxis-ret-eval-models`, prepared once as in [backend/evals/README.md](../backend/evals/README.md). The lab mounts it read-only.

## Start, check, stop

```sh
docker compose -f deploy/lab/compose.yaml up -d --wait      # web on http://127.0.0.1:18490
curl -s http://127.0.0.1:18490/api/health                   # {"status":"ok"}
docker compose -f deploy/lab/compose.yaml down -v           # discard the lab database
```

The one-shot `migrate` service applies migrations before the API starts. A second `up` reports "none pending".

**Isolation check.** Render the configuration with `docker compose -f deploy/lab/compose.yaml config --format json > lab.json`, then run `python deploy/lab/check_isolation.py lab.json <private env file> [...]`. Pass the private env files whose values must never appear in the lab: the production release env and the evaluation env, from the owner's private recovery store. The check compares hashes only and prints no value. It refuses to run without at least one file. Someone without the private files can still check networks, mounts and ports by passing a scratch file containing one `NAME=value` line, but must say the value comparison was not done.

## Accounts

| Account                      | How it exists                                                                                                                                                                          | Notes                                                                                                                                                                                                                                                                                   |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `lab-admin@example.test`     | Bootstrapped from the compose file (lab-only password there)                                                                                                                           | Platform administrator and owner of the first workspace. Once someone turns on two-step sign-in, login returns `mfa_required` and needs that authenticator or a recovery code ([api.md](api.md)). Without either, run `down -v` and start again: never reset two-step sign-in in place. |
| `lab-load-NNNN@example.test` | `docker compose -f deploy/lab/compose.yaml exec -T -e LOAD_USERS=500 -e LOAD_PASSWORD=<lab-only value> api python - < deploy/lab/load_seed.py` (refuses any database but `praxis_lab`) | Operators in the admin's workspace, not administrators. Used by the load test (`deploy/lab/load_test.py`) and the lifecycle drill.                                                                                                                                                      |

## Connections

`PRAXIS_CONNECTORS_ENABLED` is `false` in the lab, and the lab runs no executor or simulator. The Connections tab and `GET …/connections` report `enabled: false`, even though `/api/capabilities` lists every connector kind the code knows. Connector behaviour is tested by the automated suite ([deploy/test/compose.yaml](../deploy/test/compose.yaml)), which runs the self-hosted simulator (`simulator-mail`, `simulator-crm`). Real Gmail, Drive and Telegram connections exist only in production, with owner-controlled accounts ([integrations](integrations.md)).

## Queue

The lab runs one worker. Tasks are claimed fairly between workspaces but in submission order within one, and each model call takes minutes on a CPU. A new task can therefore wait behind every earlier one. Check the queue depth in the Health tab (`GET /api/workspaces/{w}/health`) before concluding a task is stuck ([operations](operations.md#stuck-or-failed-tasks)).

## Restore in the lab

The encrypted backup helper accepts only Compose projects named `praxisforge-core*` ([disaster recovery](disaster-recovery.md#runnable-procedure)), so it refuses `praxisforge-lab`. To prove a lab restore, take a plain dump into a throwaway container with no network:

```sh
docker compose -f deploy/lab/compose.yaml exec -T db pg_dump -U praxis_lab_owner -Fc praxis_lab > lab.pgdump
docker run -d --name lab-restore --network none -e POSTGRES_PASSWORD=<throwaway> praxisforge-db:pg18.7-pgvector0.8.7
# create the lab roles (deploy/core/init-database.sh) and the vector extension, then:
docker exec -i lab-restore pg_restore -U postgres -d <new database> --no-owner < lab.pgdump
```

Compare row counts or hashes per business table, then apply the deletion ledger (`python -m praxis.tombstones export` from the source, `apply FILE` on the copy). Lab data is synthetic, but delete the plain dump and remove the container afterwards anyway.

## Rolling back locally

An older image refuses a newer schema. For example, core 09 against a schema 10 database stops with "Database schema version 10 does not match build version 8; run migrations first". Migrations only move forward, so swapping the image back is not a rollback. To roll back past a migration:

1. restore a copy taken **before** the upgrade into a new database or volume;
2. start the older image against it (`PRAXIS_LAB_CORE_IMAGE=<old tag>`);
3. apply the deletion ledger from the newer database, so deleted text does not return.

Production rollback (`rollback_site`, `restore_core` in the owner's release helper) runs only against the server and only with the owner's authorization ([deployment](deployment.md)). Never point it at the lab.
