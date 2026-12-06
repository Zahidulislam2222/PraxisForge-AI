# Implemented API

Current configured prefix is `/api`; it remains a typed setting. Paths below use it. The API is same-origin and cookie-authenticated. Interactive Swagger/ReDoc/OpenAPI routes are disabled in the deployed app. [contracts.py](../backend/praxis/contracts.py) and [api.py](../backend/praxis/api.py) are authoritative.

## Authentication and transport

`POST /api/login` accepts JSON email/password and requires the exact configured `Origin`.

- Without two-step sign-in it returns `{"status": "signed_in", "email", "csrf"}` and sets host-only HttpOnly SameSite=Strict session and CSRF cookies (Secure in HTTPS deployments).
- With two-step sign-in it returns `{"status": "mfa_required"}` and a short-lived pending cookie. The client then sends `POST /api/login/mfa` with `{"code": "<six-digit authenticator code or a recovery code>"}`, which signs in the same way. A wrong code is 401. 410 means the pending step expired or ran out of attempts: start again at the password step.

`GET /api/session` returns account, memberships and CSRF value. Treat these responses as sensitive; never log them. Session, CSRF, pending-login and recovery-code values are hashed in storage.

Authenticated mutations require the session cookie, exact `Origin` and `X-CSRF-Token`. POST/PUT/PATCH require JSON and a bounded declared content length. API responses use `Cache-Control: no-store`. The edge's shared authentication budget complements the application identity limit.

### Two-step sign-in and recovery

- `POST /api/mfa/enroll` returns a TOTP secret and `otpauth://` URI.
- `POST /api/mfa/confirm` with a current code turns two-step sign-in on and returns ten single-use recovery codes, shown once.
- While `PRAXIS_MFA_REQUIRED_FOR_OWNERS` is on (the default), everyone needs it before managing members or invitations, exporting, starting a connection, or approving or resolving an external action. That applies to approvers as well as owners. The platform administrator always needs it for skills and evaluation tasks.

Lost authenticator: sign in with a recovery code, which works once. There is no self-service reset and no reset route. If both the authenticator and every recovery code are lost, an operator with the migration login clears `users.mfa_secret`, `users.mfa_enabled_at` and `users.mfa_last_step` for that one account, deletes its `recovery_codes` rows and revokes its sessions. The owner then enrolls again. Record who asked and why in the incident log. In the lab, discard the stack (`down -v`) instead.

## Roles

Workspace roles are `owner`, `operator`, `approver` and `auditor` ([contracts.py](../backend/praxis/contracts.py)). "Edit" below means owner or operator; "decide" means owner or approver; every role can read. The platform administrator (`users.is_admin`) is separate from workspace roles.

