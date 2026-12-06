# Case study: PraxisForge AI

A self-hosted operations platform for a small agency, built and run by one engineer on a shared CPU-only server with no paid infrastructure. This page is the scrubbed public account. It contains no credentials, account identifiers, private paths or personal data; every figure comes from a recorded run and states its limits.

## The problem

A chat assistant can say that a client email was "sent" without anything having happened. An agency needs the opposite: work that survives restarts, drafts grounded in its own documents, a person approving the exact message before it leaves, and a receipt proving what was done. It also needs to know when the system should refuse.

## What was built

- **One owner of the workflow.** PostgreSQL holds every task, lease, approval, action and receipt. Workers claim tasks with leases and fencing. An interrupted task is recovered after its lease expires, or settles as failed after a bounded number of attempts. It is never silently lost or run twice.
- **Agents with no authority of their own.** Three model roles (coordinator, researcher, operator) draft from the workspace's documents. Tools, shell access and network access are disabled for them. A model statement never completes anything.
- **Exact approvals and a separate executor.** An outgoing action is an immutable manifest with a SHA-256 digest. A person approves that digest, with two-step sign-in. A database trigger owns the state machine. The executor is a separate service with its own database login and the only connector credentials. It reserves an idempotency key before sending, never resends, and reconciles unanswered sends or refers them to a person.
- **Isolation.** Every workspace table has row-level security keyed by settings the API sets only after its membership check. There are separate database identities for the API, the executor and migrations.
- **Knowledge with an honest fallback.** Hybrid lexical and vector search over permission-filtered documents. A local model check confirms that an excerpt actually answers the question. When nothing qualifies, the assistant says so and offers a human contact.
- **Operations.** Scheduling with daylight-saving handling and missed-run policies, workspace quotas, fair claiming between workspaces, alerts to a paired Telegram chat, a health view with service objectives, versioned "skills" (role prompts) with an evaluation gate and rollback, an owner export, and a retention purge.

## How it was released

Each release since the first core release reached production through a helper that snapshots the live server first. Each release:

1. rehearses the database migration on a restored copy in a throwaway database;
2. proves the data digests unchanged before any new code starts;
3. keeps the previous website running so the public route can switch back;
4. verifies byte-for-byte parity of every deployed file afterwards.

One release was rolled back on its first attempt (below) and shipped on the second.

## Results, with their limits

| What                                           | Result                                                                      | Limit                                                                     |
| ---------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Workflow evaluation, 100 frozen cases × 3 runs | 0.873 (Wilson 0.831–0.906); 51/51 unsupported requests refused              | Missed the 0.90 target, mostly by over-refusing                           |
| Same cases, a non-model template baseline      | 0.69; it can never refuse                                                   | The draft grader barely separates good drafts from a copy of the evidence |
| Public help assistant, blind set               | 0.50 answerable                                                             | Failed; the public widget stays hidden                                    |
| Adversarial suite (53 tests, 7 categories)     | 90/90 runs, no unauthorized action observed                                 | Not a proof that none is possible                                         |
| Load test, 500 simulated users on one PC       | 0 errors at about 30 requests/s; p95 14 s for reads                         | Saturated in a single API process; not a capacity guarantee               |
| Restore drill                                  | Clean restore and verification in seconds; application start about a minute | RPO is not bounded: backups are not yet scheduled                         |

## Five incidents and what they taught

- **The model ran at a fifth of a token per second in production.** Ollama chose more threads than the container's CPU quota, and throttling made every call crawl. The release was rolled back on the verified pre-upgrade copy with no business writes lost. Pinning the thread count to the quota took the model from about 0.1 to 8 tokens per second, and the release then shipped. _Lesson: measure inference inside the real resource limits, not just whether it succeeds._
- **A rollback backup could not restore a database using pgvector.** The restore ran as the application role, which may not create extensions. A wrapper now creates the extension as the superuser first. _Lesson: rehearse the rollback path as hard as the upgrade path._
- **Semantic search was silently off in production.** Production passed only a precomputed query vector, and that call shape never matched the stored embedding model, so only keyword ranking answered. Tests had used a different call shape. The release gate caught it with a real knowledge probe. _Lesson: test the call shape production uses; a fallback that still answers can hide a dead primary path._
- **A fresh review stopped the real-mailbox connector before release.** Mail sync downloaded every new message before checking the test marker, anyone could inject mail by using the marker, and the consent callback trusted a link finished in another browser. The fixes filter at the mail search itself, read metadata before content, and bind consent to a one-time cookie. _Lesson: with someone's real mailbox, enforce the boundary before the data is fetched._
- **The help assistant failed its own evaluation gate several times.** Each failure was recorded, its held-out set was spent, and the public widget was never shown. _Lesson: publish the failed number; a gate you are allowed to skip is not a gate._

## What I would do differently

- Split the migration role from the runtime role on the first day.
- Write the assistant requirement next to the first user-facing page.
- List every owner-only sign-in and key before the first phase.
- Build a draft grader that judges quality before running the large workflow evaluation.
- Schedule backups before claiming any recovery point.

## Stack

Next.js static site behind nginx and Caddy. FastAPI on Python 3.14. PostgreSQL 18 with pgvector. Local quantized Qwen3 4B Instruct and nomic-embed-text through Ollama; a pinned Hermes agent runtime. Docker Compose. Small free-tier receipt validators on AWS Lambda and Google Cloud Run, and the documentation site on Azure Static Web Apps.
