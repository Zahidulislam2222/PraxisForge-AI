# PraxisForge AI

**Evidence-backed operations, exact human approval, durable outcomes.**

PraxisForge AI is a self-hosted operations platform powered by Nous Research’s Hermes Agent. It turns a request and selected workspace knowledge into a reviewed draft, source-backed commitments and a downloadable receipt. PostgreSQL owns workflow and business records; bounded agents propose work; an authenticated person authorizes the exact artifact before the control plane commits it.

[Website](https://praxisforge.zahidul-islam.com) · [Documentation](docs/README.md) · [Backend](backend/README.md) · [Security](SECURITY.md)

## Current release

**Release 14, 7 December 2026.** All ten build phases are delivered, with one open item: scheduled backups. Phase evidence is in [docs/status.json](docs/status.json), and the client overview is in [docs/overview.md](docs/overview.md).

| Area       | Live in production                                                                                                                              |
| ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Access     | Invitations, four workspace roles, TOTP two-step sign-in with a QR code and recovery codes, row-level security on every workspace table         |
| Knowledge  | Versioned sources, permission-filtered hybrid search (keyword + pgvector), citations, correctable and expiring memory                           |
| Work       | Durable tasks and batches, retries with backoff, dead letters, cancellation, recovery after a worker crash; three Hermes roles on a local model |
| Approval   | Exact actions approved by SHA-256 digest; a database-owned state machine; a separate executor that never resends                                |
| Connectors | Gmail, Google Drive and Telegram, limited to owner-controlled accounts and recipients ([integrations](docs/integrations.md))                    |
| Operations | Schedules, quotas, fair claiming, alerts to Telegram, health view, Prometheus metrics, owner export, retention purge                            |
| Quality    | Versioned role prompts with an evaluation gate and rollback; frozen evaluation sets with a held-out ledger and leakage checks                   |

The supported operating boundary is a trusted operator with invited members on a self-hosted installation. Planned work, in order, is in the [roadmap](docs/roadmap.md):

- scheduled backups and point-in-time recovery;
- a second workflow evaluation;
- several API processes;
- OIDC and passkeys;
- an external security review;
- legal readiness for customer data.

The public website has 20 routes, policy pages and an interactive walkthrough on synthetic data. Authenticated Operations runs the real workflows.

## Architecture

- **One workflow owner:** PostgreSQL task state, row locks, fenced leases and idempotency keys coordinate attempts. Hermes does not run a competing business scheduler.
- **Evidence before action:** versioned sources and bounded context feed coordinator, researcher and operator roles. Incomplete or unsupported output can block the task.
- **Human authorization outside the model:** agents cannot approve proposals. The API rechecks ownership, source versions, expiry and payload hash inside the commit transaction.
- **Explicit limits:** private local inference, resource-limited containers, bounded input/output and task budgets. No paid model fallback is configured.
- **Verifiable recovery:** immutable release manifests, actual runtime identity checks, encrypted off-host snapshots and isolated restore comparisons.

See [architecture](docs/architecture.md), [threat model](docs/security-threat-model.md) and [integration status](docs/integrations.md).

## Development

Use Node 22 or later (CI and builds use Node 24) and Python 3.14. Frontend dependencies are exact in `package-lock.json`; backend dependencies are locked in `backend/requirements.lock`. Hermes revision, archive digest and runtime provenance are maintained in `config/core-runtime.json`.

```sh
npm ci
npm run dev
npm run typecheck
npm run lint
npm test
npm run build
```

The build produces a static `out/` export and regenerates CSP script hashes from the exact emitted payloads. Keep those headers with the matching export. Full TypeScript checks remain enabled through the compiler API. Stop idle local inference when heavyweight builds exceed available memory.

The backend requires a configured PostgreSQL database, pinned Hermes installation and separately running local model. The frontend alone cannot execute authenticated workflows. Read [setup and configuration](docs/configuration.md), [backend instructions](backend/README.md) and [deployment](docs/deployment.md) before exposing an installation.

## Verified release evidence

| Area                       | Observed result (6 and 7 December 2026)                                                                                              |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Backend regressions        | 420 tests in the release image against real PostgreSQL 18.7 + pgvector                                                               |
| Frontend suite             | 107 tests; TypeScript, ESLint, Prettier and production build passed                                                                  |
| Adversarial suite          | 53 tests in 7 categories, 90/90 runs passed; no unauthorized action observed                                                         |
| Workflow evaluation        | 0.873 on 100 frozen cases × 3 runs (target 0.90, missed); 51/51 unsupported requests refused                                         |
| Load test (lab, 500 users) | 0 errors at about 30 requests/s; p95 14 s for reads: limited by a single API process                                                 |
| Recovery                   | Encrypted backup restored into a clean database and verified in seconds; application started in about a minute                       |
| Live alert                 | Worker stopped on purpose; the alert reached the operator's Telegram and resolved after recovery                                     |
| Releases 11–14             | Data proven unchanged before new code started; every deployed file byte-identical to the reviewed bundle; core untouched by 12 to 14 |
| Supply chain               | Base images refreshed: web server critical findings 6 → 0, core 3 → 2 (no upstream fix yet); SBOMs; signed evidence manifest         |

Published numbers include the misses. Scanners and suites are evidence, not proof that no vulnerability exists. Coverage and limits are in [evaluation](docs/evaluation.md).

## Documentation

| Need                                | Guide                                                                                                              |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| What it is, for clients             | [Overview](docs/overview.md)                                                                                       |
| Control plane and agent boundary    | [Architecture](docs/architecture.md)                                                                               |
| Local installation or configuration | [Setup](docs/configuration.md), [backend](backend/README.md)                                                       |
| Implemented API                     | [API reference](docs/api.md)                                                                                       |
| Deploy, observe and recover         | [Deployment](docs/deployment.md), [operations](docs/operations.md), [disaster recovery](docs/disaster-recovery.md) |
| Security, privacy and suitability   | [Threat model](docs/security-threat-model.md), [privacy and legal](docs/privacy-legal.md)                          |
| Evidence and future scale           | [Evaluation](docs/evaluation.md), [capacity and SLO](docs/scalability-slo.md), [roadmap](docs/roadmap.md)          |

**Reliability and scale.** The service objective is 99% availability over 30 days, an error budget of 7.2 hours. The design path to 1,000,000+ concurrent users goes through measured stages, each with its own load and failure tests ([scalability and SLO](docs/scalability-slo.md)). Both are targets: today's installation is one server, and no contractual SLA is offered. Scheduled backups, point-in-time recovery and a clean-host drill are the next recovery steps.

## Project and rights

Maintained by Zahidul Islam. Repository: [Zahidulislam2222/PraxisForge-AI](https://github.com/Zahidulislam2222/PraxisForge-AI), with frontend and backend together. Original project code is source-available for inspection, with all rights reserved; request permission before reuse. Public GitHub visibility does not grant an open-source license. See [LICENSE](LICENSE), [contributing](CONTRIBUTING.md) and [third-party notices](THIRD_PARTY_NOTICES.md). Dependencies, fonts and models retain their respective rights.
