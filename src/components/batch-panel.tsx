"use client";

import {
  type FormEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { z } from "zod";
import { operationsContent, settings } from "@/lib/content";
import {
  type BatchDetail,
  type BatchLimits,
  type BatchSummary,
  type DeadLetter,
  batchCreatedSchema,
  batchDetailSchema,
  batchProgress,
  batchSummarySchema,
  buildBatch,
  canRequeue,
  deadLetterSchema,
  fill,
  hasCancellable,
} from "@/lib/batches";
import { type KnowledgeDocument, coreApi } from "@/lib/operations";

const c = operationsContent.batches;
const statuses = operationsContent.taskStatuses as Record<string, string>;
const failureText = c.failureClasses as Record<string, string>;

function when(value: string | null): string {
  return value ? new Date(value).toLocaleString() : c.none;
}

/**
 * Mounted once per workspace (the parent keys it by workspace), so an open batch, a notice or an
 * idempotency key never carries over to another workspace.
 */
export function BatchPanel({
  workspace,
  csrf,
  userId,
  isOwner,
  canEdit,
  documents,
  limits,
  onError,
}: {
  workspace: string;
  csrf: string;
  userId: string;
  isOwner: boolean;
  canEdit: boolean;
  documents: KnowledgeDocument[];
  /** Published by /capabilities; the parent renders this panel only once they are known. */
  limits: BatchLimits;
  onError: (error: unknown) => void;
}) {
  const [batches, setBatches] = useState<BatchSummary[] | null>(null);
  const [dead, setDead] = useState<DeadLetter[]>([]);
  const [open, setOpen] = useState<BatchDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  // One key per filled-in form: a double click or a retried request never creates a second batch.
  const [formKey, setFormKey] = useState(() => crypto.randomUUID());
  const busyRef = useRef(false);
  // Bumped by every action, so a poll that started earlier cannot overwrite fresher state.
  const generation = useRef(0);
  const polling = useRef(false);
  const failing = useRef(false);
  const openId = useRef<string | null>(null);
  const detailHeading = useRef<HTMLHeadingElement>(null);
  // Set when the user opens a batch; polling refreshes never move focus.
  const focusDetail = useRef(false);
  const base = `/workspaces/${workspace}`;

  const fetchState = useCallback(async () => {
    const [list, letters, detail] = await Promise.all([
      coreApi(base + "/batches"),
      coreApi(base + "/dead-letters"),
      openId.current
        ? coreApi(`${base}/batches/${openId.current}`)
        : Promise.resolve(null),
    ]);
    return {
      list: z.array(batchSummarySchema).parse(list),
      letters: z.array(deadLetterSchema).parse(letters),
      detail: detail === null ? null : batchDetailSchema.parse(detail),
    };
  }, [base]);

  const apply = useCallback((next: Awaited<ReturnType<typeof fetchState>>) => {
    setBatches(next.list);
    setDead(next.letters);
    // A detail answer for a batch the user has since closed or replaced is dropped.
    if (next.detail && next.detail.id === openId.current) setOpen(next.detail);
  }, []);

  const load = useCallback(
    async () => apply(await fetchState()),
    [apply, fetchState],
  );

  // Live progress: refresh on the console's polling interval, skipping while an action runs.
  useEffect(() => {
    let active = true;
    const update = () => {
      // One request at a time, and none while an action is running.
      if (busyRef.current || polling.current) return;
      polling.current = true;
      const started = generation.current;
      fetchState()
        .then((next) => {
          failing.current = false;
          if (active && started === generation.current) apply(next);
        })
        .catch((error) => {
          // Report a failure once per outage instead of on every interval.
          if (active && !failing.current) onError(error);
          failing.current = true;
        })
        .finally(() => {
          polling.current = false;
        });
    };
    update();
    const timer = setInterval(update, settings.core.pollMilliseconds);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [fetchState, apply, onError]);

  useEffect(() => {
    if (focusDetail.current && open) {
      detailHeading.current?.focus();
      focusDetail.current = false;
    }
  }, [open]);

  async function run(work: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    generation.current += 1;
    setBusy(true);
    setNotice("");
    try {
      await work();
    } catch (error) {
      onError(error);
    } finally {
      busyRef.current = false;
      generation.current += 1;
      setBusy(false);
    }
  }

  async function show(id: string) {
    openId.current = id;
    const detail = batchDetailSchema.parse(
      await coreApi(`${base}/batches/${id}`),
    );
    if (detail.id === openId.current) {
      setOpen(detail);
      focusDetail.current = true;
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = event.currentTarget;
    const form = new FormData(target);
    const built = buildBatch(
      String(form.get("title") ?? ""),
      String(form.get("requests") ?? ""),
      {
        client: String(form.get("client") ?? ""),
        recipient: String(form.get("recipient") ?? ""),
        account: settings.core.draftAccount,
        document_ids: form.getAll("document_ids").map(String),
      },
      form.get("in_order") === "on",
      limits,
    );
    if (!built.ok) {
      const messages = {
        blank: c.blank,
        empty: c.lineEmpty,
        tooMany: c.lineLimit,
        length: c.lineLength,
        evidence: c.evidenceCount,
        size: c.tooLarge,
      };
      setNotice(
        fill(messages[built.reason], {
          max: limits.maxItems,
          min: limits.minChars,
          chars: limits.maxChars,
          evidence: limits.maxEvidence,
        }),
      );
      return;
    }
    void run(async () => {
      const created = batchCreatedSchema.parse(
        await coreApi(base + "/batches", {
          method: "POST",
          csrf,
          body: built.body,
          idempotencyKey: formKey,
        }),
      );
      setNotice(created.replayed ? c.replayed : c.started);
      target.reset();
      setFormKey(crypto.randomUUID());
      await show(created.id);
      await load();
    });
  }

  function cancelBatch(id: string) {
    void run(async () => {
      await coreApi(`${base}/batches/${id}/cancel`, { method: "POST", csrf });
      setNotice(c.cancelled);
      await load();
    });
  }

  function requeue(id: string) {
    void run(async () => {
      await coreApi(`${base}/tasks/${id}/requeue`, { method: "POST", csrf });
      setNotice(c.requeued);
      await load();
    });
  }

  // Cancel is the requester's or a workspace owner's (the server enforces the same rule).
  const mayCancel =
    open !== null &&
    canEdit &&
    (isOwner || open.owner_id === userId) &&
    hasCancellable(open);

  return (
    <section className="real-panel batch-panel" aria-labelledby="batch-title">
      <h2 id="batch-title">{c.title}</h2>
      <p className="real-muted">
        {canEdit ? c.description : operationsContent.readOnly}
      </p>
      {/* Always mounted, so screen readers announce each new message. */}
      <p role="status" className={notice ? "real-notice" : "sr-only"}>
        {notice}
      </p>

      {canEdit && (
        <form className="real-form batch-form" onSubmit={submit}>
          <h3>{c.newTitle}</h3>
          <label>
            {c.batchTitle}
            <input name="title" required maxLength={limits.titleChars} />
          </label>
          <div className="real-full batch-field">
            <label htmlFor="batch-requests">{c.requests}</label>
            <textarea
              id="batch-requests"
              name="requests"
              required
              rows={5}
              aria-describedby="batch-requests-hint"
            />
            <small id="batch-requests-hint">
              {fill(c.requestsHint, {
                max: limits.maxItems,
                min: limits.minChars,
                chars: limits.maxChars,
              })}
            </small>
          </div>
          <label>
            {operationsContent.client}
            <input name="client" required maxLength={limits.clientChars} />
          </label>
          <label>
            {operationsContent.recipient}
            <input
              name="recipient"
              type="email"
              required
              maxLength={limits.recipientChars}
            />
          </label>
          <fieldset className="real-full">
            <legend>
              {operationsContent.evidence} ·{" "}
              {fill(c.evidenceHint, { evidence: limits.maxEvidence })}
            </legend>
            {documents.length ? (
              documents.map((document) => (
                <label className="real-checkbox" key={document.id}>
                  <input
                    type="checkbox"
                    name="document_ids"
                    value={document.id}
                  />
                  <span>
                    {document.title}
                    <small>
                      v{document.version} · {document.source}
                    </small>
                  </span>
                </label>
              ))
            ) : (
              <p className="real-muted">{operationsContent.emptyKnowledge}</p>
            )}
          </fieldset>
          <label className="real-checkbox real-full">
            <input type="checkbox" name="in_order" />
            <span>{c.inOrder}</span>
          </label>
          <button
            className="button button-dark"
            disabled={busy || !documents.length}
          >
            {busy ? operationsContent.busy : c.submit}
          </button>
        </form>
      )}

      <h3>{c.listTitle}</h3>
      {batches === null ? (
        <p>{operationsContent.loading}</p>
      ) : batches.length === 0 ? (
        <p className="real-muted">{c.empty}</p>
      ) : (
        <ul className="batch-list">
          {batches.map((batch) => {
            const percent = batchProgress(batch);
            return (
              <li key={batch.id}>
                <div>
                  <strong>{batch.title}</strong>
                  <small>
                    {batch.item_count} {c.items} · {percent}% {c.progress}
                  </small>
                  <progress
                    max={100}
                    value={percent}
                    aria-label={`${batch.title}: ${percent}% ${c.progress}`}
                  />
                </div>
                <button
                  type="button"
                  className="button button-outline"
                  disabled={busy}
                  aria-label={`${c.open}: ${batch.title}`}
                  onClick={() => void run(() => show(batch.id))}
                >
                  {c.open}
                </button>
              </li>
            );
          })}
        </ul>
      )}

      {open && (
        <div
          className="batch-detail"
          role="region"
          aria-labelledby="batch-open"
        >
          <div className="real-section-top">
            <h3 id="batch-open" ref={detailHeading} tabIndex={-1}>
              {open.title}
            </h3>
            {mayCancel && (
              <button
                type="button"
                className="button button-outline"
                disabled={busy}
                onClick={() => cancelBatch(open.id)}
              >
                {c.cancel}
              </button>
            )}
          </div>
          <table className="access-table">
            <thead>
              <tr>
                <th scope="col">{c.position}</th>
                <th scope="col">{c.status}</th>
                <th scope="col">{c.reason}</th>
                <th scope="col">{c.attempts}</th>
                <th scope="col">{c.waitsFor}</th>
                <th scope="col">{c.retryAt}</th>
                {canEdit && (
                  <th scope="col">
                    <span className="sr-only">
                      {operationsContent.access.actions}
                    </span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody>
              {open.items.map((item) => (
                <tr key={item.id}>
                  <td>{item.position + 1}</td>
                  <td>{statuses[item.status] ?? item.status}</td>
                  <td>
                    {item.failure_class
                      ? failureText[item.failure_class]
                      : c.none}
                    {item.error && <small>{item.error}</small>}
                  </td>
                  <td>{item.attempt}</td>
                  <td>
                    {item.depends_on.length
                      ? item.depends_on.map((p) => p + 1).join(", ")
                      : c.none}
                  </td>
                  <td>{when(item.next_attempt_at)}</td>
                  {canEdit && (
                    <td>
                      {canRequeue(item, open.items) && (
                        <button
                          type="button"
                          className="button button-outline"
                          disabled={busy}
                          aria-label={`${c.requeue}: ${c.position} ${item.position + 1}`}
                          onClick={() => requeue(item.id)}
                        >
                          {c.requeue}
                        </button>
                      )}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h3>{c.deadTitle}</h3>
      <p className="real-muted">{c.deadDescription}</p>
      {dead.length === 0 ? (
        <p className="real-muted">{c.deadEmpty}</p>
      ) : (
        <ul className="batch-dead">
          {dead.map((task, index) => (
            <li key={task.id}>
              <div>
                <strong>
                  {task.failure_class
                    ? failureText[task.failure_class]
                    : statuses[task.status]}
                </strong>
                <small>
                  {task.batch_position !== null
                    ? `${c.position} ${task.batch_position + 1} · `
                    : ""}
                  {c.attempts}: {task.attempt} · {when(task.dead_lettered_at)}
                </small>
              </div>
              {canEdit && (
                <button
                  type="button"
                  className="button button-dark"
                  disabled={busy}
                  aria-label={`${c.requeue}: ${c.deadTitle} ${index + 1}`}
                  onClick={() => requeue(task.id)}
                >
                  {c.requeue}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
