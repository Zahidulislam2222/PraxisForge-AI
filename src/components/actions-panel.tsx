"use client";

import {
  type FormEvent,
  type KeyboardEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  type ActionDetail,
  type WorkspaceAction,
  actionDetailSchema,
  actionListSchema,
  changeLabel,
  destination,
  manifestChanges,
  mergeViews,
  minutesLeft,
  queueOf,
} from "@/lib/actions";
import { fill } from "@/lib/batches";
import {
  type AccountConnection,
  accountKindOf,
  connectionFor,
  connectionsSchema,
} from "@/lib/connections";
import { operationsContent, settings } from "@/lib/content";
import { isShared } from "@/lib/knowledge";
import {
  ApiError,
  type Capabilities,
  type KnowledgeDocument,
  coreApi,
  userMessage,
} from "@/lib/operations";
import type { ListState } from "./knowledge-panel";

const a = operationsContent.actions;
type Policies = NonNullable<Capabilities["actions"]>;
type ActionLimits = NonNullable<Capabilities["actionLimits"]>;
/** The list views, in request order; each can reach the server cap. */
const TRUNCATED_VIEWS = ["history", "waiting", "uncertain"] as const;
type TruncatedView = (typeof TRUNCATED_VIEWS)[number];

/** Allowed states for each confirmation: one left open on a card that moved on is closed. */
const CONFIRMABLE: Record<Confirm["kind"], readonly string[]> = {
  approve: ["awaiting_approval"],
  reject: ["awaiting_approval"],
  revoke: ["awaiting_approval", "approved"],
  resolve: ["referred"],
};
const QUEUES = ["decide", "running", "uncertain", "done"] as const;
type Confirm = {
  id: string;
  kind: "approve" | "reject" | "revoke" | "resolve";
  /** The fingerprint shown when the person opened the confirmation: the one approved. */
  digest: string;
};

function operationLabel(name: string): string {
  return (
    (a.operations as Record<string, { label: string }>)[name]?.label ?? name
  );
}

/** The target's label: an operation may name it (a Drive upload targets a folder). */
function targetLabel(name: string, fallback: string): string {
  return (
    (a.operations as Record<string, { target?: string }>)[name]?.target ??
    fallback
  );
}

function fieldLabels(name: string): Record<string, string> {
  return (
    (a.operations as Record<string, { fields: Record<string, string> }>)[name]
      ?.fields ?? {}
  );
}

/**
 * Actions tab (Phase 5): propose an external action, review its exact content and approve the
 * fingerprint of what is shown, revoke it until it starts, and settle uncertain submissions.
 * Every rule here is enforced again by the server, the database and the executor; operations,
 * fields and limits come from the server's policy (capabilities), labels from operations.json.
 */
