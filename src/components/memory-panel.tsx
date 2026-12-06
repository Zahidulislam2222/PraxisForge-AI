"use client";

import {
  type FormEvent,
  type KeyboardEvent,
  useEffect,
  useRef,
  useState,
} from "react";
import { fill } from "@/lib/batches";
import { operationsContent } from "@/lib/content";
import { episodeView } from "@/lib/knowledge";
import {
  ApiError,
  type WorkspaceMemory,
  coreApi,
  userMessage,
} from "@/lib/operations";
import type { ListState } from "./knowledge-panel";

const c = operationsContent;
const m = operationsContent.memory;

/**
 * Memory tab: completed-workflow summaries that later tasks read at their start. Owners and
 * operators may correct or expire a summary; the server enforces the same roles.
 */
export function MemoryPanel({
  workspace,
  csrf,
  canEdit,
  memory,
  listState,
  correctionChars,
  onChanged,
  onSessionExpired,
}: {
  workspace: string;
  csrf: string;
  canEdit: boolean;
  memory: WorkspaceMemory;
  listState: ListState;
  /** Undefined against an older core without corrections: the list stays read-only. */
  correctionChars: [number, number] | undefined;
  onChanged: () => Promise<void>;
  /** Only an expired session goes to the console; every other error stays in this panel. */
  onSessionExpired: (error: unknown) => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [expiring, setExpiring] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const busyRef = useRef(false);
  const mounted = useRef(true);
  const correctionField = useRef<HTMLTextAreaElement>(null);
  const keepButton = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  // Where focus goes once an inline form or confirmation closes (an element id).
  const returnFocus = useRef<string | null>(null);
  const base = `/workspaces/${workspace}/episodes`;
  const editable = canEdit && correctionChars !== undefined;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    // Move focus into the form or confirmation that just replaced the buttons, and back to
    // the button that opened it when it closes.
    if (editing) correctionField.current?.focus();
    else if (expiring) keepButton.current?.focus();
    else if (returnFocus.current) {
      const target = document.getElementById(returnFocus.current);
      if (target) target.focus();
      else heading.current?.focus();
      returnFocus.current = null;
    }
  }, [editing, expiring]);

  function close(focusId: string) {
    returnFocus.current = focusId;
    setEditing(null);
    setExpiring(null);
  }

  async function change(
    path: string,
    body: unknown,
    message: string,
    focusId: string,
  ) {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setNotice("");
    setError("");
    try {
      await coreApi(path, { method: "POST", csrf, ...(body ? { body } : {}) });
      if (!mounted.current) return;
      close(focusId);
      setNotice(message);
      try {
        await onChanged();
      } catch (problem) {
        // The change succeeded; a failed refresh is reported by the console's own poll.
        if (problem instanceof ApiError && problem.status === 401)
          onSessionExpired(problem);
      }
    } catch (problem) {
      if (!mounted.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else setError(userMessage(problem));
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  function save(event: FormEvent<HTMLFormElement>, id: string) {
    event.preventDefault();
    void change(
      `${base}/${id}/correct`,
      { summary: draft },
      m.savedCorrection,
      `correct-${id}`,
    );
  }

  function escapeTo(focusId: string) {
    return (event: KeyboardEvent<HTMLElement>) => {
      if (event.key === "Escape") close(focusId);
    };
  }

  return (
    <>
      <section className="real-card" aria-labelledby="memory-title">
        <h2 id="memory-title" ref={heading} tabIndex={-1}>
          {c.memoryTitle}
        </h2>
        <p className="real-muted">
          {canEdit || !correctionChars ? m.description : m.readOnly}
        </p>
        <p role="status" className={notice ? "real-notice" : "sr-only"}>
          {notice}
        </p>
        {error && (
          <p role="alert" className="real-error">
            {error}
          </p>
        )}
        <h3>{c.episodes}</h3>
        {listState === "error" && !memory.episodes.length ? (
          <p className="real-error">{m.listError}</p>
        ) : listState === "loading" ? (
          <p className="real-muted">{m.listLoading}</p>
        ) : memory.episodes.length ? (
          memory.episodes.map((item) => {
            const view = episodeView(item);
            return (
              <article
                className={`real-memory-item${view.expired ? " memory-expired" : ""}`}
                key={item.id}
              >
                {view.corrected && (
                  <span className="real-status">{m.corrected}</span>
                )}
                {view.expired && (
                  <span className="real-status">{m.expired}</span>
                )}
                {view.removed ? (
                  <p className="real-muted">{m.removedWithSource}</p>
                ) : (
                  <p className="memory-summary">{view.text}</p>
                )}
                {view.corrected && !view.removed && (
                  <details>
                    <summary>{m.original}</summary>
                    <p className="real-small">{item.summary}</p>
                  </details>
                )}
                <time>{new Date(item.created_at).toLocaleString()}</time>
                {editable &&
                  !view.expired &&
                  editing === item.id &&
                  correctionChars && (
                    <form
                      className="real-form"
                      onSubmit={(event) => save(event, item.id)}
                    >
                      <label className="real-full">
                        {m.correction}
                        <textarea
                          ref={correctionField}
                          value={draft}
                          onChange={(event) =>
                            setDraft(event.currentTarget.value)
                          }
                          required
                          minLength={correctionChars[0]}
                          maxLength={correctionChars[1]}
                          rows={4}
                          aria-describedby={`correction-hint-${item.id}`}
                          onKeyDown={escapeTo(`correct-${item.id}`)}
                        />
                      </label>
                      <small
                        id={`correction-hint-${item.id}`}
                        className="real-full"
                      >
                        {fill(m.correctionHint, {
                          min: correctionChars[0],
                          max: correctionChars[1],
                        })}
                      </small>
                      <div className="real-button-row">
                        <button className="button button-dark" disabled={busy}>
                          {m.saveCorrection}
                        </button>
                        <button
                          type="button"
                          className="button button-outline"
                          onClick={() => close(`correct-${item.id}`)}
                          onKeyDown={escapeTo(`correct-${item.id}`)}
                        >
                          {m.cancel}
                        </button>
                      </div>
                    </form>
                  )}
                {editable && !view.expired && expiring === item.id && (
                  <div
                    className="real-notice"
                    role="group"
                    aria-labelledby={`expire-question-${item.id}`}
                  >
                    <p id={`expire-question-${item.id}`}>{m.expireConfirm}</p>
                    <div className="real-button-row">
                      <button
                        className="button button-dark"
                        disabled={busy}
                        onClick={() =>
                          void change(
                            `${base}/${item.id}/expire`,
                            undefined,
                            m.savedExpiry,
                            // The item's buttons go once it expires: the heading takes focus.
                            "memory-title",
                          )
                        }
                      >
                        {m.expireYes}
                      </button>
                      <button
                        ref={keepButton}
                        className="button button-outline"
                        onClick={() => close(`expire-${item.id}`)}
                        onKeyDown={escapeTo(`expire-${item.id}`)}
                      >
                        {m.cancel}
                      </button>
                    </div>
                  </div>
                )}
                {editable &&
                  !view.expired &&
                  editing !== item.id &&
                  expiring !== item.id && (
                    <div className="real-button-row">
                      <button
                        id={`correct-${item.id}`}
                        className="real-text-button"
                        disabled={busy}
                        onClick={() => {
                          setExpiring(null);
                          setDraft(view.text);
                          setEditing(item.id);
                        }}
                      >
                        {m.correct}
                      </button>
                      <button
                        id={`expire-${item.id}`}
                        className="real-text-button"
                        disabled={busy}
                        onClick={() => {
                          setEditing(null);
                          setExpiring(item.id);
                        }}
                      >
                        {m.expire}
                      </button>
                    </div>
                  )}
              </article>
            );
          })
        ) : (
          <p className="real-empty">{c.emptyMemory}</p>
        )}
        {memory.episodes.some((item) => episodeView(item).expired) && (
          <p className="real-small">{m.expiredNote}</p>
        )}
      </section>
      <section className="real-card" aria-labelledby="commitments-title">
        <h2 id="commitments-title">{c.commitments}</h2>
        {listState === "error" && !memory.commitments.length ? (
          <p className="real-error">{m.listError}</p>
        ) : listState === "loading" ? (
          <p className="real-muted">{m.listLoading}</p>
        ) : memory.commitments.length ? (
          memory.commitments.map((item) => (
            <p key={item.id} className="real-memory-item">
              {item.description}
            </p>
          ))
        ) : (
          <p className="real-empty">{m.noCommitments}</p>
        )}
      </section>
    </>
  );
}
