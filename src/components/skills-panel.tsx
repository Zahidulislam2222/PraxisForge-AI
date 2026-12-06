"use client";

import {
  type FormEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { operationsContent } from "@/lib/content";
import { ApiError, coreApi } from "@/lib/operations";
import {
  createdSkillSchema,
  promotionBlocker,
  shortDigest,
  type SkillList,
  skillListSchema,
  type SkillRole,
  skillRoles,
  type SkillVersion,
} from "@/lib/skills";

const t = operationsContent.skills;

export function SkillsPanel({
  csrf,
  mfaEnabled,
  active,
  onSessionExpired,
}: {
  csrf: string;
  mfaEnabled: boolean;
  active: boolean;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [list, setList] = useState<SkillList | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [notice, setNotice] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const [rejecting, setRejecting] = useState<string | null>(null);
  const mounted = useRef(true);

  const load = useCallback(async () => {
    try {
      const next = skillListSchema.parse(await coreApi("/skills"));
      if (!mounted.current) return;
      setList(next);
      setState("ready");
    } catch (error) {
      if (!mounted.current) return;
      if (error instanceof ApiError && error.status === 401)
        onSessionExpired(error);
      else {
        console.error(error);
        setState("error");
      }
    }
  }, [onSessionExpired]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (!active || !mfaEnabled) return;
    const first = window.setTimeout(() => void load(), 0);
    return () => window.clearTimeout(first);
  }, [active, mfaEnabled, load]);

  async function run(work: () => Promise<string>) {
    setBusy(true);
    setNotice("");
    setProblem("");
    try {
      setNotice(await work());
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401)
        onSessionExpired(error);
      else
        setProblem(error instanceof ApiError ? error.message : t.genericError);
    } finally {
      setBusy(false);
    }
  }

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void run(async () => {
      const created = createdSkillSchema.parse(
        await coreApi("/skills", {
          method: "POST",
          csrf,
          body: { role: data.get("role"), body: data.get("body") },
        }),
      );
      form.reset();
      return created.state === "rejected"
        ? `${t.contractFailed}: ${created.contract_failures.join("; ")}`
        : t.created;
    });
  }

  function promote(version: SkillVersion) {
    void run(async () => {
      await coreApi(`/skills/${version.id}/promote`, {
        method: "POST",
        csrf,
        body: { digest: version.digest },
      });
      return t.promoted;
    });
  }

  function reject(event: FormEvent<HTMLFormElement>, version: SkillVersion) {
    event.preventDefault();
    const note = new FormData(event.currentTarget).get("note");
    void run(async () => {
      await coreApi(`/skills/${version.id}/reject`, {
        method: "POST",
        csrf,
        body: { note },
      });
      setRejecting(null);
      return t.rejected;
    });
  }

  function rollback(role: SkillRole) {
    void run(async () => {
      await coreApi("/skills/rollback", {
        method: "POST",
        csrf,
        body: { role },
      });
      return t.rolledBack;
    });
  }

  if (!mfaEnabled)
    return (
      <section className="real-card">
        <h2>{t.title}</h2>
        <p role="status">{t.mfaRequired}</p>
      </section>
    );
  if (state === "loading" && !list)
    return <p className="real-muted">{t.loading}</p>;
  if (state === "error" && !list)
    return (
      <p role="alert" className="real-error">
        {t.loadError}
      </p>
    );
  if (!list) return null;

  return (
    <>
      <section className="real-card" aria-labelledby="skills-title">
        <h2 id="skills-title">{t.title}</h2>
        <p className="real-muted">{t.intro}</p>
        <p className="real-small">
          {t.evaluationSet}:{" "}
          {list.evaluationSet ? shortDigest(list.evaluationSet) : t.noSet} ·{" "}
          {t.floor} {Math.round(list.promotionFloor * 100)}%
        </p>
        <div aria-live="polite">
          {notice && <p className="real-success">{notice}</p>}
          {problem && (
            <p role="alert" className="real-error">
              {problem}
            </p>
          )}
        </div>
      </section>
      {skillRoles.map((role) => {
        const versions = list.versions.filter((item) => item.role === role);
        const approved = versions.find((item) => item.state === "approved");
        const canRollBack = versions.some(
          (item) => item.state === "retired" && item.approved_at,
        );
        return (
          <section
            className="real-card"
            key={role}
            aria-labelledby={`skills-${role}`}
          >
            <h3 id={`skills-${role}`}>{t.roles[role]}</h3>
            <ul className="real-list">
              {versions.map((version) => {
                const blocker = promotionBlocker(version, approved, list);
                return (
                  <li key={version.id} className="real-skill">
                    <div>
                      <strong>
                        {t.version} {version.version}
                      </strong>{" "}
                      <span className={`real-pill real-pill-${version.state}`}>
                        {t.states[version.state]}
                      </span>
                    </div>
                    <p className="real-small">
                      {t.digest}{" "}
                      <code title={version.digest}>
                        {shortDigest(version.digest)}
                      </code>
                      {version.evaluation &&
                        ` · ${t.score} ${Math.round(version.evaluation.score * 1000) / 10}% (${version.evaluation.cases} × ${version.evaluation.repeats})`}
                    </p>
                    <details>
                      <summary>{t.showText}</summary>
                      <pre className="real-pre">{version.body}</pre>
                    </details>
                    {(version.state === "tested" ||
                      version.state === "evaluated") && (
                      <div className="real-actions">
                        <button
                          type="button"
                          className="button button-dark"
                          disabled={busy || blocker !== null}
                          aria-describedby={
                            blocker ? `blocker-${version.id}` : undefined
                          }
                          onClick={() => promote(version)}
                        >
                          {t.promote}
                        </button>
                        <button
                          type="button"
                          className="button button-outline"
                          disabled={busy}
                          onClick={() => setRejecting(version.id)}
                        >
                          {t.reject}
                        </button>
                        {blocker && (
                          <p
                            id={`blocker-${version.id}`}
                            className="real-small"
                          >
                            {t.blockers[blocker]}
                          </p>
                        )}
                      </div>
                    )}
                    {rejecting === version.id && (
                      <form
                        className="real-form"
                        onSubmit={(event) => reject(event, version)}
                      >
                        <label>
                          {t.rejectNote}
                          <input
                            name="note"
                            required
                            minLength={3}
                            maxLength={300}
                          />
                        </label>
                        <button className="button button-dark" disabled={busy}>
                          {t.confirmReject}
                        </button>
                      </form>
                    )}
                  </li>
                );
              })}
            </ul>
            <button
              type="button"
              className="button button-outline"
              disabled={busy || !canRollBack}
              onClick={() => rollback(role)}
            >
              {t.rollback}
            </button>
          </section>
        );
      })}
      <section className="real-card" aria-labelledby="skills-new">
        <h3 id="skills-new">{t.newTitle}</h3>
        <p className="real-small">{t.newNote}</p>
        <form className="real-form" onSubmit={create}>
          <label>
            {t.role}
            <select name="role" defaultValue="operator">
              {skillRoles.map((role) => (
                <option key={role} value={role}>
                  {t.roles[role]}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t.text}
            <textarea
              name="body"
              required
              minLength={20}
              maxLength={6000}
              rows={10}
            />
          </label>
          <button className="button button-dark" disabled={busy}>
            {t.create}
          </button>
        </form>
      </section>
    </>
  );
}
