# Scalability, availability and recovery objectives

This page sets out three things: what has been measured, what the service objectives are, and how the system is designed to grow toward 1,000,000+ concurrent users. Measured numbers are labelled **Measured**. Targets and designs are labelled **Objective** or **Planned**. A target is not an achieved result and is not a contractual SLA.

## Measured today

| What                           | Result                                                                                                                                                                                                    | Scope and limits                                                                                                                                            |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Load test, 500 simulated users | 5-minute run after a 2-minute ramp. Traffic mix: 60% reads, 25% search, 10% assistant, 5% task submissions. 9,883 requests, 0 errors, about 30 requests/s. p95 was 14.1 s for reads and 19.5 s for search | One API process with the local model on the same PC, synthetic data. The single API process was the bottleneck; the database peaked at 5 active connections |
| Same test, first run           | 23% of connections dropped by the web front                                                                                                                                                               | Fixed by raising the proxy connection limit. That fix is now in the lab configuration                                                                       |
| Quotas under load              | 452 of 459 task submissions were refused with 429 by the daily workspace quota                                                                                                                            | Behaved as designed. Admission control protects the inference queue                                                                                         |
| Restore drill                  | A clean database was ready in 6 s; restore and verification took 3 s (35 tables, 57 rows). Application start on a restored copy took about 68 s, measured in the release-10 upgrade                       | Small dataset, local destination. Under 2 minutes for this dataset, excluding host provisioning, DNS and credential retrieval: not a host-failure RTO       |
| Workflow model time            | 866 s of CPU model work for one three-role workflow                                                                                                                                                       | One run on a CPU-only host. Not a latency distribution                                                                                                      |
| Deployment downtime            | Release 11: the API was unavailable for 59 s during the switch. Releases 12 to 14 (website only): no core downtime                                                                                        | Single-server releases; zero-downtime core deploys are planned with API replicas                                                                            |

## Service objectives (Objective)

Each objective is measured over a rolling 30-day window.

| Indicator                 | Objective                                         | Error budget          | Measured today                                                                     |
| ------------------------- | ------------------------------------------------- | --------------------- | ---------------------------------------------------------------------------------- |
| Public page availability  | 99% of 1-minute checks succeed                    | 7.2 hours per 30 days | Not yet: no continuous external check                                              |
| Valid API request success | 99% of valid requests answer without a 5xx error  | 1% of valid requests  | Metrics exist (`/api/metrics`); no 30-day history yet                              |
| Durable task outcome      | Every accepted task reaches a recorded outcome    | Zero lost tasks       | Observed in failure drills; no task was lost                                       |
| Read latency              | p95 under 1 s at stage B                          | —                     | p95 14 s at 500 users on one process (above)                                       |
| Recovery point (RPO)      | At most 24 hours now; minutes after WAL archiving | —                     | Not bounded: backups are not scheduled yet (planned)                               |
| Recovery time (RTO)       | At most 4 hours                                   | —                     | Under 2 minutes for a database restore on a small dataset (not a host-failure RTO) |

How the 99% budget is calculated: 30 days × 24 hours × 1% = **7.2 hours**. For comparison, 99.9% would allow 43.2 minutes, and 99.95% would allow 21.6 minutes. Higher targets need the redundancy of stage C, because a single server cannot meet them through a host failure or an operating-system patch.

**Counting rules.**

- Service-caused errors and timeouts count against the objective.
- Expected rejections do not: invalid sign-in, CSRF failures, contract violations and policy denials.
- Capacity rejections (429) are tracked as a separate indicator, so overload cannot be hidden as user error.
- Planned maintenance is reported, not silently subtracted.

**When the budget runs out:**

- New feature rollout stops.
- Reliability and security repair come first until the indicator recovers.
- Planned: an alert will fire when the budget is burning fast (2% in an hour) and when it is burning slowly (10% in three days). Burn-rate alerting does not exist yet.

This policy follows [Google SRE's error-budget guidance](https://sre.google/workbook/error-budget-policy/).

Availability does not replace correctness. Permission enforcement, exact approvals and receipt integrity have their own release gates even when uptime is on target.

## Designed for 1,000,000+ concurrent users (Planned)

A concurrent user is a connected session. It is not the same as a registered user or a running model task. The design sizes each resource separately, because browsing, API calls, waiting approvals and model inference cost very different amounts.

### Planning arithmetic

This is arithmetic, not a benchmark:

| Assumption                                                          | Result                                                       |
| ------------------------------------------------------------------- | ------------------------------------------------------------ |
| 1,000,000 connected sessions; 5% make one API request every 10 s    | 5,000 requests/s average; plan for 15,000/s with a 3× burst  |
| At 500 requests/s per stateless API replica (to be measured)        | 30 replicas at the burst, plus N+2 per zone                  |
| 0.01% of sessions submit one workflow per minute                    | 100 submissions/min, about 1.67/s                            |
| With today's 866 s of CPU model time per workflow                   | About 1,444 busy workflow slots, or 2,407 at 60% utilization |
| With GPU inference at an assumed 20 s per workflow (to be measured) | About 34 busy slots, or 56 at 60% utilization                |

The inference rows show why the first scale investment is inference hardware, not more API servers. Every assumption marked "to be measured" must be replaced by a load-test result before a stage opens.

### Architecture by layer

| Layer          | Today (stage A)                        | At 1M+ (stage D)                                                                                                                                                                                 |
| -------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Static website | Nginx behind a CDN                     | CDN serves every page and asset from object storage; the origin only handles cache misses                                                                                                        |
| API            | One FastAPI process                    | Stateless replicas in several zones behind a load balancer; autoscaling on latency and saturation; central session revocation                                                                    |
| Live updates   | Polling                                | Authenticated, resumable event streams, tested for fan-out and reconnect storms                                                                                                                  |
| Admission      | Workspace quotas and fair claiming     | Same rules per region, plus a queue between admission and inference with backpressure and per-workspace weighted fairness                                                                        |
| Database       | One PostgreSQL with row-level security | A managed primary per region with synchronous standby; read replicas for stale-tolerant reads; partitioned task and event history; connection pooling. Approvals and commits stay on the primary |
| Inference      | Local CPU model                        | GPU pools per model and task class, batching, token budgets enforced at admission                                                                                                                |
| Connectors     | One executor                           | Executor pool with provider rate limits; idempotency keys and reconciliation unchanged                                                                                                           |
| Recovery       | Manual encrypted backups               | Continuous WAL archiving, point-in-time recovery, cross-region backup copies, tested regional failover with fencing                                                                              |
| Observability  | Logs, metrics, health view, alerts     | Central metrics, logs and traces with per-region SLO dashboards and on-call alert routing                                                                                                        |

Horizontal scaling must never create two owners for a task or bypass an approval. Leases, fencing and digest-bound approvals stay the rules at every stage. Database sharding is considered only after measured contention, and only with tested migration and reconciliation.

### Evidence gate for each stage

| Stage gate                 | Required before it opens                                                                                                         |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| A → B (500 to 1,000 users) | Repeated load test with p95 under 1 s for reads and 0 errors; scheduled backups with a measured restore                          |
| B → C (10,000 to 100,000)  | Distributed load test; zone failure drill; replica lag and pool exhaustion tested; per-tenant fairness under contention          |
| C → D (1M+)                | Sustained multi-region load test; a regional failover drill within RTO; a measured cost envelope; an independent security review |

Every gate records duration, p50/p95/p99 latency, errors, queue growth, correctness, resource use and spend. Load tests run on isolated infrastructure with synthetic data. Paid infrastructure or paid load tests need a separate cost approval first.
