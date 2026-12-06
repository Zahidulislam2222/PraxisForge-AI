import { z } from "zod";
import operations from "@/data/operations.json";

const units = operations.health.units;

/** Phase 7 schedules (GET /workspaces/{id}/schedules). The template is the task it creates. */
export const cadences = ["interval", "daily", "weekly"] as const;
export type Cadence = (typeof cadences)[number];
export const missedPolicies = ["skip", "run_once"] as const;
export type MissedPolicy = (typeof missedPolicies)[number];

export const scheduleSchema = z.object({
  id: z.string(),
  name: z.string(),
  template: z.object({
    request: z.string(),
    client: z.string(),
    recipient: z.string(),
    account: z.string(),
    document_ids: z.array(z.string()),
  }),
  cadence: z.enum(cadences),
  interval_minutes: z.number().int().nullable(),
  at_time: z.string().nullable(),
  weekday: z.number().int().min(0).max(6).nullable(),
  timezone: z.string(),
  missed_policy: z.enum(missedPolicies),
  paused: z.boolean(),
  next_run_at: z.string().nullable(),
  last_run_at: z.string().nullable(),
});
export type Schedule = z.infer<typeof scheduleSchema>;
export const schedulesSchema = z.array(scheduleSchema);

const occurrenceStatuses = [
  "created",
  "skipped",
  "quota_exceeded",
  "queue_full",
  "invalid",
] as const;
export type OccurrenceStatus = (typeof occurrenceStatuses)[number];

const alertSchema = z.object({
  id: z.string(),
  workspace_id: z.string().nullable(),
  kind: z.string(),
  subject: z.string(),
  severity: z.enum(["critical", "warning"]),
  title: z.string(),
  action: z.string(),
  opened_at: z.string(),
  last_seen_at: z.string(),
});
export type OpenAlert = z.infer<typeof alertSchema>;

const count = z.number().int().nonnegative();

/** GET /workspaces/{id}/health: counts, ages and objectives only (no text). */
export const healthSchema = z.object({
  checked_at: z.string(),
  indicators: z.object({
    queue_oldest_ready_seconds: count.nullable(),
    queue_objective_seconds: count,
    success_rate_24h: z.number().min(0).max(1).nullable(),
    success_objective: z.number().min(0).max(1),
    finished_24h: count,
    worker_heartbeat_seconds: count.nullable(),
    executor_heartbeat_seconds: count.nullable(),
    heartbeat_objective_seconds: count,
    tasks_created_24h: count,
    daily_task_quota: count,
  }),
  tasks: z.record(z.string(), count),
  connections: z.record(z.string(), count),
  alerts: z.array(alertSchema),
  schedules: z.array(
    z.object({
      id: z.string(),
      name: z.string(),
      paused: z.boolean(),
      next_run_at: z.string().nullable(),
      last_run_at: z.string().nullable(),
      last_status: z.enum(occurrenceStatuses).nullable(),
      last_lateness_seconds: count.nullable(),
    }),
  ),
});
export type Health = z.infer<typeof healthSchema>;

export type Verdict = "ok" | "breach" | "unknown";

export type Degradation = {
  level: "ok" | "warning" | "critical";
  /** Distinct open alert titles (fixed catalog texts), at most three. */
  titles: string[];
};

/**
 * The console banner's reading (E10): critical when a critical alert is open or a service
 * heartbeat is outside its objective; warning for warning alerts or a queue outside its
 * objective; otherwise ok. A missing heartbeat reading is not treated as a breach.
 */
export function degradation(health: Health): Degradation {
  const i = health.indicators;
  const stale = [i.worker_heartbeat_seconds, i.executor_heartbeat_seconds].some(
    (age) => withinObjective(age, i.heartbeat_objective_seconds) === "breach",
  );
  const critical =
    stale || health.alerts.some((alert) => alert.severity === "critical");
  const queueLate =
    withinObjective(i.queue_oldest_ready_seconds, i.queue_objective_seconds) ===
    "breach";
  const level = critical
    ? "critical"
    : health.alerts.length > 0 || queueLate
      ? "warning"
      : "ok";
  const titles = [...new Set(health.alerts.map((alert) => alert.title))].slice(
    0,
    3,
  );
  return { level, titles };
}

/** Whether a "lower is better" age meets its objective. No reading is "unknown", never "ok". */
export function withinObjective(
  value: number | null,
  objective: number,
): Verdict {
  if (value === null) return "unknown";
  return value <= objective ? "ok" : "breach";
}

/** Success-rate verdict against a target share (for example 0.95). */
export function rateVerdict(rate: number | null, target: number): Verdict {
  if (rate === null) return "unknown";
  return rate >= target ? "ok" : "breach";
}

/** A short human duration: 45 s, 12 min, 3 h, 2 d. */
export function duration(seconds: number | null): string {
  if (seconds === null) return units.none;
  const [unit, size] =
    seconds < 60
      ? (["seconds", 1] as const)
      : seconds < 3600
        ? (["minutes", 60] as const)
        : seconds < 86400
          ? (["hours", 3600] as const)
          : (["days", 86400] as const);
  return units[unit].replace("{n}", String(Math.floor(seconds / size)));
}

export type ScheduleDraft = {
  name: string;
  request: string;
  client: string;
  recipient: string;
  documentId: string;
  cadence: Cadence;
  intervalMinutes: number;
  atTime: string;
  weekday: number;
  timezone: string;
  missedPolicy: MissedPolicy;
};

/** The POST body for a new schedule: only the fields its cadence uses. */
export function scheduleBody(draft: ScheduleDraft) {
  return {
    name: draft.name.trim(),
    template: {
      request: draft.request.trim(),
      client: draft.client.trim(),
      recipient: draft.recipient.trim(),
      account: "internal-drafts",
      document_ids: [draft.documentId],
    },
    cadence: draft.cadence,
    interval_minutes:
      draft.cadence === "interval" ? draft.intervalMinutes : null,
    at_time: draft.cadence === "interval" ? null : draft.atTime,
    weekday: draft.cadence === "weekly" ? draft.weekday : null,
    timezone: draft.timezone,
    missed_policy: draft.missedPolicy,
  };
}

/** The browser's own IANA zone, or UTC when it cannot say. */
export function browserZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}
