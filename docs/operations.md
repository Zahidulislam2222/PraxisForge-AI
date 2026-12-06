# Operations and observability

## Routine checks

Check the public site and authenticated application separately. `GET /api/health` establishes a database-backed API response, not usable inference or successful workflows. Authenticated capabilities report the actual engine/model boundary. Compose health checks cover service readiness and worker heartbeat; inspect the actual running image/configuration when investigating a mismatch.

| Signal                      | Interpretation                               | Operator response                                                                |
| --------------------------- | -------------------------------------------- | -------------------------------------------------------------------------------- |
| Public route or TLS failure | Edge/static publication unavailable          | Check owned route, origin certificate, current bundle and rollback compatibility |
| API health fails            | Control plane or database path unavailable   | Inspect service state, storage and connections before restarting                 |
| Worker heartbeat stale      | Worker may be stopped or blocked             | Compare process/lease state; allow fenced recovery, avoid duplicate submission   |
| Task remains queued/running | Admission, lease or inference delay          | Inspect events, attempt and stage; compare actual configured budget              |
| Task blocked/failed         | Evidence, output contract or runtime failure | Read safe failure state; correct evidence/configuration and submit deliberately  |
| Approval returns 409        | Changed, expired or consumed artifact        | Refresh and review a new exact artifact; never override the check                |
| Authentication 429          | Edge/application budget exhausted            | Respect retry window; investigate abuse without logging passwords                |
| Disk/RAM pressure           | Host resource risk                           | Pause admission/heavy jobs, preserve data, free only known disposable artifacts  |

Avoid running heavyweight builds and model work together without a measured memory envelope. CPU inference latency is substantial: the completed production run used about 14.5 minutes of model work. A long task should not be relabeled successful because services are healthy.

## Stuck or failed tasks

1. **Queued for a long time.** Open the Health tab or `GET /api/workspaces/{w}/health` and read `queue_oldest_ready_seconds` against its objective, plus the worker heartbeat. Tasks are claimed fairly between workspaces and in submission order within one. Each model call takes minutes on a CPU, so a task can legitimately wait behind every earlier one. A stale heartbeat, not a long queue, means the worker is down.
2. **Running for a long time.** The task detail shows its stage, attempt and events. A worker that died leaves a lease. Once the lease expires, the task is claimed again with a new fencing token, or it fails as `lease_exhausted` after the attempt limit. Do not submit a duplicate.
3. **Failed.** `GET /api/workspaces/{w}/dead-letters` lists tasks that exhausted their attempts (a `poison` failure is dead-lettered on its first occurrence), with `failure_class`: `transient`, `invalid_output`, `budget`, `lease_exhausted` or `poison`. Fix the cause first (evidence, configuration, model service), then `POST …/tasks/{t}/requeue`. Requeue works only for dead-lettered tasks and for tasks blocked by a failed dependency (`failure_class` `dependency`); anything else returns 409. A requeue starts again from attempt 0 and records `task.requeued` with the previous class.
4. **Blocked for evidence** (`no_evidence`) is a final answer, not a fault: add readable evidence and submit a new task.
5. **Cancel** works on unsettled tasks, for the requester or a workspace owner (operators and owners hold the edit right). A settled task returns 409 "Task already settled".

## Current diagnostic evidence

Task detail exposes attempt/stage, ordered events, approval and receipt. Workspace memory exposes episodes and commitments. Recent-task dashboards cover the most recent 100 tasks; they are not an aggregate queue metric. Heartbeats support liveness checks. These are useful operator records, not a complete OpenTelemetry deployment or tamper-proof external audit ledger.

Treat logs, events and artifacts as potentially sensitive: requests, selected source text, generated drafts and recipient details may be present. Restrict access, redact authentication values, and avoid copying raw customer data into public issues. Never log session/login responses, environment files or secrets. Verify log retention at the host and edge; no universal fixed retention period is enforced by this release.

## Incident handling

Record affected functions and last known-good release. Pause new work when identity, approval integrity or data consistency is in doubt. Preserve task states, artifacts and audit evidence; do not repair outcomes by editing business rows. Distinguish infrastructure failure, model quality, missing evidence and action-policy denial.

Use a compatible rollback or isolated restore when required. Reconcile tasks and receipts before resuming. For a credential exposure, revoke/rotate the actual affected material, invalidate relevant sessions and review dependent recovery copies. Assess legal notification duties against affected people and jurisdictions; a generic incident timer is not a substitute for that assessment.

## Key and token rotation (owner runbook)

Each step below is exercised by an automated test (named in brackets); none needs downtime beyond recreating the named service. Values live only in the private recovery file and the release environment, never in the repository.

