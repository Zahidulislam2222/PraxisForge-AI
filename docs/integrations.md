# Integration status

Capabilities are explicit. A dependency's upstream features do not automatically become product features. The authenticated capabilities endpoint lists the connector kinds the code knows. The Connections tab shows whether connectors are switched on (`PRAXIS_CONNECTORS_ENABLED`: on in production, off in the [lab](lab.md)). The table describes release 10, verified on 6 December 2026.

| Capability | Current behavior | Further work |
| --- | --- | --- |
| Hermes Agent | Pinned agent runtime; three isolated roles, tools and egress disabled, strict artifact validation; versioned role prompts with an evaluation gate | Broader execution only behind the same approval boundary |
| Local inference | Ollama with a pinned quantized model and thread count; private runtime and no paid fallback | Accelerator scheduling, wider model comparisons |
| Knowledge | Versioned text sources with role restrictions, hybrid lexical + pgvector search, citations, deletion records re-applied after restores | File extraction and OCR |
| Internal actions | Exact human approval, atomic draft/commitments/receipt/episode | — |
| Email (Gmail) | `gmail.readonly` + `gmail.compose`. Reads only messages with the configured test subject; sends `send_email` only after digest approval, to configured owner-controlled recipients | Wider recipients only with a new policy version and review |
| Drive | `drive.file`: reads and uploads only files this application created (`upload_file`) | Docs/Sheets/Slides editing is not offered |
| Messaging (Telegram) | Pairing by one-time code; owner alerts (`notify`) to paired chats; unpair by the person who paired it or an owner | Webhook ingestion is not offered |
| CRM | Self-hosted simulator (`simulator-crm`) for tests only | A real CRM needs the admission contract below |
| Identity | Owner bootstrap, invitations, four workspace roles, TOTP two-step sign-in with recovery codes, row-level security | OIDC/passkeys, self-service authenticator reset |
| Scheduling | Recurring work with time zone and daylight-saving rules, occurrence keys, missed-run policy, workspace quotas and fair claiming | — |
| Clouds | Self-hosted installation; small free-tier receipt validators on AWS Lambda and Google Cloud Run; documentation site on Azure Static Web Apps | No assumed ongoing free eligibility |

**Who connects.** An owner or approver with two-step sign-in starts a Gmail or Drive connection. Google consent happens in the person's own browser, and the callback is bound to a one-time cookie set when they started. Only the person who connected an account, or an owner, may disconnect it. Provider secrets live only in the executor's environment. The API and worker never hold them.

## Connector admission contract

A new connector must declare the account owner, minimal scopes, allowed operations, destination policy, input/output schemas, rate limits, token lifecycle, audit fields and reconciliation strategy. Agents may propose an action; a separate deterministic executor must hold credentials and enforce policy. An unrestricted tool call is not an acceptable substitute.

Before activation, test two distinct accounts, revoked/expired tokens, forged callback state, repeated webhooks, provider throttling and timeouts before/after possible acceptance. Unknown outcomes require reconciliation rather than automatic resend. Record actual supported operations: a Drive read integration, for example, does not establish Docs/Sheets/Slides editing.

Changing provider, model or connector must pass configuration, privacy, licensing, security and quality review. Added service charges require an explicit cost decision; local inference has hardware and operating costs even without per-call API billing. See the [roadmap](roadmap.md) for incremental admission gates.
