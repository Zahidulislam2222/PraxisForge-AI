# Roadmap

Status as of 7 December 2026, release 14. Each line is labelled **Live and verified**, **Done with an open item** or **Planned**. A planned item is a design and a target. It is not a result. Per-phase evidence is in [status.json](status.json). The engineering plan behind each phase is the [build plan](../BUILD-PLAN.md).

## Ten phases: what was delivered

| Phase                                | State                  | What is in production, and how it was checked                                                                                                                                                                                                                         |
| ------------------------------------ | ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1. Foundation and standards baseline | Live and verified      | Versioned migrations run by a separate identity; the runtime role has no DDL. Request correlation IDs, structured logs, dependency audits with SBOMs, an inference spend cap. Every release is verified by byte parity of deployed files                              |
| 2. Identity and workspace boundaries | Live and verified      | Invitations, four workspace roles, PostgreSQL row-level security on every workspace table, TOTP two-step sign-in with a QR code and single-use recovery codes, and session revocation                                                                                 |
| 3. Durable execution                 | Live and verified      | Durable batches with dependencies, a failure taxonomy, retries with backoff and dead letters. Lease recovery after a killed worker was re-proven in a failure drill                                                                                                   |
| 4. Knowledge and memory              | Live and verified      | Permission-filtered hybrid search (lexical + pgvector), citations, corrected and expiring memory. Deletion records are re-applied after a restore                                                                                                                     |
| 5. Approvals and safe actions        | Live and verified      | Immutable action manifests approved by SHA-256 digest. The state machine is owned by the database, and a separate executor never resends                                                                                                                              |
| 6. Agency connectors                 | Live and verified      | Gmail, Google Drive and Telegram behind the executor, limited to owner-controlled accounts and recipients                                                                                                                                                             |
| 7. Scheduling and visibility         | Live and verified      | Daylight-saving-aware schedules, quotas, fair claiming, alerts, a health view and metrics. A live alert reached the owner's paired Telegram during a worker-stop drill; a 500-user load test was run                                                                  |
| 8. Evaluation and recovery           | Done with an open item | Frozen evaluation sets with a held-out ledger, an adversarial suite (90/90), restore and failure drills, owner export, retention purge and refreshed base images. **Open:** backups are not scheduled yet, so the recovery point is not bounded (owner-accepted risk) |
| 9. Controlled advanced execution     | Live and verified      | Versioned role prompts ("skills") with an evaluation gate, promotion lock and rollback. Promotion stays off in production until an evaluation set is configured                                                                                                       |
| 10. Engineering lab and handover     | Live and verified      | An isolated lab stack, a dataset manifest with leakage checks, a non-model baseline, an assistant operations runbook, a handover drill by a fresh-context agent using only the public docs (its 10 documentation defects were fixed) and a signed evidence manifest   |

Results that missed their targets are published, not hidden. The workflow evaluation scored 0.873 against a 0.90 target. The public help assistant scored 0.50 against 0.80, so it stays hidden. Both are in [evaluation](evaluation.md).

## Releases since the ten-phase build

| Release | Date            | Change                                                                                                                                                                                                                    |
| ------- | --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 11      | 6 December 2026 | Refreshed Python and Nginx base images and removed the package installer from the runtime. Health reports a database outage correctly. QR code for two-step setup                                                         |
| 12      | 7 December 2026 | Website only: the sample workspace is renamed "Interactive walkthrough", and the legal pages are refreshed. The core was proven unchanged                                                                                 |
| 13      | 7 December 2026 | Website only: no remaining "preview" or "pilot" wording. The status, changelog and capability pages describe the current release. The core was proven unchanged                                                           |
| 14      | 7 December 2026 | Website only: corrected public claims found by an independent review (automatic operator alerts named as the only messages sent without approval, the operations console described as production, current release number) |

## Next: planned work, in order

Each item names the evidence that will close it. Nothing below is claimed as done.

| Order | Item                                            | Why                                                                     | Closing evidence                                                                                                                             |
| ----- | ----------------------------------------------- | ----------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 1     | Scheduled encrypted off-host backups            | Bounds the recovery point. Today it depends on manual backups           | Daily schedule with retention, a missed-backup alert, and a monthly restore drill that measures RPO and RTO                                  |
| 2     | WAL archiving and point-in-time recovery        | Moves the recovery point from about a day to minutes                    | A point-in-time restore to a chosen timestamp on a clean host                                                                                |
| 3     | Clean-host replacement drill                    | Proves recovery when the whole server is lost                           | Rebuild on a new host from the repository, the recovery register and an off-host backup, within the RTO target                               |
| 4     | Second workflow evaluation                      | The first one missed 0.90, mainly by refusing supported requests        | A fresh held-out set and a draft-quality grader with human calibration, scoring at least 0.90                                                |
| 5     | Public help assistant                           | Failed its gate (0.50)                                                  | A blind set scoring at least 0.80 on answerable questions while refusing unanswerable ones                                                   |
| 6     | Multi-process API and a separate inference host | The load test saturated one API process at about 30 requests per second | A repeated 500 to 1,000-user test with p95 under 1 s for reads and no errors                                                                 |
| 7     | Enterprise identity (OIDC) and passkeys         | Lets organizations use their own sign-in                                | Sign-in, revocation and role-mapping tests against a real identity provider in a test tenant                                                 |
| 8     | External security review                        | Independent assurance beyond internal suites                            | A third-party penetration test with findings fixed or accepted in writing                                                                    |
| 9     | Legal readiness for real customer data          | Required before any customer workspace                                  | Controller/processor roles, a DPA template, a records-of-processing entry, a DPIA where required, and a breach runbook signed off by counsel |

## Growth stages

Scale is planned in stages. Each stage opens only when the one before it has measured evidence. The design and the arithmetic are in [scalability and SLO](scalability-slo.md).

| Stage             | Users                                       | Main changes                                                                                                                                                                         | State                                                    |
| ----------------- | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------- |
| A: single server  | One organization, a few concurrent sessions | Current architecture                                                                                                                                                                 | Live and verified                                        |
| B: normal         | 500 to 1,000 users                          | Several API processes, a connection pooler, inference on a separate host, scheduled backups                                                                                          | Measured once at 500 users; planned changes listed above |
| C: regional       | 10,000 to 100,000 concurrent sessions       | CDN for every static asset, stateless API replicas behind a load balancer, a managed PostgreSQL primary with replicas, a GPU inference pool, a queue between admission and inference | Planned                                                  |
| D: 1M+ concurrent | 1,000,000+ concurrent sessions              | Several regions, event delivery instead of polling, partitioned history, per-region inference pools, failover with fencing                                                           | Planned                                                  |

Each stage needs its own load test, failure test and cost approval before it opens. No scale purchase is implied by this roadmap.

## How every change is delivered

Every change follows the same steps:

1. Acceptance criteria and configuration owners are written before code.
2. The change is built and tested locally against real PostgreSQL.
3. Security scans run: Gitleaks, Bandit and Semgrep on every commit, and dependency and image audits at every release.
4. A reviewer who did not write the change reviews it.
5. Database changes are rehearsed on a restored copy.
6. Data digests are proven unchanged before new code starts.
7. Byte parity of every deployed file is verified afterwards.
8. The previous release stays available for rollback.

Model, prompt and skill changes also need a measured comparison against the current version and a simpler baseline. Fine-tuning, preference training and multimodal work are research items. They depend on hardware and licensed data, and none has been run.