1. **Two-step sign-in key** (`PRAXIS_MFA_KEY`) [`test_mfa_key_rotation_keeps_authenticators_working`, `test_rotation_opens_secrets_sealed_under_the_previous_key`]. Generate 32 random bytes (URL-safe base64). Move the current value to `PRAXIS_MFA_PREVIOUS_KEY`, put the new one in `PRAXIS_MFA_KEY`, recreate the API. Authenticators keep working; each secret is re-sealed under the new key at its owner's next sign-in. After every active owner has signed in once, clear `PRAXIS_MFA_PREVIOUS_KEY` and recreate the API again.
2. **Connector token key** (`PRAXIS_TOKEN_KEY`, `PRAXIS_TOKEN_KEY_ID`, executor only) [`test_tokens_from_a_rotated_key_still_open_and_move_to_the_new_key`]. Add the current id and key to `PRAXIS_TOKEN_PREVIOUS_KEYS` (at most five), set a new id and key, recreate the executor. Stored tokens still open and move to the new key when next used. Remove an old key only when no token still uses its id.
3. **Revoke every session** [`test_configured_owner_rotation_revokes_sessions`]. Changing the bootstrap administrator password in the release environment and recreating the API revokes that administrator's sessions at start. Other users' sessions are not affected: a session ends on sign-out, at its configured lifetime (`PRAXIS_SESSION_SECONDS`), or when an operator deletes that user's `sessions` rows with the migration login.
4. **Provider secrets** (Google OAuth client secret, Telegram bot token). Rotate at the provider (owner action: Google Cloud console, BotFather `/revoke`), update the executor environment, recreate the executor, and confirm the Connections tab shows the accounts healthy (reconnect where asked).
5. **Backup key**. Create a new key file, take a new encrypted backup and an isolated restore proof with it, then retire the old key only after every backup sealed with it has passed its retention.

After any rotation forced by exposure, also follow the incident steps above (revoke, invalidate sessions, review recovery copies).

## Assistant operations

- **Owners.** The project owner is both the assistant operator (switches, incidents, escalation) and the knowledge owner (what the assistant may say). There is no separate staff rota; the assistant never promises a human response time.
- **What makes a release of the assistant.** Four versioned parts, all shipped inside a core release: the knowledge file `backend/data/assistant-knowledge.json` (its `version` field, for example `2026-12-06.3-admin2`, is shown in diagnostics and stored with each feedback verdict), the prompts `backend/data/prompts.json` (the workflow roles are versioned skills with digests, Phase 9), the model pin (`memory/research/model-identity.json` records the weights digest of the tested tag; `tests/manual/model_threads.py check` proves the thread pin), and the tool/action policies `backend/data/action-policies.json` (policy id and version are stored with every action).
- **Rollback.** Knowledge, prompts and policies roll back with the core release (`rollback_site` / `restore_core` in the release helper, or the previous image). A single workflow role rolls back on its own through the skills rollback (Phase 9), which keeps task provenance.
- **Disable switch.** `PRAXIS_ASSISTANT_ENABLED=false` in the release environment, then recreate the API: every assistant route answers 503 with status `disabled`, the disclosure and the contact link. The local answer check has its own switch (`PRAXIS_ASSISTANT_ANSWER_CHECK=off`, the production value).
- **Refresh or remove knowledge.** Edit or delete the entry in the knowledge file, bump `version`, run `python backend/evals/dataset_check.py` (no held-out question may leak into the maintained phrases) and the development assistant evaluation (`backend/evals/assistant_eval.py` on `assistant-cases.json`) in the test stack, then ship it in the next core release. A removed entry disappears from answers and citations when that release starts; nothing is cached outside the release.
- **Gate before the public widget is shown.** A fresh blind held-out set registered in `backend/evals/heldout-ledger.json` before its run must pass its thresholds. Public v4 failed on 6 December 2026 (answerable 0.50), so the public widget stays hidden; the signed-in and administrator assistants answer only from cited maintained entries or give the fallback.

## Observability: in place and planned

**In place (release 14):**

- JSON logs with request correlation IDs.
- Prometheus metrics at `/api/metrics` (administrator only).
- A workspace health view with objectives.
- Alerts for a stopped worker or executor, a stuck queue, a late schedule, an action referred to a person and a connector that needs reconnecting. A stopped worker, a stuck queue, a late schedule and a reconnect request are sent to the operator's paired Telegram chat. A stopped executor cannot send its own alert, so it shows on the Health tab and in metrics. A live delivery was proven on 6 December 2026: the alert was raised 3 min 19 s after the worker stopped and resolved 15 s after it came back.

**Planned:**

- End-to-end traces across API, queue, roles, approval and receipt.
- A continuous external availability check and 30-day error-budget dashboards.
- Backup-freshness alerts once backups are scheduled.
- On-call routing beyond the single operator.

No text, email address or tenant identifier is used as a metric label. The [SLO page](scalability-slo.md) defines how availability will be measured before any attainment is published. [Evaluation](evaluation.md) keeps business correctness separate from uptime.