| Method and path                                                                                                        | Who                                                                              | Behavior                                                                                                          |
| ---------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `GET /api/health`, `GET /api/ready`                                                                                    | anyone                                                                           | Database-backed liveness and readiness; 503 with a stated reason while the database is unreachable                |
| `POST /api/login`, `POST /api/login/mfa`                                                                               | anyone                                                                           | Sign in (above); 401, 403 origin, 410, 429 limited attempts                                                       |
| `GET /api/session`, `POST /api/logout`                                                                                 | signed in                                                                        | Account and memberships; revoke the session                                                                       |
| `GET /api/mfa`, `POST /api/mfa/enroll`, `POST /api/mfa/confirm`                                                        | signed in                                                                        | Two-step status, enrolment, confirmation (above)                                                                  |
| `GET /api/capabilities`                                                                                                | signed in                                                                        | Engine, model and limits                                                                                          |
| `POST /api/workspaces`                                                                                                 | administrator                                                                    | Create a workspace the administrator owns; 201, 403 for anyone else                                               |
| `GET/PATCH/DELETE /api/workspaces/{w}/members[/{member}]`                                                              | owner + two-step                                                                 | List, change role, remove; 409 for yourself or the last owner                                                     |
| `POST/DELETE /api/workspaces/{w}/invitations[/{invitation}]`, `POST /api/invitations/accept`                           | owner + two-step; invitee                                                        | Single-use invitations                                                                                            |
| `GET /api/workspaces/{w}/audit`                                                                                        | member                                                                           | Workspace audit trail                                                                                             |
| `GET/POST /api/workspaces/{w}/documents`, `GET/DELETE …/documents/{d}`                                                 | read; edit to add or delete                                                      | Evidence with role restrictions; delete clears content and keeps a deletion record                                |
| `POST /api/workspaces/{w}/knowledge/search`                                                                            | member                                                                           | Permission-filtered hybrid search with citations; 429 when busy                                                   |
| `POST /api/workspaces/{w}/assistant`, `…/assistant/ask`, `…/assistant/feedback`                                        | member                                                                           | Signed-in assistant and feedback                                                                                  |
| `POST /api/assistant/ask`, `POST /api/assistant/feedback`                                                              | anyone, exact origin                                                             | Public help assistant; the website hides it while its evaluation gate is failed                                   |
| `POST/GET /api/workspaces/{w}/tasks`, `GET …/tasks/{t}`                                                                | edit to submit; read                                                             | Durable submission (202, `Idempotency-Key` required), history, detail                                             |
| `POST …/tasks/{t}/cancel`, `…/requeue`, `…/decision`, `…/propose-action`                                               | edit; cancel also needs the requester or an owner; decide for `decision`         | Cancel, requeue a dead-lettered or dependency-blocked task, decide an internal draft, turn a draft into an action |
| `POST/GET /api/workspaces/{w}/batches`, `GET …/batches/{b}`, `POST …/batches/{b}/cancel`                               | edit to submit; read                                                             | Batches of up to the configured size with dependencies; cancel needs the requester or an owner                    |
| `GET /api/workspaces/{w}/dead-letters`                                                                                 | member                                                                           | Tasks that exhausted their attempts                                                                               |
| `POST/GET /api/workspaces/{w}/actions`, `GET …/actions/{a}`                                                            | edit to propose; read                                                            | External-action manifests (`view=` filter)                                                                        |
| `POST …/actions/{a}/approve`, `…/reject`, `…/revoke`, `…/resolve`                                                      | decide (+ two-step to approve or resolve); revoke also edit                      | Approve the exact SHA-256 digest; reject; revoke before sending; resolve a referred send                          |
| `GET /api/workspaces/{w}/memory`, `POST …/episodes/{e}/correct`, `…/expire`                                            | read; edit to change                                                             | Episodes and commitments, correction and expiry                                                                   |
| `GET/POST /api/workspaces/{w}/connections`, `POST …/connections/{c}/disconnect`, `GET /api/connectors/google/callback` | decide + two-step to connect; the person who connected or an owner to disconnect | Gmail and Drive consent (one-time consent cookie)                                                                 |
| `POST /api/workspaces/{w}/telegram/pairing`, `DELETE …/telegram/chats/{c}`                                             | decide; the person who paired it or an owner to unpair                           | Alert chat pairing                                                                                                |
| `GET/POST /api/workspaces/{w}/schedules`, `PATCH/DELETE …/schedules/{s}`                                               | read; edit to change                                                             | Recurring work with time zone and missed-run policy; DELETE is 204                                                |
| `GET /api/workspaces/{w}/health`, `GET …/health/export`                                                                | member; owner for export                                                         | Workspace health and service objectives; diagnostic download                                                      |
| `GET /api/workspaces/{w}/export`                                                                                       | owner + two-step                                                                 | Full workspace export; one at a time (429), 413 above the size limit                                              |
| `GET /api/workspaces/{w}/relationships`                                                                                | member                                                                           | Client relationship view                                                                                          |
| `GET /api/metrics`                                                                                                     | administrator                                                                    | Prometheus text; 404 when metrics are off                                                                         |
| `GET/POST /api/skills`, `POST /api/skills/{s}/promote`, `…/reject`, `…/evaluation`, `POST /api/skills/rollback`        | administrator + two-step                                                         | Versioned role prompts and the promotion gate                                                                     |
| `POST /api/workspaces/{w}/evaluation-tasks`                                                                            | administrator + two-step, who is also an owner or operator of that workspace     | Evaluation stack only; 404 elsewhere                                                                              |

Membership is checked for workspace resources. Inaccessible resources commonly return 404 to avoid existence disclosure. Owner-only mutations can return 403.

## Contracts

| Request   | Fields                                                                                     |
| --------- | ------------------------------------------------------------------------------------------ |
| Workspace | `name`                                                                                     |
| Document  | `title`, `content`, `source`                                                               |
| Task      | `request`, `client`, `recipient`, `account: "internal-drafts"`, `document_ids`             |
| Decision  | `decision: "approve"` or `"reject"`, `payload_hash` as 64 lowercase hexadecimal characters |

Schemas reject extra fields. UUIDs identify resources. Runtime limits can be stricter than contract maxima. Task evidence requires 1–10 source identifiers belonging to the selected workspace.

## Idempotency, approval and errors

Task creation accepts an 8–120-character workspace-scoped `Idempotency-Key`. Same-input replay returns the original task; different input with the same key returns 409. Full queues return 429. This deduplicates internal submission, not future external effects.

Review the task detail's complete approval artifact, then submit its returned payload hash. Actor/workspace/task/expiry/source identity changes, expiration, hash mismatch or replay return 409. Only account `internal-drafts` and operation `record_draft_and_commitments` can commit. The receipt proves internal atomic state; no message is sent. Rejection settles without that commit. Already-settled cancellation returns 409.

Other expected classes: 401 authentication; 403 origin/CSRF/ownership/operation; 404 inaccessible resource/evidence; 413 body size; 415 media type; 422 schema/runtime limit; 429 admission/rate limiting. Expose failures clearly, preserve intended idempotency and request a new artifact when approval is stale. Never blindly retry a future external action whose provider outcome is uncertain.
