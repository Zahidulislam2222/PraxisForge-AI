"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { operationsContent, settings } from "@/lib/content";
import {
  duration,
  type Health,
  healthSchema,
  rateVerdict,
  type Verdict,
  withinObjective,
} from "@/lib/health";
import { ApiError, coreApi, userMessage } from "@/lib/operations";

const t = operationsContent.health;

function Indicator({
  label,
  value,
  objective,
  verdict,
}: {
  label: string;
  value: string;
  objective?: string;
  verdict: Verdict;
}) {
  return (
    <div className={`real-indicator real-indicator-${verdict}`}>
      <span>{label}</span>
      <strong>{value}</strong>
      <span className="real-small">
        {t.verdicts[verdict]}
        {objective ? ` · ${t.objective} ${objective}` : ""}
      </span>
    </div>
  );
}

export function HealthPanel({
  workspace,
  isOwner,
  active,
  onSessionExpired,
}: {
  workspace: string;
  isOwner: boolean;
  /** The Health tab is showing: read now and keep it current. */
  active: boolean;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [health, setHealth] = useState<Health | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  const [exporting, setExporting] = useState(false);
  const mounted = useRef(true);
  const request = useRef(0);
  const base = `/workspaces/${workspace}/health`;

  const load = useCallback(async () => {
    const ticket = ++request.current;
    try {
      const next = healthSchema.parse(await coreApi(base));
      if (!mounted.current || ticket !== request.current) return;
      setHealth(next);
      setState("ready");
    } catch (problem) {
      if (!mounted.current || ticket !== request.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else {
        console.error(problem);
        setState((previous) => (previous === "ready" ? previous : "error"));
      }
    }
  }, [base, onSessionExpired]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (!active) return;
    const first = window.setTimeout(() => void load(), 0);
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, settings.core.pollMilliseconds);
    return () => {
      window.clearTimeout(first);
      window.clearInterval(timer);
    };
  }, [active, load]);

  /** Saves JSON as a file; the object URL is released after the browser has started the download. */
  function download(data: unknown, name: string) {
    const blob = new Blob([JSON.stringify(data, null, 2)], {
      type: "application/json",
    });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
  }

  async function exportDiagnostics() {
    try {
      const data = await coreApi(base + "/export");
      download(data, `praxisforge-diagnostics-${workspace}.json`);
      setFailure("");
      setNotice(t.exported);
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else console.error(problem);
    }
  }

  async function exportWorkspace() {
    if (exporting) return;
    setExporting(true);
    setNotice("");
    setFailure("");
    try {
      const data = await coreApi(`/workspaces/${workspace}/export`);
      download(data, `praxisforge-workspace-${workspace}.json`);
      if (mounted.current) setNotice(t.workspaceExported);
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else if (mounted.current)
        setFailure(
          problem instanceof ApiError && problem.status === 413
            ? t.exportTooLarge
            : userMessage(problem),
        );
    } finally {
      if (mounted.current) setExporting(false);
    }
  }

  if (state === "loading" && !health)
    return <p className="real-muted">{t.loading}</p>;
  if (state === "error" && !health)
    return (
      <p role="alert" className="real-error">
        {t.loadError}
      </p>
    );
  if (!health) return null;
  const i = health.indicators;
  const heartbeat = duration(i.heartbeat_objective_seconds);
  return (
    <>
      <section className="real-card" aria-labelledby="health-title">
        <h2 id="health-title">{t.title}</h2>
        <p className="real-muted">{t.intro}</p>
        <p className="real-small">
          {t.checked}: {new Date(health.checked_at).toLocaleString()}
        </p>
        <div className="real-indicators">
          <Indicator
            label={t.indicators.queue}
            value={
              i.queue_oldest_ready_seconds === null
                ? "—"
                : duration(i.queue_oldest_ready_seconds)
            }
            objective={duration(i.queue_objective_seconds)}
            // An empty queue meets the objective: nothing is waiting.
            verdict={
              i.queue_oldest_ready_seconds === null
                ? "ok"
                : withinObjective(
                    i.queue_oldest_ready_seconds,
                    i.queue_objective_seconds,
                  )
            }
          />
          <Indicator
            label={t.indicators.success}
            value={
              i.success_rate_24h === null
                ? t.noReading
                : `${Math.round(i.success_rate_24h * 1000) / 10}% (${i.finished_24h})`
            }
            objective={`${Math.round(i.success_objective * 100)}%`}
            verdict={rateVerdict(i.success_rate_24h, i.success_objective)}
          />
          <Indicator
            label={t.indicators.worker}
            value={duration(i.worker_heartbeat_seconds)}
            objective={heartbeat}
            verdict={withinObjective(
              i.worker_heartbeat_seconds,
              i.heartbeat_objective_seconds,
            )}
          />
          <Indicator
            label={t.indicators.executor}
            value={duration(i.executor_heartbeat_seconds)}
            objective={heartbeat}
            verdict={withinObjective(
              i.executor_heartbeat_seconds,
              i.heartbeat_objective_seconds,
            )}
          />
          <Indicator
            label={t.indicators.quota}
            value={`${i.tasks_created_24h} / ${i.daily_task_quota}`}
            verdict={withinObjective(i.tasks_created_24h, i.daily_task_quota)}
          />
        </div>
        {isOwner && (
          <>
            <button
              type="button"
              className="button button-outline"
              onClick={() => void exportDiagnostics()}
            >
              {t.export}
            </button>
            <p className="real-small">{t.exportNote}</p>
            <button
              type="button"
              className="button button-outline"
              onClick={() => void exportWorkspace()}
              disabled={exporting}
              aria-busy={exporting}
            >
              {exporting ? t.exportingWorkspace : t.exportWorkspace}
            </button>
            <p className="real-small">{t.exportWorkspaceNote}</p>
            <div aria-live="polite">
              {notice && <p className="real-success">{notice}</p>}
            </div>
            {failure && (
              <p role="alert" className="real-error">
                {failure}
              </p>
            )}
          </>
        )}
      </section>
      <section className="real-card" aria-labelledby="alerts-title">
        <h2 id="alerts-title">{t.alertsTitle}</h2>
        {health.alerts.length === 0 ? (
          <p className="real-muted">{t.noAlerts}</p>
        ) : (
          <ul className="real-list">
            {health.alerts.map((alert) => (
              <li
                key={alert.id}
                className={`real-connection real-alert-${alert.severity}`}
              >
                <div>
                  <strong>
                    {t.severity[alert.severity]}: {alert.title}
                  </strong>
                  <span>{alert.action}</span>
                  <span className="real-small">
                    {alert.workspace_id === null ? `${t.platform} · ` : ""}
                    {t.since} {new Date(alert.opened_at).toLocaleString()}
                  </span>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="real-card" aria-labelledby="health-schedules-title">
        <h2 id="health-schedules-title">{t.schedulesTitle}</h2>
        {health.schedules.length === 0 ? (
          <p className="real-muted">{t.noSchedules}</p>
        ) : (
          <ul className="real-list">
            {health.schedules.map((schedule) => (
              <li key={schedule.id} className="real-connection">
                <strong>{schedule.name}</strong>
                <span>
                  {schedule.last_status
                    ? t.lastStatus[schedule.last_status]
                    : "—"}
                  {schedule.last_lateness_seconds !== null
                    ? ` · ${duration(schedule.last_lateness_seconds)} ${t.lateness}`
                    : ""}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}
