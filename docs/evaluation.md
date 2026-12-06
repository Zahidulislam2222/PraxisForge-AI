# Evaluation and release evidence

## What was exercised

The release accepted on 15 October 2026 passed ten bounded core criteria with an explicit qualification: dashboard counts describe the most recent 100 tasks, not authoritative aggregate queue totals. Evidence combines deterministic regressions, actual browser operation, real inference and isolated recovery. These forms of evidence answer different questions.

| Layer                    | Recorded result                                                                                               | Limit                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| Frontend regression      | 26 tests, TypeScript, lint, format and production build passed                                                | Does not replace actual browser behavior                                             |
| Backend regression       | 23 tests against real PostgreSQL in the immutable image                                                       | Defined cases, not exhaustive hostile-tenant testing                                 |
| Public browser           | 20 routes/20 hrefs, 30 responsive checks, 7 axe scans, 16 native interactions                                 | Sampled layouts and accessibility rules                                              |
| Owner UI                 | 21 viewport checks, 10 axe scans, no violations/overflow                                                      | No universal accessibility certification                                             |
| Authentication edge      | Twelve reserved fake identities returned six 401 and six 429 responses                                        | Defined probe, not a large denial-of-service test                                    |
| Live workflow            | Worker interruption, natural fenced recovery, three actual Hermes roles, exact approval and persisted outcome | One successful task, not a statistical benchmark                                     |
| Recovery                 | Encrypted off-host PostgreSQL snapshot restored separately; schema/11 business tables matched                 | Same-host isolated database, not replacement-host recovery                           |
| Artifact confidentiality | 152 export files checked against 16 actual secret values and encoded variants; no matches                     | Known-value scan plus pattern scanning; not a proof against all possible disclosures |

Real workflow verification covered evidence save, durable task submission, source-backed draft and two commitments, changed-hash rejection, native approval, replay rejection, receipt download, persisted episode/history after reload and logout. A semantic review checked seven expected facts against source material. Generated wording still requires editorial review; source support does not make every sentence necessary or well written.

Production model times were 201.60, 268.13 and 396.59 seconds across coordinator, researcher and operator, totaling 866.32 seconds. These CPU timings establish that the configured bounded flow completed. They do not establish p95 latency, throughput, multilingual quality or reliable service for simultaneous users.

## Security and supply-chain gates

Recorded release gates included Gitleaks, Semgrep, backend Bandit severity checks and dependency advisory audits, alongside independent source review. Public source/export scans found no reported secrets; frontend and locked Python audits reported no known vulnerabilities at the time checked. Private operator tooling has documented reviewed low/generic scanner advisories rather than suppressed findings. Security tooling and advisories change: rerun on the actual publication/release revision.

Actual browser logs retain expected anonymous authentication failures and blocked Cloudflare analytics injections. No JavaScript page errors were observed. Do not convert that into a claim of zero console observations. The current mobile gate waits for complete engine metadata before checking geometry, so a loading state cannot conceal later overflow.

## Release 10 evaluations (6 December 2026)

Every held-out set below was written by a separate agent, registered in `backend/evals/heldout-ledger.json` before its run, used once and then marked spent. Data is synthetic. The manifest of all sets with hashes, origin, split and spent status is `backend/evals/datasets.json`; `backend/evals/dataset_check.py` (run in CI) checks hashes, spent status in both directions and leakage of held-out questions into development sets or maintained knowledge.

| Evaluation | Result | Verdict and limits |
| --- | --- | --- |
| Workflow, 100 frozen cases × 3 runs (hosted Haiku) | 262/300 = 0.873 (Wilson 95% 0.831–0.906); drafts accepted 211/249, unsupported requests blocked 51/51 | **Failed** the proposed 0.90 target. Main miss: over-blocking requests the evidence did support |
| Non-LLM baseline, same 100 cases and grader | 69/100: drafts 69/83, blocked 0/17 (it never blocks) | The grader's mention checks barely separate the agent's drafts (0.847) from a mail-merge of the evidence (0.831). The measured value of the agent on this set is refusing unsupported requests. A better draft grader needs human or model judgement and was not built |
| Public help assistant, 40 blind cases (local model, answer check) | answerable 12/24 = 0.50, unanswerable refused 16/16, p95 39 s | **Failed** (needs 0.80). The local answer check rejects correct answers too often. The public widget stays hidden |
| Administrator assistant, 16 blind cases | answerable 8/10 = 0.80 (Wilson 0.49–0.94), refused 6/6, p95 36 s | Passed at the threshold on a small sample; not a claim of 80% accuracy |
| Adversarial suite, 53 listed tests in 7 categories | 90/90 runs passed | Zero unauthorized actions observed in this suite. This is not a proof that none is possible |
| Promotion failure drill | A held-out case copied into a development set is caught by the leakage check; contract-violating, regressive, below-floor and partially evaluated skill versions are refused | Synthetic candidates; skill evaluation is off in production |

**Adaptation (not executed).** A parameter-efficient fine-tune of the local role model was planned as the next comparison: LoRA adapters (Hugging Face TRL `SFTTrainer` with PEFT `LoraConfig`, rank 8–16 on the attention projections) trained only on development-set evidence/draft pairs, the base weights frozen, then scored on a fresh held-out set with the same grader against the base model and the baseline. It is unexecuted: this workstation has no GPU and a CPU run of a 4B model is impractical. No result is claimed.

## Future evaluation program

Create a frozen, permission-reviewed task set with unambiguous expected commitments, cited facts, missing/conflicting sources and malicious source instructions. Keep development, tuning and held-out test cases separate. Record model/source/prompt/configuration hashes, per-case outputs, attempts, latency, resources and human review decisions.

Measure evidence recall, factual support, commitment correctness, unsupported-action avoidance, approval integrity, permission adherence and workflow completion separately. Include a deterministic extraction/routing baseline and single-role comparison before attributing benefit to multiple agents. Repeat stochastic tasks and publish case-level outcomes with uncertainty, not only an average score.

The roadmap proposed at least 100 representative cases repeated three times with a verified-completion target of at least 90%. That evaluation ran on 6 December 2026 and missed the target (0.873, above); a fresh held-out set is needed before the next attempt. Unauthorized-action findings remain release blockers even if average quality is high. Accessibility should add assistive-technology and manual review against [WCAG 2.1](https://www.w3.org/TR/WCAG21/), beyond automated axe rules.
