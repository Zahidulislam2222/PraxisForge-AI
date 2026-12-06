# Privacy, data lifecycle and legal applicability

This guide describes how the product handles data today (release 14, 7 December 2026) and the decisions an operator must make before accepting real personal data. Legal facts were checked on 7 December 2026. It is not a compliance certificate or a substitute for jurisdiction-specific review. Public service notices are available on the website's [privacy](https://praxisforge.zahidul-islam.com/legal/privacy/), [terms](https://praxisforge.zahidul-islam.com/legal/terms/), [cookies](https://praxisforge.zahidul-islam.com/legal/cookies/) and [accessibility](https://praxisforge.zahidul-islam.com/accessibility/) pages.

## Actual data flow

| Data                               | Use and location                                             | Current lifecycle                                                                      |
| ---------------------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------------------- |
| Account email/password hash        | PostgreSQL authentication                                    | Owner-managed; no self-service account deletion                                        |
| Opaque session/CSRF hashes         | PostgreSQL; secure browser cookies hold token values         | Configured expiry; logout revokes; expired records cleaned on successful login         |
| Login-attempt key/time             | PostgreSQL security limiting                                 | Key hashes email/client address; older attempts cleaned on successful login            |
| Workspace text and source metadata | PostgreSQL evidence and selected model context               | Versioned active sources; deletion clears selected row content/removes retrieval       |
| Requests/drafts/recipient details  | Tasks, events, approvals, commitments, receipts and episodes | Retained business history for the life of the workspace; owner export (below)          |
| Inference context/output           | Private local model and bounded application processing       | Temporary runtime handling; verify model/host logs and storage independently           |
| Edge/host request metadata         | Hosting/TLS/CDN infrastructure                               | Operator/provider settings; no claimed universal retention period                      |
| Database backups                   | Encrypted off-host artifacts                                 | Full dumps include authentication records; retention/deletion remains operator-managed |

## Retention, export and deletion

- **Owner export.** A workspace owner with two-step sign-in can download the workspace's business records as JSON (Health tab, `GET /api/workspaces/{id}/export`): documents, deletion records, tasks and their events, approvals, receipts, commitments, memory, batches, actions and their history, connections (account and status only), schedules and the audit log. It contains no password hashes, two-step secrets, recovery codes, sessions or connection tokens. Each export, and each refused one, is audited. A workspace larger than `PRAXIS_EXPORT_MAX_BYTES` is refused, not truncated; the operator then exports the database. One export runs at a time per API process; a second request at the same moment is asked to try again. An export briefly needs about two to three times `PRAXIS_EXPORT_MAX_BYTES` of API memory, so keep the limit well below the API container's memory.
- **Purged automatically.** Resolved alerts (with their delivered notifications) after `PRAXIS_RETENTION_ALERT_DAYS` (90), assistant feedback verdicts after `PRAXIS_RETENTION_FEEDBACK_DAYS` (180) and schedule run history after `PRAXIS_RETENTION_OCCURRENCE_DAYS` (90), checked hourly. Open alerts are never purged.
- **Kept.** Tasks, events, approvals, receipts, actions and the audit log are business records kept for the life of the workspace; there is no automatic purge of them. Login attempts and sessions are cleaned as described above.
- **Deletion limit.** Deleting a document removes its text, chunks and derived memory, and leaves a deletion record. Drafts, approvals and receipts produced earlier from that document are business records and keep what they said; they appear in the export.

The current configured session duration is eight hours. Duration is configurable; cookie expiry does not erase all historical business data. Source deletion is not complete erasure: older versions, drafts, events, receipts, episodes, logs and existing backups may contain derived or copied material. Do not promise immediate global deletion.

**Providers that can receive data.** Production inference runs on a local model; hosted inference is switched off, and when an operator enables it the documented gate allows synthetic data only. Since release 09, an approved action can send content through Google (Gmail, Drive) and Telegram, for accounts and recipients the operator controls; those providers process that content under their own terms. Hosting, edge delivery (Cloudflare), logs, browser storage and backups also process data. Cloudflare analytics injection is blocked by the site's Content Security Policy in browser checks; this does not mean the CDN handles no request metadata. There are no advertising cookies and no optional-tracker consent manager, because no optional tracker is used.

## US applicability

The US has no single federal privacy law. These rules can apply, depending on the operator, the users and the data:

