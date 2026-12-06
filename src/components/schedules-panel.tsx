"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { operationsContent } from "@/lib/content";
import {
  browserZone,
  type Cadence,
  cadences,
  type MissedPolicy,
  missedPolicies,
  type Schedule,
  scheduleBody,
  scheduleSchema,
  schedulesSchema,
} from "@/lib/health";
import { isShared } from "@/lib/knowledge";
import {
  ApiError,
  type Capabilities,
  coreApi,
  type KnowledgeDocument,
  userMessage,
} from "@/lib/operations";

const t = operationsContent.schedules;

/** "Every 60 min", "Daily at 09:00", "Monday at 09:00" from the copy's templates. */
export function describeSchedule(schedule: Schedule): string {
  const at = (schedule.at_time ?? "").slice(0, 5);
  if (schedule.cadence === "interval")
    return t.summary.interval.replace(
      "{n}",
      String(schedule.interval_minutes ?? ""),
    );
  if (schedule.cadence === "daily") return t.summary.daily.replace("{at}", at);
  return t.summary.weekly
    .replace("{day}", t.weekdays[schedule.weekday ?? 0] ?? "")
    .replace("{at}", at);
}

function when(value: string | null): string {
  return value ? new Date(value).toLocaleString() : t.never;
}

export function SchedulesPanel({
  workspace,
  csrf,
  canEdit,
  documents,
  limits,
  active,
  onSessionExpired,
}: {
  workspace: string;
  csrf: string;
  canEdit: boolean;
  documents: KnowledgeDocument[];
  /** The server's published field limits; absent ones leave the check to the server. */
  limits: Capabilities["limits"] | undefined;
  /** The Schedules tab is showing: read now. */
  active: boolean;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [schedules, setSchedules] = useState<Schedule[]>([]);
  const minInterval = limits?.scheduleMinIntervalMinutes ?? 1;
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [cadence, setCadence] = useState<Cadence>("daily");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState<string | null>(null);
  const mounted = useRef(true);
  const request = useRef(0);
  const base = `/workspaces/${workspace}/schedules`;
  const shared = documents.filter(isShared);

  const load = useCallback(async () => {
    const ticket = ++request.current;
    try {
      const next = schedulesSchema.parse(await coreApi(base));
      if (!mounted.current || ticket !== request.current) return;
      setSchedules(next);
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
    return () => window.clearTimeout(first);
  }, [active, load]);

  async function run(work: () => Promise<string>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const done = await work();
      if (mounted.current) setNotice(done);
      await load();
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else if (mounted.current) setError(userMessage(problem));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function create(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const field = (name: string) => String(new FormData(form).get(name) ?? "");
    const body = scheduleBody({
      name: field("name"),
      request: field("request"),
      client: field("client"),
      recipient: field("recipient"),
      documentId: field("document"),
      cadence,
      intervalMinutes: Number(field("interval") || 0),
      atTime: field("at"),
      weekday: Number(field("weekday") || 0),
      timezone: field("timezone"),
      missedPolicy: field("missed") as MissedPolicy,
    });
    void run(async () => {
      scheduleSchema.parse(await coreApi(base, { method: "POST", csrf, body }));
      form.reset();
      return t.created;
    });
  }

  function setPaused(schedule: Schedule, paused: boolean) {
    void run(async () => {
      await coreApi(`${base}/${schedule.id}`, {
        method: "PATCH",
        csrf,
        body: { paused },
      });
      return paused ? t.pausedNotice : t.resumedNotice;
    });
  }

  function remove(schedule: Schedule) {
    setConfirming(null);
    void run(async () => {
      await coreApi(`${base}/${schedule.id}`, { method: "DELETE", csrf });
      return t.deleted;
    });
  }

  return (
    <section className="real-card" aria-labelledby="schedules-title">
      <h2 id="schedules-title">{t.title}</h2>
      <p className="real-muted">{canEdit ? t.intro : t.readOnly}</p>
      <div aria-live="polite">
        {error && (
          <p role="alert" className="real-error">
            {error}
          </p>
        )}
        {notice && <p className="real-success">{notice}</p>}
      </div>
      {state === "loading" && <p className="real-muted">{t.loading}</p>}
      {state === "error" && (
        <p role="alert" className="real-error">
          {t.loadError}
        </p>
      )}
      {state === "ready" && schedules.length === 0 && (
        <p className="real-muted">{t.empty}</p>
      )}
      {schedules.length > 0 && (
        <ul className="real-list">
          {schedules.map((schedule) => (
            <li key={schedule.id} className="real-connection">
              <div>
                <strong>{schedule.name}</strong>
                <span>
                  {describeSchedule(schedule)} · {schedule.timezone}
                  {schedule.paused ? ` · ${t.paused}` : ""}
                </span>
                <span className="real-small">
                  {t.next}: {schedule.paused ? "—" : when(schedule.next_run_at)}{" "}
                  · {t.last}: {when(schedule.last_run_at)}
                </span>
              </div>
              {canEdit && (
                <div className="real-actions">
                  <button
                    type="button"
                    className="button button-outline"
                    disabled={busy}
                    onClick={() => setPaused(schedule, !schedule.paused)}
                  >
                    {schedule.paused ? t.resume : t.pause}
                  </button>
                  {confirming === schedule.id ? (
                    <>
                      <span role="status">{t.confirmDelete}</span>
                      <button
                        type="button"
                        className="button button-dark"
                        disabled={busy}
                        onClick={() => remove(schedule)}
                      >
                        {t.delete}
                      </button>
                      <button
                        type="button"
                        className="button button-outline"
                        onClick={() => setConfirming(null)}
                      >
                        {t.cancel}
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      className="button button-outline"
                      disabled={busy}
                      onClick={() => setConfirming(schedule.id)}
                    >
                      {t.delete}
                    </button>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {canEdit && (
        <form onSubmit={create} className="real-form">
          <h3 className="real-full">{t.create}</h3>
          <label>
            {t.name}
            <input
              name="name"
              required
              minLength={1}
              maxLength={limits?.scheduleNameChars}
            />
          </label>
          <label>
            {t.client}
            <input name="client" required maxLength={limits?.clientChars} />
          </label>
          <label className="real-full">
            {t.request}
            <textarea
              name="request"
              required
              minLength={limits?.requestMinChars}
              maxLength={limits?.requestChars}
            />
          </label>
          <label>
            {t.recipient}
            <input
              name="recipient"
              required
              minLength={limits?.recipientMinChars}
              maxLength={limits?.recipientChars}
            />
          </label>
          <label>
            {t.evidence}
            <select name="document" required disabled={shared.length === 0}>
              {shared.map((document) => (
                <option key={document.id} value={document.id}>
                  {document.title}
                </option>
              ))}
            </select>
            {shared.length === 0 && (
              <span className="real-small">{t.noEvidence}</span>
            )}
          </label>
          <label>
            {t.cadence}
            <select
              name="cadence"
              value={cadence}
              onChange={(event) => setCadence(event.target.value as Cadence)}
            >
              {cadences.map((name) => (
                <option key={name} value={name}>
                  {t.cadences[name]}
                </option>
              ))}
            </select>
          </label>
          {cadence === "interval" ? (
            <label>
              {t.every}
              <input
                name="interval"
                type="number"
                required
                min={minInterval}
                max={limits?.scheduleMaxIntervalMinutes}
                defaultValue={Math.max(60, minInterval)}
              />
            </label>
          ) : (
            <label>
              {t.at}
              <input name="at" type="time" required defaultValue="09:00" />
            </label>
          )}
          {cadence === "weekly" && (
            <label>
              {t.weekday}
              <select name="weekday" defaultValue="0">
                {t.weekdays.map((day, index) => (
                  <option key={day} value={index}>
                    {day}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label>
            {t.timezone}
            <input
              name="timezone"
              required
              maxLength={limits?.timezoneChars}
              defaultValue={browserZone()}
            />
          </label>
          <label>
            {t.missed}
            <select name="missed" defaultValue="skip">
              {missedPolicies.map((policy) => (
                <option key={policy} value={policy}>
                  {t.missedPolicies[policy]}
                </option>
              ))}
            </select>
          </label>
          <button
            className="button button-dark"
            disabled={busy || shared.length === 0}
          >
            {t.create}
          </button>
        </form>
      )}
    </section>
  );
}
