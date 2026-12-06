# PraxisForge AI: overview for clients and developers

Release 14, 7 December 2026. Every capability below is labelled **Live** (running in production and verified) or **Planned** (designed, not built yet).

## What it is

PraxisForge AI is a self-hosted operations platform for agencies and small teams. A person asks for work, such as a client update, a summary or a scheduled report. Three AI roles draft it from the team's own documents and cite the sources they used. A person approves the exact result before it leaves the system. The only automatic messages are operator alerts, which carry identifiers, not content. Every step is recorded, and the outcome comes with a receipt.

The aim is simple: an AI system should never claim it did something it did not do. It should never act without the exact approval of a person.

## Who it is for

- **Agency owners and operators** who want AI help with routine client work without losing control of what gets sent.
- **Developers and platform teams** who want a reference design for durable, auditable AI workflows on PostgreSQL.
- **Reviewers and auditors** who need to see what an AI system did, on what evidence and with whose approval.

## What works today (Live)

| Area                | Capability                                                                                                                                                               |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Accounts and access | Invitations, four workspace roles, TOTP two-step sign-in with a QR code and recovery codes, session revocation, row-level security on every workspace table              |
| Knowledge           | Versioned sources, hybrid keyword and vector search filtered by permission, citations, memory that can be corrected and expires, deletion records that survive a restore |
| Work                | Durable tasks and batches with dependencies, retries with backoff, dead letters, cancellation, recovery after a worker crash                                             |
| AI roles            | Coordinator, researcher and operator on a local model, with general tools and network access disabled; versioned role prompts with an evaluation gate and rollback       |
| Approval            | A person approves the SHA-256 digest of an exact action. The database refuses changes, and a separate executor sends once and never resends                              |
| Connectors          | Gmail (send an approved email, read marked messages), Google Drive (files this app created), Telegram (operator alerts), for owner-controlled accounts                   |
| Scheduling          | Daylight-saving-aware schedules, missed-run policies, workspace quotas, fair claiming                                                                                    |
| Visibility          | Health view with objectives, Prometheus metrics, alerts to Telegram, structured logs with request IDs                                                                    |
| Data rights         | Owner export of a workspace as JSON; automatic purge of resolved alerts, schedule history and feedback                                                                   |
| Website             | 20-page public website with an interactive walkthrough on synthetic data, policy pages and an accessibility statement                                                    |

## Trust and safety in brief

- **Security.** Separate database identities for the API, the executor and migrations. Secrets are held only by the services that need them. Application containers are non-root and read-only. Gitleaks, Bandit and Semgrep run on every commit; dependency and image audits run at every release. Details: [security and threat model](security-threat-model.md).
- **Privacy and law.** The guide covers the US (FTC Act, state privacy laws, CCPA/CPRA, CalOPPA) and the EU (GDPR, including breach notification, and the AI Act's transparency rules). Each deployment still needs its own legal review. Details: [privacy and legal](privacy-legal.md).
- **Evidence.**
  - Evaluation results are published, including the ones that missed their targets: workflow 0.873 against 0.90, and the public assistant, which failed its gate.
  - The adversarial suite passed 90 of 90 runs.
  - A signed evidence manifest can be verified with `ssh-keygen`.
  - Details: [evaluation](evaluation.md).
- **No certification is claimed.** There is no SOC 2, ISO 27001, HIPAA or formal accessibility audit.

## Reliability and scale

| Topic        | Today                                                                                                                     | Plan                                                                                                     |
| ------------ | ------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| Availability | Single server; release 11 caused 59 s of API downtime, website releases none                                              | Objective: 99% over 30 days (7.2 h error budget), then API replicas for zero-downtime releases           |
| Load         | Lab stack on one PC with synthetic data, 500 simulated users: 0 errors at about 30 requests/s, limited by one API process | Several API processes and a separate inference host, then the staged path to 1,000,000+ concurrent users |
| Recovery     | Encrypted off-host backups. A clean restore and verification took seconds, and the application started in about a minute  | Scheduled daily backups (RPO 24 h), then WAL archiving and point-in-time recovery (RPO minutes); RTO 4 h |

The full design, the arithmetic and the evidence gate for each stage are in [scalability and SLO](scalability-slo.md). The order of work is in the [roadmap](roadmap.md).

## How to adopt it

1. **Self-host.**
   - What you need: one Linux server with Docker, PostgreSQL 18 with pgvector, and Ollama with the pinned models.
   - How: follow [configuration](configuration.md) and [deployment](deployment.md).
   - The [engineering lab](lab.md) runs the whole stack locally with synthetic data.
2. **Start with synthetic data.**
   - Use the lab and the walkthrough to check that the workflow fits your team.
3. **Before real data:**
   - Complete the operator checklist in [privacy and legal](privacy-legal.md).
   - Schedule backups.
   - Name an operator for alerts and incidents.
   - Decide which connectors and recipients to allow.

The code is source-available for inspection with all rights reserved. Reuse needs the maintainer's permission (see [LICENSE](../LICENSE)). No managed hosting, subscription or contractual SLA is offered today. Contact the maintainer to discuss a deployment.

## For developers

| Read first                         | Why                                                      |
| ---------------------------------- | -------------------------------------------------------- |
| [Architecture](architecture.md)    | State ownership, workflow and trust boundaries           |
| [API reference](api.md)            | Every route, who may call it and what it returns         |
| [Configuration](configuration.md)  | Typed settings and setup                                 |
| [Operations](operations.md)        | Checks, incidents, key rotation and assistant operations |
| [Case study](case-study.md)        | Design decisions, incidents and lessons                  |
| [Contributing](../CONTRIBUTING.md) | Change workflow and security checks                      |