- **FTC Act, Section 5.** Published privacy and security statements must be honoured, and safeguards must fit the data. See the [FTC privacy and security guidance](https://www.ftc.gov/business-guidance/privacy-security).
- **State comprehensive privacy laws.** About twenty states had comprehensive consumer privacy laws in effect by mid-2026, more are enacted for later years according to legal trackers, and each has its own thresholds. Indiana, Kentucky and Rhode Island took effect on 1 January 2026, for example. Check each state's thresholds against the operator's actual users before onboarding. A legal tracker such as the [IAPP state privacy tracker](https://iapp.org/resources/article/us-state-privacy-legislation-tracker/) is a starting point, not legal advice.
- **California.** The CCPA (as amended by the CPRA) applies only to businesses that meet its statutory thresholds; see the [California Attorney General's CCPA page](https://oag.ca.gov/privacy/ccpa). CalOPPA separately requires a conspicuous privacy policy for commercial websites or online services that collect personal information from California residents; see the [CalOPPA explanation](https://oag.ca.gov/node/36676). Where required, recognised opt-out signals such as Global Privacy Control must be honoured. The product does not sell or share personal data for advertising.
- **Sector and children's rules.** HIPAA, GLBA, FERPA and COPPA are outside the supported use. The product is not offered for protected health information, financial-account data, student records or children's data. It provides no HIPAA business associate agreement.
- **Breach notification.** Every state has a breach-notification law with its own triggers and deadlines. The operator must map them before admitting real personal data.

## EU applicability

**GDPR.** Before onboarding EU personal data, assess:

- territorial scope;
- purposes;
- controller and processor roles;
- lawful basis;
- notices;
- processor agreements (Article 28);
- records of processing (Article 30);
- security (Article 32);
- data-protection impact assessment where required (Article 35);
- rights handling;
- storage limitation;
- lawful international transfers (Chapter V).

Hosting location alone does not decide whether GDPR applies. The product does not supply a signed data processing agreement, standard contractual clauses, a DPIA or a transfer assessment. Those are made per deployment. The official text is on [EUR-Lex](https://eur-lex.europa.eu/eli/reg/2016/679/oj).

**Breaches.** The [EDPB guidance on Article 33](https://www.edpb.europa.eu/sme/assess-the-risks/data-breaches_en) covers notifiable personal-data breaches. A controller notifies the supervisory authority without undue delay and, where feasible, within 72 hours of becoming aware, unless the breach is unlikely to result in a risk. Communication to individuals under Article 34 is assessed separately. The operations runbook has an incident section; the competent authority and legal owner are named per deployment.

**EU AI Act** ([Regulation (EU) 2024/1689](https://eur-lex.europa.eu/eli/reg/2024/1689/oj)):

- **Transparency.** Article 50 obligations apply from 2 August 2026. People must be told when they interact with an AI system, and AI-generated content must be marked where the Article requires it. The product identifies its assistant as AI at first interaction. Every outgoing message is a human-approved draft, except automatic operator alerts, which carry identifiers only.
- **Literacy.** AI-literacy duties under Article 4 have applied since 2 February 2025.
- **High risk.** According to practitioner reports on the 2026 "Digital Omnibus" amendment (confirm the adopted text on EUR-Lex), stand-alone high-risk obligations under Annex III move to 2 December 2027, and those embedded in regulated products move to 2 August 2028. Check the consolidated text on EUR-Lex before relying on these dates.
- **Supported use.** It excludes Annex III high-risk uses: employment, credit, education, essential services, law enforcement, migration and similar decisions about people. Deploying it for such a use needs its own conformity assessment.

The Commission's [AI Act overview](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai) summarizes the risk classes. Human review and AI identification do not by themselves establish compliance.

**Accessibility.** The European Accessibility Act has applied since 28 June 2025 to certain consumer products and services. The public website targets WCAG 2.2 AA. Automated axe scans and keyboard checks are recorded, but no formal conformance audit has been done.

## Operator checklist

Identify the legal operator and public contact, processing purposes, user population and jurisdictions. Inventory actual hosting/edge/backup providers, locations, contracts and transfer arrangements. Choose documented retention periods by data class; implement deletion/export verification before promising automation. Keep backup retention and restored-data deletion reconciliation consistent. Establish identity verification for rights requests, breach triage and a lawful response process. Reassess before enabling a connector for non-owner accounts or admitting unrelated customers. Status of each legal workstream is in the [roadmap](roadmap.md) (item 9).

Users must have permission to submit source material and use generated drafts. Model/dependency licenses and source rights are separate; see [third-party notices](../THIRD_PARTY_NOTICES.md). Accessibility testing targets [WCAG 2.2](https://www.w3.org/TR/WCAG22/) AA, with no blanket conformance or ADA compliance claim. The maintained public contact is [muhammadzahidulislam2222@gmail.com](mailto:muhammadzahidulislam2222@gmail.com).
