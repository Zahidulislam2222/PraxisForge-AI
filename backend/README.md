# PraxisForge control plane

The backend owns authenticated workspace knowledge, durable task state, fenced worker execution, exact approvals, commitments, receipts and episodic records. Hermes supplies bounded planning and drafting; it receives neither business database credentials nor authority to commit actions.

Read the [architecture](../docs/architecture.md), [API](../docs/api.md), [configuration](../docs/configuration.md) and [threat model](../docs/security-threat-model.md) before exposing a deployment.

## Components

| Module                             | Responsibility                                                                            |
| ---------------------------------- | ----------------------------------------------------------------------------------------- |
| `praxis/api.py`                    | Authentication, authorization, knowledge/tasks, approval transaction, health/capabilities |
| `praxis/worker.py`                 | PostgreSQL claiming, fenced leases, role progression, cancellation/failure                |
| `praxis/brain.py`                  | Isolated Hermes subprocess and structured-output boundary                                 |
| `praxis/model_protocol.py`         | Local model availability and protocol integration                                         |
| `praxis/contracts.py`              | Strict request and model-output schemas                                                   |
| `praxis/settings.py`               | Application, inference-child, bootstrap and deployment settings                           |
| `praxis/db.py`                     | Runtime database connections with statement and lock timeouts; schema-version gate        |
| `praxis/migrate.py`, `migrations/` | Checksummed versioned migrations and role privileges, run by a separate one-shot identity |
| `praxis/observability.py`          | JSON logs and request correlation IDs                                                     |
| `praxis/spend.py`                  | Hosted-inference spend ledger with worst-case reservations                                |
| `praxis/assistant.py`              | Project help assistant: audience-filtered retrieval and validated model answers           |
| `data/assistant-*.json`            | Maintained assistant knowledge and the request-size contract shared with the browser      |
| `data/prompts.json`                | Maintained role instructions and output expectations                                      |

## Local setup

Python 3.14, PostgreSQL 18 and a separately configured Ollama service are required. Use a disposable local database and credentials. Copy [.env.public.example](.env.public.example) to the ignored `backend/.env.example` before running the configuration tests or preparing the Docker context. The example contains fictional test values and must be configured for an installation. Follow [setup](../docs/configuration.md#backend-setup) for the exact dependency lock, verified pinned Hermes archive, metadata patch and explicit environment loading.

With the environment loaded and the pinned Hermes import available, run from `backend/` in separate terminals:

```sh
python -m praxis.migrate     # once, with the migration login (PRAXIS_MIGRATION_DATABASE_URL)
python -m praxis.serve
python -m praxis.worker
```

Migrations run only as that separate job: the API refuses to start on a schema mismatch. API startup creates the configured administrator and first workspace when absent. Changing the configured administrator password updates its hash on startup and revokes that administrator's sessions. This is a security-sensitive bootstrap operation, not a general account administration API.

## Verification

From the repository root, with development requirements, runtime variables explicitly loaded and a configured disposable PostgreSQL database named `praxis_qa`:

```sh
python -m ruff check --config backend/pyproject.toml backend/praxis backend/tests
python -m mypy --config-file backend/pyproject.toml backend/praxis
PYTHONPATH=backend python -m pytest -q backend/tests
```

Tests use real PostgreSQL. Inspect [fixtures](tests/conftest.py): they refuse other database names and truncate QA state. Never point tests at valuable data. Ensure the DSN names the disposable QA database rather than the example's application database. Host test execution uses the repository root because configuration inventory expects `backend/.env.example`; running from `backend/` changes that relative lookup. Each release runs the full suite inside the immutable candidate image against a disposable PostgreSQL ([deploy/test/compose.yaml](../deploy/test/compose.yaml)).

See [evaluation](../docs/evaluation.md) and [operations](../docs/operations.md). A model process exiting successfully does not complete a task; the business outcome requires the approved transaction and receipt.

## Boundaries

Internal drafts commit through `internal-drafts` / `record_draft_and_commitments`. External actions (Gmail send, Drive upload, Telegram alerts) go only through approved manifests and the separate executor, to owner-controlled boundaries in this release. Two-step sign-in, invitations, four workspace roles and row-level security are on. Retrieval is hybrid lexical and pgvector search without OCR. Arbitrary browser/shell tools, public registration, OIDC and independent hostile-tenant service are not offered. Generated prose requires human review. Scheduled backups, WAL/PITR and clean-host recovery are the next planned steps ([roadmap](../docs/roadmap.md)). The live release is described in [docs/overview.md](../docs/overview.md). The current route list is in [docs/api.md](../docs/api.md).