export function ActionsPanel({
  workspace,
  csrf,
  canEdit,
  canDecide,
  mfaEnabled,
  mfaRequired,
  documents,
  documentsState,
  policies,
  limits,
  accounts,
  capabilitiesState,
  active,
  onSessionExpired,
}: {
  workspace: string;
  csrf: string;
  canEdit: boolean;
  canDecide: boolean;
  mfaEnabled: boolean;
  /** From the server: deciding external actions needs two-step sign-in. */
  mfaRequired: boolean;
  documents: KnowledgeDocument[];
  documentsState: ListState;
  /** Undefined while capabilities load, when they failed, or against a core without actions. */
  policies: Policies | undefined;
  /** Request limits from the server (contracts.py), absent on a core without actions. */
  limits: ActionLimits | undefined;
  /** Phase 6 account connections: allowlisted recipients and the one Drive target. */
  accounts?: Capabilities["accounts"];
  capabilitiesState: ListState;
  /** The tab is showing: only then does the list follow the executor. */
  active: boolean;
  onSessionExpired: (error: unknown) => void;
}) {
  const enabled = Boolean(policies);
  const operations = Object.keys(policies ?? {});
  const [items, setItems] = useState<WorkspaceAction[]>([]);
  const [listState, setListState] = useState<ListState>("loading");
  const [refreshFailed, setRefreshFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [chosen, setChosen] = useState("");
  const [target, setTarget] = useState("");
  // Account connections, read when an operation that sends through an account is chosen.
  const [recipients, setRecipients] = useState<string[]>([]);
  const [accountList, setAccountList] = useState<AccountConnection[] | null>(
    null,
  );
  const [targetError, setTargetError] = useState("");
  const [fields, setFields] = useState<Record<string, string>>({});
  const [evidence, setEvidence] = useState<string[]>([]);
  const [supersedes, setSupersedes] = useState<WorkspaceAction | null>(null);
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [reason, setReason] = useState("");
  const [outcome, setOutcome] = useState<"accepted" | "failed">("accepted");
  const [details, setDetails] = useState<Record<string, ActionDetail>>({});
  const [open, setOpen] = useState<Record<string, "changes" | "history">>({});
  const [now, setNow] = useState(() => Date.now());
  // Which list views reached the server cap (each needs different advice).
  const [truncated, setTruncated] = useState<TruncatedView[]>([]);
  const busyRef = useRef(false);
  // What the last list said and which cards have history or changes open, for the poller.
  const known = useRef(new Map<string, string>());
  const openRef = useRef(open);
  const confirmRef = useRef(confirm);
  // Per card: only the newest detail request may change what its history shows.
  const detailTickets = useRef(new Map<string, number>());
  // Cards whose history a person asked for and which is still loading.
  const foreground = useRef(new Set<string>());
  const activeRef = useRef(active);
  // A plain number, so the parent's re-parsed capabilities never rebuild the loader.
  const listLimit = limits?.listLimit;
  const mounted = useRef(true);
  const request = useRef(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const formHeading = useRef<HTMLHeadingElement>(null);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const targetField = useRef<HTMLInputElement>(null);
  const base = `/workspaces/${workspace}/actions`;
  const operation = operations.includes(chosen) ? chosen : operations[0];
  const policy = operation ? policies?.[operation] : undefined;
  const fieldNames = Object.keys(policy?.fields ?? {});
  const labels = operation ? fieldLabels(operation) : {};
  // Phase 6: an operation that sends through an account (Gmail, Drive) needs an active connection.
  const accountKind = policy ? accountKindOf(policy.connections) : null;
  const via =
    accountKind && accountList ? connectionFor(accountKind, accountList) : null;
  // A Drive upload has one possible target (the configured test folder).
  const sentTarget =
    accountKind === "drive" ? (accounts?.driveTarget ?? "") : target;

  useEffect(() => {
    if (!active || !accountKind) return;
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      try {
        const listed = connectionsSchema.parse(
          await coreApi(`/workspaces/${workspace}/connections`),
        );
        if (!cancelled && mounted.current) {
          setAccountList(listed.connections);
          setRecipients(listed.allowedRecipients);
        }
      } catch (problem) {
        if (cancelled || !mounted.current) return;
        if (problem instanceof ApiError && problem.status === 401)
          onSessionExpired(problem);
        // Unreadable: treated as no connection, so nothing can be proposed through one.
        else setAccountList([]);
      }
    }, 0);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [active, accountKind, workspace, onSessionExpired]);
  const shared = documents.filter(isShared);

  const fetchDetail = useCallback(
    async (id: string, background = false) => {
      // A background refresh never replaces a read the person started; that read shows the newest anyway.
      if (background && foreground.current.has(id)) return;
      const ticket = (detailTickets.current.get(id) ?? 0) + 1;
      detailTickets.current.set(id, ticket);
      if (!background) foreground.current.add(id);
      try {
        const detail = actionDetailSchema.parse(await coreApi(`${base}/${id}`));
        if (!mounted.current || detailTickets.current.get(id) !== ticket)
          return;
        setDetails((current) => ({ ...current, [id]: detail }));
      } catch (problem) {
        if (!mounted.current || detailTickets.current.get(id) !== ticket)
          return;
        if (problem instanceof ApiError && problem.status === 401)
          onSessionExpired(problem);
        // A refresh in the background stays quiet: the card keeps what it showed.
        else if (!background) {
          setError(userMessage(problem));
          // Never leave the card saying it is loading: the history closes and can be opened again.
          setOpen((current) =>
            Object.fromEntries(
              Object.entries(current).filter(([key]) => key !== id),
            ),
          );
        }
      } finally {
        if (!background && detailTickets.current.get(id) === ticket)
          foreground.current.delete(id);
      }
    },
    [base, onSessionExpired],
  );

  const load = useCallback(async () => {
    // Only the newest request may change the list: an older, slower reply is dropped.
    const ticket = ++request.current;
    try {
      // The newest actions, plus every one still waiting or uncertain however old: a capped
      // history must never hide an action a person has to act on.
      const [recent, waiting, uncertain] = await Promise.all(
        ["", "?view=waiting", "?view=uncertain"].map(async (view) =>
          actionListSchema.parse(await coreApi(base + view)),
        ),
      );
      if (!mounted.current || ticket !== request.current) return;
      const rows = mergeViews([recent, waiting, uncertain]);
      // A card whose history is open and whose state moved: read its history again.
      for (const row of rows) {
        const before = known.current.get(row.id);
        if (before && before !== row.state && openRef.current[row.id])
          void fetchDetail(row.id, true);
      }
      // A confirmation open on a card that moved on (expired, started, decided elsewhere) closes,
      // says why, and returns focus to the heading instead of leaving it on a removed form.
      const pending = confirmRef.current;
      const latest = pending && rows.find((row) => row.id === pending.id);
      if (
        pending &&
        (!latest || !CONFIRMABLE[pending.kind].includes(latest.state))
      ) {
        // Focus moves only if it was in that confirmation: someone working elsewhere is not interrupted.
        const focused = document.activeElement;
        const wasThere =
          !focused ||
          focused === document.body ||
          Boolean(focused.closest("[data-action-confirm]"));
        confirmRef.current = null;
        setConfirm(null);
        setReason("");
        setNotice(a.confirmClosed);
        if (wasThere)
          window.requestAnimationFrame(() => heading.current?.focus());
      }
      known.current = new Map(rows.map((row) => [row.id, row.state]));
      setItems(rows);
      // A view at the server's cap may be missing its oldest entries.
      setTruncated(
        listLimit === undefined
          ? []
          : TRUNCATED_VIEWS.filter(
              (_, index) =>
                [recent, waiting, uncertain][index].length >= listLimit,
            ),
      );
      setListState("ready");
      setRefreshFailed(false);
    } catch (problem) {
      if (!mounted.current || ticket !== request.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else {
        console.error(problem);
        setListState((previous) => (previous === "ready" ? previous : "error"));
        setRefreshFailed(true);
      }
    }
  }, [base, onSessionExpired, fetchDetail, listLimit]);

  useEffect(() => {
    openRef.current = open;
  }, [open]);

  useEffect(() => {
    confirmRef.current = confirm;
  }, [confirm]);

  useEffect(() => {
    activeRef.current = active;
  }, [active]);

  useEffect(() => {
    mounted.current = true;
    // Loaded from a callback, so the first render is never followed by a synchronous update.
    // While the tab shows, the effect below loads; this one covers a panel mounted in the background.
    const first =
      enabled && !activeRef.current
        ? window.setTimeout(() => void load(), 0)
        : 0;
    return () => {
      mounted.current = false;
      window.clearTimeout(first);
    };
  }, [load, enabled]);

  // While the tab shows and the page is visible, the list follows the executor and other people
  // (new proposals, decisions): read at once when the tab opens or the page returns, then poll.
  useEffect(() => {
    if (!active || !enabled) return;
    const first = window.setTimeout(() => {
      setNow(Date.now());
      void load();
    }, 0);
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, settings.core.pollMilliseconds);
    function visible() {
      if (document.hidden) return;
      // Expiry times and the approve gate are recomputed at once, not at the next tick.
      setNow(Date.now());
      void load();
    }
    document.addEventListener("visibilitychange", visible);
    return () => {
      window.clearTimeout(first);
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [active, enabled, load]);

  // Keeps the visible expiry current.
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(
      () => setNow(Date.now()),
      settings.core.expiryTickMilliseconds,
    );
    return () => window.clearInterval(timer);
  }, [active]);

  useEffect(() => {
    if (confirm) confirmButton.current?.focus();
  }, [confirm]);

  function focusLater(id: string) {
    window.requestAnimationFrame(() => {
      const element = document.getElementById(id);
      (element ?? heading.current)?.focus();
    });
  }

  function closeConfirm(focusId: string) {
    confirmRef.current = null;
    setConfirm(null);
    setReason("");
    focusLater(focusId);
  }

  /** A confirmation always starts empty: a reason typed for one card never carries to another. */
  function openConfirm(next: Confirm) {
    setReason("");
    setOutcome("accepted");
    confirmRef.current = next;
    setConfirm(next);
  }

  async function send(
    path: string,
    body: unknown,
    message: string,
    focusId: string,
  ): Promise<boolean> {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    setNotice("");
    setError("");
    try {
      await coreApi(path, { method: "POST", csrf, body });
      if (!mounted.current) return false;
      // Cleared now, not after the re-render: the load below must not treat it as a stale confirmation.
      confirmRef.current = null;
      setConfirm(null);
      setReason("");
      setNotice(message);
      // Focus moves now, not after the reload: a person who acts again quickly keeps their place.
      focusLater(focusId);
      await load();
      return true;
    } catch (problem) {
      if (!mounted.current) return false;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else {
        setError(userMessage(problem));
        // A stale view (changed, expired, already started) is refreshed so it shows the truth.
        if (problem instanceof ApiError && problem.status === 409) void load();
      }
      return false;
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  function resetForm() {
    setTarget("");
    setTargetError("");
    setFields({});
    setEvidence([]);
    setSupersedes(null);
  }

  function allowedTarget(value: string): boolean {
    if (!policy) return false;
    try {
      return new RegExp(policy.targetPattern).test(value);
    } catch {
      // A pattern this browser cannot read is checked by the server alone.
      return true;
    }
  }

  async function propose(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!policy || !operation) return;
    if (accountKind && !via) return;
    const target = sentTarget;
    if (!allowedTarget(target)) {
      setTargetError(a.targetInvalid);
      targetField.current?.focus();
      return;
    }
    setTargetError("");
    const done = await send(
      base,
      {
        operation,
        connection:
          accountKind && via
            ? `${accountKind}-${via.id}`
            : policy.connections[0],
        target,
        fields: Object.fromEntries(
          fieldNames.map((name) => [name, fields[name] ?? ""]),
        ),
        evidence_ids: evidence,
        ...(supersedes ? { supersedes: supersedes.id } : {}),
      },
      a.proposed,
      "actions-title",
    );
    if (done) resetForm();
  }

  function startChange(item: WorkspaceAction) {
    if (!policies?.[item.operation]) return;
    setChosen(item.operation);
    setTarget(destination(item.manifest));
    setTargetError("");
    setFields({ ...item.manifest.fields });
    // Evidence replaced by a newer document version can no longer be selected: drop it visibly.
    const current = new Set(shared.map((doc) => doc.id));
    const kept = Object.keys(item.manifest.evidence).filter((id) =>
      current.has(id),
    );
    const dropped = Object.keys(item.manifest.evidence).length - kept.length;
    setEvidence(kept);
    setSupersedes(item);
    setNotice(dropped ? fill(a.evidenceDropped, { count: dropped }) : "");
    window.requestAnimationFrame(() => formHeading.current?.focus());
  }

  async function toggle(item: WorkspaceAction, view: "changes" | "history") {
    if (open[item.id] === view) {
      setOpen((current) =>
        Object.fromEntries(
          Object.entries(current).filter(([id]) => id !== item.id),
        ),
      );
      return;
    }
    // Always read again: the executor may have moved the action since it was last opened.
    setOpen((current) => ({ ...current, [item.id]: view }));
    setDetails((current) =>
      Object.fromEntries(
        Object.entries(current).filter(([id]) => id !== item.id),
      ),
    );
    await fetchDetail(item.id);
  }

  function escapeTo(focusId: string) {
    return (event: KeyboardEvent<HTMLElement>) => {
      if (event.key === "Escape") closeConfirm(focusId);
    };
  }

  // Policies and limits arrive together from a core with actions; without both nothing is offered.
  if (!policies || !limits) {
    return (
      <section className="real-card" aria-labelledby="actions-title">
        <h2 id="actions-title" ref={heading} tabIndex={-1}>
          {a.title}
        </h2>
        <p
          className={
            capabilitiesState === "error" ? "real-error" : "real-muted"
          }
        >
          {capabilitiesState === "loading"
            ? a.checking
            : capabilitiesState === "error"
              ? a.capabilitiesError
              : a.unavailable}
        </p>
      </section>
    );
  }

  const decideAllowed = canDecide && (!mfaRequired || mfaEnabled);
  const resolveMinChars = limits.resolveReasonMinChars;
  const reasonMaxChars = limits.reasonChars;

  function confirmation(item: WorkspaceAction, kind: Confirm["kind"]) {
    const opener = `${kind}-${item.id}`;
    if (kind === "resolve") {
      return (
        <form
          className="real-form real-notice"
          data-action-confirm=""
          aria-labelledby={`resolve-${item.id}-title`}
          onSubmit={(event) => {
            event.preventDefault();
            void send(
              `${base}/${item.id}/resolve`,
              { outcome, reason },
              a.resolved,
              "actions-title",
            );
          }}
        >
          <h5 id={`resolve-${item.id}-title`}>{a.resolveTitle}</h5>
          <p className="real-full">{a.resolveHelp}</p>
          <fieldset className="real-full action-fieldset">
            <legend className="sr-only">{a.resolveTitle}</legend>
            {(["accepted", "failed"] as const).map((value) => (
              <label key={value} className="action-choice">
                <input
                  type="radio"
                  name={`outcome-${item.id}`}
                  checked={outcome === value}
                  onChange={() => setOutcome(value)}
                  onKeyDown={escapeTo(opener)}
                />
                {value === "accepted" ? a.resolveAccepted : a.resolveFailed}
              </label>
            ))}
          </fieldset>
          {/* Named by an explicit label, never by wrapping: a wrapped field's name can include its own text. */}
          <div className="action-field real-full">
            <label htmlFor={`${opener}-reason`}>
              {fill(a.resolveReason, { min: resolveMinChars })}
            </label>
            <input
              id={`${opener}-reason`}
              value={reason}
              required
              minLength={resolveMinChars}
              maxLength={reasonMaxChars}
              onChange={(event) => setReason(event.currentTarget.value)}
              onKeyDown={escapeTo(opener)}
            />
          </div>
          <div className="real-button-row real-full">
            <button
              className="button button-dark"
              disabled={busy}
              onKeyDown={escapeTo(opener)}
            >
              {a.resolveSave}
            </button>
            <button
              type="button"
              ref={confirmButton}
              className="button button-outline"
              onClick={() => closeConfirm(opener)}
              onKeyDown={escapeTo(opener)}
            >
              {a.keep}
            </button>
          </div>
        </form>
      );
    }
    const question =
      kind === "approve"
        ? fill(a.approveConfirm, { destination: destination(item.manifest) })
        : kind === "reject"
          ? a.rejectConfirm
          : a.revokeConfirm;
    const yes =
      kind === "approve"
        ? a.approveYes
        : kind === "reject"
          ? a.rejectYes
          : a.revokeYes;
    const message =
      kind === "approve"
        ? a.approved
        : kind === "reject"
          ? a.rejected
          : a.revoked;
    return (
      <form
        className="real-form real-notice"
        data-action-confirm=""
        aria-labelledby={`confirm-${item.id}`}
        onSubmit={(event) => {
          event.preventDefault();
          void send(
            `${base}/${item.id}/${kind}`,
            kind === "approve"
              ? { manifest_digest: confirm?.digest }
              : { reason },
            message,
            "actions-title",
          );
        }}
      >
        <p id={`confirm-${item.id}`} className="real-full">
          {question}
        </p>
        {kind === "approve" ? (
          <p className="real-full action-digest">
            {fill(a.approveFingerprint, { digest: confirm?.digest ?? "" })}
          </p>
        ) : (
          <div className="action-field real-full">
            <label htmlFor={`${opener}-reason`}>{a.reasonLabel}</label>
            <input
              id={`${opener}-reason`}
              value={reason}
              maxLength={reasonMaxChars}
              onChange={(event) => setReason(event.currentTarget.value)}
              onKeyDown={escapeTo(opener)}
            />
          </div>
        )}
        <div className="real-button-row real-full">
          <button
            className="button button-dark"
            disabled={busy}
            onKeyDown={escapeTo(opener)}
          >
            {yes}
          </button>
          <button
            type="button"
            ref={confirmButton}
            className="button button-outline"
            onClick={() => closeConfirm(opener)}
            onKeyDown={escapeTo(opener)}
          >
            {a.keep}
          </button>
        </div>
      </form>
    );
  }

  function card(item: WorkspaceAction) {
    const label = operationLabel(item.operation);
    const names = fieldLabels(item.operation);
    const waiting = item.state === "awaiting_approval";
    const revocable = waiting || item.state === "approved";
    const left = item.expired ? 0 : minutesLeft(item.expires_at, new Date(now));
    const expiry = new Date(item.expires_at).toLocaleString();
    const detail = details[item.id];
    const view = open[item.id];
    const confirming =
      confirm?.id === item.id && CONFIRMABLE[confirm.kind].includes(item.state)
        ? confirm.kind
        : null;
    const to = destination(item.manifest);
    return (
      <article
        className="real-memory-item action-item"
        key={item.id}
        aria-labelledby={`action-${item.id}-title`}
      >
        <h4 id={`action-${item.id}-title`}>
          {label} · <span className="real-status">{a.states[item.state]}</span>
        </h4>
        <dl className="action-facts">
          <div>
            <dt>{a.to}</dt>
            <dd>{to}</dd>
          </div>
          <div>
            <dt>{a.connection}</dt>
            <dd>{item.connection}</dd>
          </div>
          {Object.entries(item.manifest.fields).map(([name, value]) => (
            <div key={name}>
              <dt>{names[name] ?? name}</dt>
              <dd className="action-value">{value}</dd>
            </div>
          ))}
          <div>
            <dt>{a.digest}</dt>
            <dd>
              <code className="action-digest">{item.manifest_digest}</code>
            </dd>
          </div>
        </dl>
        <p className="real-small">
          {a.origin[item.manifest.origin]} ·{" "}
          {fill(a.evidenceCount, {
            count: Object.keys(item.manifest.evidence).length,
          })}
        </p>
        {revocable && (
          <p className="real-small">
            {left > 0
              ? fill(a.expiresIn, { minutes: left, time: expiry })
              : fill(a.expiredAt, { time: expiry })}
          </p>
        )}
        {item.reason && <p className="real-small">{item.reason}</p>}
        {confirming ? (
          confirmation(item, confirming)
        ) : (
          <div className="real-button-row">
            {waiting && canDecide && (
              <button
                id={`approve-${item.id}`}
                className="button button-dark"
                // Starts with the visible text, so speech and screen-reader users can name it (WCAG 2.5.3).
                aria-label={fill(a.approveLabel, {
                  approve: a.approve,
                  label,
                  destination: to,
                })}
                disabled={busy || !decideAllowed || left === 0}
                onClick={() =>
                  openConfirm({
                    id: item.id,
                    kind: "approve",
                    digest: item.manifest_digest,
                  })
                }
              >
                {a.approve}
              </button>
            )}
            {waiting && canDecide && (
              <button
                id={`reject-${item.id}`}
                className="real-text-button"
                disabled={busy}
                onClick={() =>
                  openConfirm({ id: item.id, kind: "reject", digest: "" })
                }
              >
                {a.reject}
              </button>
            )}
            {revocable && (canEdit || canDecide) && (
              <button
                id={`revoke-${item.id}`}
                className="real-text-button"
                disabled={busy}
                onClick={() =>
                  openConfirm({ id: item.id, kind: "revoke", digest: "" })
                }
              >
                {a.revoke}
              </button>
            )}
            {revocable && canEdit && (
              <button
                id={`change-${item.id}`}
                className="real-text-button"
                disabled={busy}
                onClick={() => startChange(item)}
              >
                {a.change}
              </button>
            )}
            {item.state === "referred" && canDecide && (
              <button
                id={`resolve-${item.id}`}
                className="real-text-button"
                disabled={busy || !decideAllowed}
                onClick={() =>
                  openConfirm({ id: item.id, kind: "resolve", digest: "" })
                }
              >
                {a.resolveTitle}
              </button>
            )}
            {item.supersedes && (
              <button
                className="real-text-button"
                aria-expanded={view === "changes"}
                onClick={() => void toggle(item, "changes")}
              >
                {view === "changes" ? a.hideChanges : a.showChanges}
              </button>
            )}
            <button
              className="real-text-button"
              aria-expanded={view === "history"}
              onClick={() => void toggle(item, "history")}
            >
              {view === "history" ? a.hideHistory : a.history}
            </button>
          </div>
        )}
        {(waiting || item.state === "referred") &&
          canDecide &&
          !decideAllowed && <p className="real-small">{a.mfaNeeded}</p>}
        {view && !detail && (
          <p className="real-small" role="status">
            {a.historyLoading}
          </p>
        )}
        {view === "changes" && detail?.previous && (
          <ChangeTable
            operation={item.operation}
            changes={manifestChanges(detail.previous.manifest, item.manifest)}
          />
        )}
        {view === "history" && detail && (
          <ol className="action-history">
            {detail.events.map((event) => (
              <li key={`${event.created_at}-${event.to_state}`}>
                {a.states[event.to_state as keyof typeof a.states] ??
                  event.to_state}{" "}
                · {a.by[event.actor]} ·{" "}
                <time>{new Date(event.created_at).toLocaleString()}</time>
              </li>
            ))}
          </ol>
        )}
      </article>
    );
  }

  const evidenceBounds = policy?.evidence ?? [1, 1];
  return (
    <>
      <section className="real-card" aria-labelledby="actions-title">
        <div className="action-heading">
          <h2 id="actions-title" ref={heading} tabIndex={-1}>
            {a.title}
          </h2>
          <button
            className="real-text-button"
            onClick={() => void load()}
            disabled={busy}
          >
            {a.refresh}
          </button>
        </div>
        <p className="real-muted">
          {canEdit || canDecide ? a.description : a.readOnly}
        </p>
        <p role="status" className={notice ? "real-notice" : "sr-only"}>
          {notice}
        </p>
        {error && (
          <p role="alert" className="real-error">
            {error}
          </p>
        )}
        {listState === "loading" ? (
          <p className="real-muted">{a.listLoading}</p>
        ) : listState === "error" ? (
          <p className="real-error">{a.listError}</p>
        ) : (
          <>
            {refreshFailed && <p className="real-small">{a.refreshFailed}</p>}
            {truncated.map((view) => (
              <p key={view} className="real-small">
                {fill(a.listTruncated[view], { limit: limits.listLimit })}
              </p>
            ))}
            {QUEUES.map((queue) => {
              const rows = items.filter((item) => queueOf(item) === queue);
              // Oldest first where people decide, so a new proposal never moves a card under the pointer.
              if (queue === "decide") rows.reverse();
              return (
                <div key={queue} className="action-queue">
                  <h3>{a.queues[queue]}</h3>
                  {rows.length ? (
                    rows.map(card)
                  ) : (
                    <p className="real-empty">{a.emptyQueue[queue]}</p>
                  )}
                </div>
              );
            })}
          </>
        )}
      </section>
      {canEdit && (
        <section className="real-card" aria-labelledby="propose-title">
          <h2 id="propose-title" ref={formHeading} tabIndex={-1}>
            {a.proposeTitle}
          </h2>
          {supersedes && <p className="real-notice">{a.changing}</p>}
          {documentsState === "loading" && !shared.length ? (
            <p className="real-muted">{a.documentsLoading}</p>
          ) : documentsState === "error" && !shared.length ? (
            <p className="real-error">{a.documentsError}</p>
          ) : shared.length && policy && operation ? (
            <form className="real-form" onSubmit={propose}>
              <div className="action-field">
                <label htmlFor="action-operation">{a.operation}</label>
                <select
                  id="action-operation"
                  value={operation}
                  disabled={Boolean(supersedes)}
                  onChange={(event) => {
                    setChosen(event.currentTarget.value);
                    setTarget("");
                    setTargetError("");
                    setFields({});
                  }}
                >
                  {operations.map((name) => (
                    <option key={name} value={name}>
                      {operationLabel(name)}
                    </option>
                  ))}
                </select>
              </div>
              {accountKind && !via ? (
                <p className="real-notice real-full" role="status">
                  {accountList === null
                    ? a.checking
                    : fill(a.needsAccount, {
                        label:
                          accounts?.kinds[accountKind]?.label ?? accountKind,
                      })}
                </p>
              ) : (
                <>
                  {via && (
                    <p className="real-small real-full">
                      {fill(a.accountVia, {
                        account: via.account ?? via.ownerEmail,
                      })}
                    </p>
                  )}
                  {/* The hint sits outside the label: it describes the field, it is not its name. */}
                  <div className="action-field">
                    <label htmlFor="action-target">
                      {targetLabel(operation, a.targets[policy.target])}
                    </label>
                    {accountKind === "gmail" ? (
                      <select
                        id="action-target"
                        value={target}
                        required
                        aria-invalid={targetError ? true : undefined}
                        aria-describedby="action-target-hint"
                        onChange={(event) => {
                          setTarget(event.currentTarget.value);
                          setTargetError("");
                        }}
                      >
                        <option value="">{a.recipientChoice}</option>
                        {recipients.map((address) => (
                          <option key={address} value={address}>
                            {address}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id="action-target"
                        ref={targetField}
                        value={accountKind === "drive" ? sentTarget : target}
                        readOnly={accountKind === "drive"}
                        required
                        maxLength={limits.targetChars}
                        autoComplete="off"
                        aria-invalid={targetError ? true : undefined}
                        aria-describedby="action-target-hint"
                        onChange={(event) => {
                          setTarget(event.currentTarget.value);
                          setTargetError("");
                        }}
                      />
                    )}
                    <small id="action-target-hint">
                      {targetError ? (
                        <span className="real-error">{targetError}</span>
                      ) : (
                        a.targetHint
                      )}
                    </small>
                  </div>
                  {fieldNames.map((name) => {
                    const [min, max] = policy.fields[name];
                    // Longer fields get a multi-line box (threshold in config/frontend.json).
                    const long = max > settings.core.longFieldChars;
                    const props = {
                      value: fields[name] ?? "",
                      required: true,
                      minLength: min,
                      maxLength: max,
                      onChange: (event: {
                        currentTarget: { value: string };
                      }) => {
                        const value = event.currentTarget.value;
                        setFields((current) => ({ ...current, [name]: value }));
                      },
                    };
                    return (
                      <div
                        key={name}
                        className={
                          long ? "action-field real-full" : "action-field"
                        }
                      >
                        <label htmlFor={`action-field-${name}`}>
                          {labels[name] ?? name}
                        </label>
                        {long ? (
                          <textarea
                            id={`action-field-${name}`}
                            rows={5}
                            {...props}
                          />
                        ) : (
                          <input id={`action-field-${name}`} {...props} />
                        )}
                      </div>
                    );
                  })}
                  <fieldset className="real-full action-fieldset">
                    <legend>{a.evidence}</legend>
                    <p className="real-small" id="action-evidence-hint">
                      {fill(a.evidenceHint, {
                        min: evidenceBounds[0],
                        max: evidenceBounds[1],
                      })}
                    </p>
                    {shared.map((doc) => (
                      <label key={doc.id} className="action-choice">
                        <input
                          type="checkbox"
                          checked={evidence.includes(doc.id)}
                          disabled={
                            !evidence.includes(doc.id) &&
                            evidence.length >= evidenceBounds[1]
                          }
                          aria-describedby="action-evidence-hint"
                          onChange={(event) => {
                            const checked = event.currentTarget.checked;
                            setEvidence((current) =>
                              checked
                                ? [...current, doc.id]
                                : current.filter((id) => id !== doc.id),
                            );
                          }}
                        />
                        {doc.title}
                      </label>
                    ))}
                  </fieldset>
                  <div className="real-button-row real-full">
                    <button
                      className="button button-dark"
                      disabled={busy || evidence.length < evidenceBounds[0]}
                    >
                      {supersedes ? a.proposeChange : a.propose}
                    </button>
                    {supersedes && (
                      <button
                        type="button"
                        className="button button-outline"
                        onClick={() => {
                          const id = supersedes.id;
                          resetForm();
                          focusLater(`change-${id}`);
                        }}
                      >
                        {a.cancelChange}
                      </button>
                    )}
                  </div>
                </>
              )}
            </form>
          ) : (
            <p className="real-empty">{a.noDocuments}</p>
          )}
        </section>
      )}
    </>
  );
}

function ChangeTable({
  operation,
  changes,
}: {
  operation: string;
  changes: ReturnType<typeof manifestChanges>;
}) {
  if (!changes.length) return <p className="real-small">{a.noChanges}</p>;
  const names = fieldLabels(operation);
  return (
    <div className="action-diff" role="region" aria-label={a.changesTitle}>
      <table>
        <caption>{a.changesTitle}</caption>
        <thead>
          <tr>
            <th scope="col">{a.field}</th>
            <th scope="col">{a.before}</th>
            <th scope="col">{a.after}</th>
          </tr>
        </thead>
        <tbody>
          {changes.map((change) => (
            <tr key={change.path}>
              <th scope="row">
                {changeLabel(change.path, names, {
                  to: a.to,
                  evidence: a.evidenceItem,
                  policy: a.policyLabel,
                  named: a.fieldNames,
                })}
              </th>
              <td>{change.before}</td>
              <td>
                {change.after}
                {change.before.trim() === change.after.trim() && (
                  <small className="action-whitespace">
                    {a.whitespaceChanged}
                  </small>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
