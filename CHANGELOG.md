# Changelog

This history records public capability changes. Deployment identifiers, private infrastructure, individual task records and sensitive operational incidents are intentionally excluded.

## 2026-12-07 — Website and documentation releases (releases 12 to 14)

- The public sample workspace is now the **Interactive walkthrough**. Code, data and tests were renamed to match.
- The status, changelog and capabilities pages now describe the current release. Live, operator-only and planned items are labelled separately. Earlier text that called external delivery "not configured" was replaced, because Gmail, Drive and Telegram have been live since release 09.
- Policy pages were refreshed (updated 7 December 2026). The privacy notice now names the connector providers and the owner export. The accessibility label states the WCAG 2.2 AA design target.
- New [overview for clients and developers](docs/overview.md). Rewritten [roadmap](docs/roadmap.md) and [scalability and SLO](docs/scalability-slo.md), with measured load and recovery results, the 99% objective and its error budget, and staged growth to 1,000,000+ concurrent users. [Privacy and legal](docs/privacy-legal.md) is updated for current US state law and EU AI Act dates.
- Release 14 corrects public claims that an independent review found: automatic operator alerts are named as the only messages sent without approval, the operations console is described as production, and the release number is current.
- Website only: every core service kept its identity through all three releases. Each was verified by byte parity of all 140 deployed files, and the previous website stayed ready for rollback.

## 2026-12-06 — Security and usability release (release 11)

- Refreshed the pinned Python and Nginx base images with current security updates and removed the package installer (pip, setuptools) from the runtime image. Known critical findings fell from 3 to 2 in the core image (both without an upstream Debian fix yet) and from 6 to 0 in the web server image.
- `/api/health` now answers 503 with a reason (instead of an error) while the database is unreachable; database connections give up after a configured timeout.
- Two-step sign-in setup shows a QR code for authenticator apps (the key stays available as a fallback).
- A wrong password now shows its error message; the console sidebar scrolls on shorter screens; addresses without a trailing slash redirect correctly behind the public proxy.
- No schema change; deployed with a rehearsal on a restored copy, a pre-start data proof and file-parity verification.

## 2026-12-05 to 2026-12-06 — Ten-phase build (releases 06–10)

- Versioned database migrations, separate database identities and row-level security per workspace; invitations, four workspace roles and TOTP two-step sign-in with recovery codes.
- Durable batches with dependencies, a failure taxonomy, retries with backoff and dead letters.
- Knowledge base with permission-filtered hybrid search (pgvector), citations, corrected and expiring memory, and deletion records that survive restores.
- Exact approvals of immutable action manifests and a separate executor with idempotent, never-resent sends; Gmail, Drive and Telegram connectors behind it with owner-controlled boundaries.
- Schedules (daylight-saving aware, missed-run policies), workspace quotas, fair claiming, alerts, a health view with objectives, metrics and assistant feedback.
- Versioned role prompts ("skills") with an evaluation gate, promotion lock and rollback; an administrator help assistant.
- Owner workspace export, a retention purge for operational records, and a degradation banner in the console.
- Evaluation sets with a manifest, a held-out ledger and leakage checks; adversarial, failure, restore and load drills; SBOMs and a signed evidence manifest. Failed results (the workflow target and the public assistant) are published in [evaluation](docs/evaluation.md).

## 2026-10-16 — Publication documentation

- Added public engineering guides for architecture, setup, API, integration status, deployment/operations, threat model, privacy, evaluation, disaster recovery, future capacity/SLO and the ten-phase roadmap.
- Documented source-available inspection rights separately from upstream dependency/font/model licenses.
- Added security reporting and contribution guidance, with public-safe configuration examples and explicit current/future boundaries.

## 2026-10-15 — Trusted-operator release

- Published 20-route product website with maintained content, complete navigation/footer, working contact actions, unique metadata/canonicals and sitemap.
- Added authenticated workspace text knowledge, durable PostgreSQL tasks and three bounded Hermes roles with fenced recovery, cancellation and idempotency.
- Added exact human approval, atomic internal drafts/commitments, receipts, episodic records and allowlisted JSON receipt download.
- Verified an actual production workflow after controlled worker interruption; altered and repeated approvals were rejected. External message delivery remains unconfigured.
- Verified encrypted off-host PostgreSQL backup and fresh isolated database restore with matching schema/business rows and unchanged source state.
- Verified responsive and keyboard flows, reduced-motion hydration/media changes and full provenance text wrapping at 320px. Public and owner axe scans reported no violations in their defined coverage.
- Passed recorded automated, security, dependency, browser and immutable runtime-parity gates. Defined limits and further work are retained in the engineering documentation.
