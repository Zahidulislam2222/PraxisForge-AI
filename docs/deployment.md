# Deployment and release integrity

## Supported model

The release uses a static Next.js export, same-origin reverse proxy and five core Compose services: PostgreSQL, local inference, API, worker and core web. A separate static website release can preserve the existing API route. Database/model/worker stay private; public ingress binds loopback behind a TLS edge. This describes a self-hosted operating model, not a managed hosting promise.

Public templates are in `deploy/core/`, `deploy/site/` and `deploy/`. Copy `deploy/site/runtime.example.json` to the ignored `runtime.json` and configure installation-specific values. Do not treat fictional paths, ports, networks or example credentials as allocations. Inventory actual listeners, routes, Docker networks, available RAM/disk and resource ownership before choosing them.

The backend Dockerfile requires a verified Hermes archive in its build context and an explicit Python image argument from `config/core-runtime.json`. Use `python3 scripts/prepare-core-build.py` to assemble the public allowlisted context; read its generated manifest and build a new local image tag from that context. Database/model/web images are digest-pinned through deployment settings. Build/pull preparation happens before activation; templates use `pull_policy: never`. Model bootstrap temporarily permits weight download, then removes that network before worker execution.

## Local-first release sequence

1. **Freeze and reconcile.** Snapshot the live files, running images, source manifests, configuration and data fingerprints for the affected project. Compare with local. Reconcile newer live changes locally before proceeding. Record unrelated shared resources that must remain untouched.
2. **Prepare locally.** Change source/configuration locally; run tests, type/lint/security/dependency checks and a fresh review. Produce the export, generated CSP, backend image and source provenance. Rehearse Compose configuration and actual startup.
3. **Seal a unique bundle.** Include matching static assets, generated headers, resolved templates, private settings and content hashes. Refuse an existing release identifier instead of replacing it. Protect private settings and keep them out of the public repository.
4. **Stage without routing traffic.** Transfer the immutable artifact, verify every remote hash and expected image/source identity, validate rendered configuration and start the candidate on its own verified loopback listener. Preserve the previous healthy release.
5. **Publish narrowly.** Validate the complete candidate proxy configuration before installing the project's route. Change only its owned route. Preserve unrelated routing/DNS. If proxy reload fails, restore only the route this release owns; do not perform broad shared-service cleanup.
6. **Verify actual runtime.** Check origin TLS, public HTTPS, all public routes, API health/session behavior, cookies/security headers, network isolation, actual container identities, image/model provenance and local/live file parity. Exercise browser functionality and recovery before declaring the supported release accepted.

Use an unchanged explicit Compose project name and the same bundle's Compose and environment files for every command. Mixing a candidate environment with an older Compose file can recreate the wrong services. A healthy container is only one check; it does not establish correct business state or action semantics.

## Database migrations and identities

Schema changes ship as numbered files in `backend/migrations/` and run as the one-shot `migrate` service before the API and worker start; both refuse to start when the database version differs from the build. Three identities are kept apart:

| Identity           | Holds                                                                                                                                             | Used by                                                                                                              |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Migration identity | Superuser, or a role that may create roles and change table ownership                                                                             | `migrate` only, from a private `deploy/core/migration.env` that is git-ignored and never mounted into other services |
| Schema owner       | `NOLOGIN` role that owns every table                                                                                                              | Nobody logs in as it                                                                                                 |
| Runtime role       | Select, insert, update and delete; no DDL, no `TRUNCATE`, no writes to migration history, no deletes from the spend ledger, append-only audit log | API and worker                                                                                                       |

Create `migration.env` on the server with `PRAXIS_MIGRATION_DATABASE_URL` (the migration identity), `PRAXIS_DB_OWNER_ROLE`, `PRAXIS_DB_RUNTIME_ROLE` (the existing application login) and `PRAXIS_MIGRATION_LOCK_TIMEOUT_MS`, restricted to the deploying user. Take an encrypted backup before the first run against an existing database: adopting the baseline transfers table ownership from the application login to the schema owner. A changed checksum on an applied migration stops the run; fix forward with a new migration instead of editing history.

### Upgrading to schema version 4 (roles and workspace isolation)

Version 4 turns on row-level security. The API from before version 4 does not set the per-request workspace scope, so after the migration it would read no rows at all. It fails closed and leaks nothing, but it stops working. The new API also refuses to start against an older schema. That means one ordering and one consequence:

1. Stop the API and worker, and confirm no task is running.
2. Take the encrypted backup and prove it restores into a separate database.
3. Run `migrate`, then start the new API and worker.
4. The production secrets must include a real `PRAXIS_MFA_KEY` (32 random bytes, URL-safe base64), stored with the other recovery secrets. The all-zero example key is refused when secure cookies are on. Losing this key disables every enrolled authenticator, though recovery codes still work. To rotate it, set the old value as `PRAXIS_MFA_PREVIOUS_KEY` for one release: each secret is re-sealed under the new key the next time it is used.

Rolling back past version 4 needs the backup from step 2, restored as a new database. The old image cannot run on the new schema, and the migration renames `member` roles to `operator`.

### Knowledge and embeddings (schema version 6)

