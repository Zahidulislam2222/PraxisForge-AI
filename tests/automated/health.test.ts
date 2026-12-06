import { describe, expect, it } from "vitest";
import {
  degradation,
  duration,
  healthSchema,
  rateVerdict,
  scheduleBody,
  withinObjective,
} from "@/lib/health";
import operations from "@/data/operations.json";

const draft = {
  name: " Weekly follow-up ",
  request: " Prepare the weekly follow-up. ",
  client: "Synthetic client",
  recipient: "morgan@example.test",
  documentId: "11111111-1111-4111-8111-111111111111",
  cadence: "weekly" as const,
  intervalMinutes: 60,
  atTime: "09:30",
  weekday: 0,
  timezone: "Asia/Dhaka",
  missedPolicy: "skip" as const,
};

describe("schedules", () => {
  it("sends only the fields its cadence uses", () => {
    const weekly = scheduleBody(draft);
    expect(weekly).toMatchObject({
      name: "Weekly follow-up",
      cadence: "weekly",
      interval_minutes: null,
      at_time: "09:30",
      weekday: 0,
    });
    expect(weekly.template.account).toBe("internal-drafts");
    const interval = scheduleBody({ ...draft, cadence: "interval" });
    expect(interval).toMatchObject({
      interval_minutes: 60,
      at_time: null,
      weekday: null,
    });
    expect(scheduleBody({ ...draft, cadence: "daily" }).weekday).toBeNull();
  });

  it("has copy for every cadence, missed policy and occurrence status", () => {
    expect(Object.keys(operations.schedules.cadences)).toEqual([
      "interval",
      "daily",
      "weekly",
    ]);
    expect(Object.keys(operations.schedules.missedPolicies)).toEqual([
      "skip",
      "run_once",
    ]);
    expect(operations.schedules.weekdays).toHaveLength(7);
    expect(Object.keys(operations.health.lastStatus).sort()).toEqual(
      ["created", "invalid", "queue_full", "quota_exceeded", "skipped"].sort(),
    );
    expect(operations.tabs).toHaveLength(11);
  });
});

describe("health", () => {
  it("never calls a missing reading healthy", () => {
    expect(withinObjective(null, 60)).toBe("unknown");
    expect(withinObjective(60, 60)).toBe("ok");
    expect(withinObjective(61, 60)).toBe("breach");
    expect(rateVerdict(null, 0.95)).toBe("unknown");
    expect(rateVerdict(0.94, 0.95)).toBe("breach");
    expect(rateVerdict(1, 0.95)).toBe("ok");
  });

  it("formats durations", () => {
    expect(duration(null)).toBe("—");
    expect(duration(45)).toBe("45 s");
    expect(duration(720)).toBe("12 min");
    expect(duration(3 * 3600 + 5)).toBe("3 h");
    expect(duration(2 * 86400)).toBe("2 d");
  });

  it("accepts the API's health shape and refuses unknown alert severities", () => {
    const body = {
      checked_at: "2026-12-06T10:00:00Z",
      indicators: {
        queue_oldest_ready_seconds: null,
        queue_objective_seconds: 900,
        success_rate_24h: 0.5,
        success_objective: 0.95,
        finished_24h: 2,
        worker_heartbeat_seconds: 3,
        executor_heartbeat_seconds: null,
        heartbeat_objective_seconds: 180,
        tasks_created_24h: 4,
        daily_task_quota: 200,
      },
      tasks: { queued: 1 },
      connections: {},
      alerts: [
        {
          id: "a",
          workspace_id: null,
          kind: "executor_stale",
          subject: "executor-1",
          severity: "critical",
          title: "The action executor has stopped reporting",
          action: "Check it.",
          opened_at: "2026-12-06T09:00:00Z",
          last_seen_at: "2026-12-06T10:00:00Z",
        },
      ],
      schedules: [],
    };
    expect(healthSchema.parse(body).alerts).toHaveLength(1);
    body.alerts[0].severity = "page-everyone";
    expect(() => healthSchema.parse(body)).toThrow();
  });
});

describe("degradation banner reading (E10)", () => {
  const base = {
    checked_at: "2026-12-06T12:00:00Z",
    indicators: {
      queue_oldest_ready_seconds: null,
      queue_objective_seconds: 600,
      success_rate_24h: null,
      success_objective: 0.95,
      finished_24h: 0,
      worker_heartbeat_seconds: 5,
      executor_heartbeat_seconds: 5,
      heartbeat_objective_seconds: 120,
      tasks_created_24h: 0,
      daily_task_quota: 100,
    },
    tasks: {},
    connections: {},
    alerts: [],
    schedules: [],
  };
  const alert = (severity: "critical" | "warning", title: string) => ({
    id: title,
    workspace_id: null,
    kind: "worker_stale",
    subject: "primary",
    severity,
    title,
    action: "Check it.",
    opened_at: "2026-12-06T11:00:00Z",
    last_seen_at: "2026-12-06T12:00:00Z",
  });

  it("is quiet when everything is within objective", () => {
    expect(degradation(healthSchema.parse(base)).level).toBe("ok");
  });

  it("is critical for a stale heartbeat or a critical alert, warning otherwise", () => {
    const stale = {
      ...base,
      indicators: { ...base.indicators, worker_heartbeat_seconds: 900 },
    };
    expect(degradation(healthSchema.parse(stale))).toEqual({
      level: "critical",
      titles: [],
    });
    const warned = { ...base, alerts: [alert("warning", "Late")] };
    expect(degradation(healthSchema.parse(warned)).level).toBe("warning");
    const both = {
      ...base,
      alerts: [
        alert("warning", "Late"),
        alert("critical", "Stopped"),
        alert("critical", "Stopped"),
      ],
    };
    expect(degradation(healthSchema.parse(both))).toEqual({
      level: "critical",
      titles: ["Late", "Stopped"],
    });
  });

  it("does not treat a missing heartbeat reading as a breach", () => {
    const unknown = {
      ...base,
      indicators: { ...base.indicators, executor_heartbeat_seconds: null },
    };
    expect(degradation(healthSchema.parse(unknown)).level).toBe("ok");
  });
});