- **Document size.** The request contract accepts up to 100,000 characters so that a larger upload reaches the handler; `PRAXIS_MAX_DOCUMENT_CHARS` (at most 100,000) is the limit that applies, and every refusal, an unaccepted media type included, is written to the audit log.
- **Embedding failures.** The idle worker embeds chunks in small batches. An outage of the model service (no connection, timeout, 5xx) counts against no chunk. A chunk the service itself rejects is counted per model, and after `PRAXIS_EMBEDDING_MAX_ATTEMPTS` it stays keyword-only instead of blocking the queue. A new embedding model starts with fresh attempts. After fixing the cause, an operator re-queues a chunk with `UPDATE document_chunks SET embed_failures = 0 WHERE id = '<chunk id>';` through the migration identity.
- **Known limit: one vector index for all workspaces.** The HNSW index covers every workspace. Search applies the workspace and role filters during the scan (`hnsw.iterative_scan = relaxed_order`), but pgvector stops after `hnsw.max_scan_tuples` index entries. In a large database, a small workspace can therefore get no semantic matches. Search then falls back to keyword ranking, and permissions are unaffected. The scale check used one workspace with 300 documents, so this has not been measured across many workspaces. Trigger for action: a workspace whose hybrid search returns no semantic matches while its chunks are embedded. Remedies, to measure first: raise `hnsw.max_scan_tuples` for search, or partition the index by workspace.

### External actions (schema version 7)

- **Three logins.** The migration identity owns the schema; the runtime role (API and worker) has no privilege on `action_executions` and cannot write `action_events`; the executor role (`PRAXIS_DB_EXECUTOR_ROLE`) may read members and actions, move actions along executor transitions, and write executions. The database tells the executor apart by that privilege, so a mistaken grant changes who may move actions: keep `migrate.EXECUTOR_GRANTS` and `RESTRICTED_TABLES` as they are.
- **Executor login on an existing volume.** `init-database.sh` creates the executor login only on an empty volume. On an older database the release script creates it from the db container's own `EXECUTOR_DB_USER` and `EXECUTOR_DB_PASSWORD` before migrating; the migration refuses to run when the configured executor role is missing. Without that script (for example from a fresh clone), run the same step by hand inside the db container, where both values are already in the environment, so no secret is typed or passed as an argument: `psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`, then `\getenv u EXECUTOR_DB_USER`, `\getenv p EXECUTOR_DB_PASSWORD`, `SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'u', :'p') \gexec` and `SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'u') \gexec`. Then run the migration.
- **One executor.** Run exactly one executor container. Its claim lease assumes no second instance shares its executor id; a second instance could take over an action whose call is still in flight. Its health check (`python -m praxis.executor health`) fails when the executor has not written its heartbeat within one poll plus one lease plus 30 seconds.
- **Credentials.** Only `executor.env` holds `PRAXIS_EXECUTOR_DATABASE_URL` and `PRAXIS_CONNECTOR_TOKEN`; `simulator.env` holds the token for its own check and no database login. The release environment script generates both secrets once and refuses the public example values.
- **Networks.** The executor joins `private` and `actions`; the simulator joins only `actions`, an internal network. The API and worker are not on `actions`, so they have no route to the provider. The release proves this from inside each container.
- **Pause.** Set `PRAXIS_EXECUTOR_PAUSED=true` in `executor.env` and recreate the executor: it stops claiming and contacting the provider (and stops connector consent, disconnect and sync work); owner alert notifications to paired Telegram chats still go out. Approvals, reservations and receipts stay in the database; resuming continues where it stopped.
- **Uncertain outcomes.** A timeout or 5xx after a possible send becomes `outcome_unknown`; the executor asks the provider about the idempotency key every `PRAXIS_EXECUTOR_RECONCILE_SECONDS` and, after `PRAXIS_EXECUTOR_RECONCILE_ATTEMPTS` unanswered checks, refers the action to a person (the console's uncertain queue). Nothing is resent automatically. A "no record" answer is final only after the reconcile interval, which must be at least the provider timeout.
- **Known limit: late delivery.** If a request is still in flight when the provider reports "no record", the action is marked failed and the late effect is not detected. The reconcile interval bounds this window; the simulator cannot produce it.
- **Providers.** Schema 7 (core 08, Phase 5) introduced the executor with only the self-hosted simulator; it sends nothing, and its journal (volume `simulator`) records every effect by idempotency key. Release 09 (Phase 6) added Gmail, Drive and Telegram behind the same executor, with egress only to allowlisted provider hosts ([integrations](integrations.md)).

## Rollback

Keep the previous compatible bundle, headers, images and private configuration. Route rollback can return to a healthy static release while preserving backend data. Backend rollback requires migration and settings compatibility, lease fencing and action reconciliation. Do not roll an older database over newer approved records or assume routing rollback reverses an action.

Rolling back to core07 (schema 5) stops and removes the executor and simulator containers first. Action rows, idempotency reservations and receipts stay in the database (and in the retained failed database after a restore swap); the simulator journal volume stays. A sent action cannot be unsent by any rollback.

No destructive volume removal belongs in ordinary rollback. A restored database is first a separate recovery target. Preserve evidence of failed releases, and verify the rollback's actual files/runtime after routing it. Full host replacement and continuous recovery objectives remain distinct work; see [disaster recovery](disaster-recovery.md).

## Reference documentation

[Docker Compose production guidance](https://docs.docker.com/compose/how-tos/production/), [Compose service reference](https://docs.docker.com/reference/compose-file/services/), [Next.js static exports](https://nextjs.org/docs/app/guides/static-exports), [Caddy configuration workflow](https://caddyserver.com/docs/running).
