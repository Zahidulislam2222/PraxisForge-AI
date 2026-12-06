"use client";
import Link from "next/link";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import {
  Activity,
  ArrowLeft,
  ArrowUpRight,
  CalendarClock,
  Check,
  Download,
  FileText,
  GitFork,
  Layers,
  LayoutDashboard,
  LogOut,
  Network,
  RefreshCw,
  Send,
  ShieldCheck,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import { z } from "zod";
import { AccessPanel } from "./access-panel";
import { ActionsPanel } from "./actions-panel";
import { BatchPanel } from "./batch-panel";
import { ConnectionsPanel } from "./connections-panel";
import { DegradationBanner } from "./degradation-banner";
import { HealthPanel } from "./health-panel";
import { RelationshipsPanel } from "./relationships-panel";
import { SchedulesPanel } from "./schedules-panel";
import { SkillsPanel } from "./skills-panel";
import {
  connectionFor,
  connectionsSchema,
  returnedOutcome,
} from "@/lib/connections";
import { fill } from "@/lib/batches";
import {
  KnowledgePanel,
  type LimitsStatus,
  type ListState,
} from "./knowledge-panel";

type LoadStates = Record<"documents" | "capabilities" | "memory", ListState>;
const loadingAll: LoadStates = {
  documents: "loading",
  capabilities: "loading",
  memory: "loading",
};
/** A failed poll keeps a part that loaded before as ready; it is an error only if it never loaded. */
function settled(result: PromiseSettledResult<unknown>, previous: ListState) {
  if (result.status === "fulfilled") return "ready";
  return previous === "ready" ? "ready" : "error";
}
import { MemoryPanel } from "./memory-panel";
import { isShared } from "@/lib/knowledge";
import { Brand } from "./brand";
import { operationsContent as c, settings } from "@/lib/content";
import {
  ApiError,
  capabilitiesSchema,
  coreApi,
  detailSchema,
  documentSchema,
  loginResultSchema,
  memorySchema,
  sessionSchema,
  taskSchema,
  type Capabilities,
  type KnowledgeDocument,
  type OwnerSession,
  type RealTask,
  type TaskDetail,
  type WorkspaceMemory,
  userMessage,
} from "@/lib/operations";

/** Tab indexes in c.tabs (nine tabs: Work to Health). */
const ACTIONS_TAB = 6;
const CONNECTIONS_TAB = 4;
const SCHEDULES_TAB = 7;
const HEALTH_TAB = 8;
const RELATIONSHIPS_TAB = 9;
const SKILLS_TAB = 10;
/** Task statuses whose draft may become an external action. */
const PROPOSABLE = ["approval", "completed"];

function TaskDialog({
  detail,
  onClose,
  onDecision,
  onCancel,
  onProposeAction,
  proposeError,
  proposeConnection,
  gmailChoice,
  busy,
  canDecide,
  canCancel,
  canPropose,
}: {
  detail: TaskDetail | null;
  onClose: () => void;
  onDecision: (decision: "approve" | "reject") => void;
  onCancel: () => void;
  /** Phase 5: turn the agent's draft into an external action that waits for a person. */
  onProposeAction: (connection?: string) => void;
  /** Why proposing failed, shown inside the dialog that is still open. */
  proposeError: string;
  proposeConnection: string;
  /** The person's active Gmail connection ("gmail-<id>" and its address), when there is one. */
  gmailChoice: { name: string; account: string } | null;
  busy: boolean;
  canDecide: boolean;
  canCancel: boolean;
  canPropose: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    if (detail && !dialog?.open) dialog?.showModal();
    if (!detail && dialog?.open) dialog.close();
  }, [detail]);
  const action = detail?.approval?.payload;
  function downloadReceipt() {
    if (detail?.status !== "completed" || !detail.receipt) return;
    const taskId = z.uuid().safeParse(detail.id);
    if (!taskId.success) return;
    const payload = {
      task_id: taskId.data,
      receipt: {
        id: detail.receipt.id,
        verification: detail.receipt.verification,
        payload_hash: detail.approval?.payload_hash ?? null,
      },
      approved_action: detail.receipt.artifact,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    try {
      anchor.href = url;
      anchor.download = `${c.receiptFilenamePrefix}-${taskId.data}.json`;
      anchor.hidden = true;
      ref.current?.appendChild(anchor);
      anchor.click();
    } finally {
      anchor.remove();
      // Release after the browser has processed the download click.
      setTimeout(() => URL.revokeObjectURL(url), 0);
    }
  }
  return (
    <dialog
      ref={ref}
      className="task-dialog real-dialog"
      onClose={onClose}
      aria-labelledby="real-task-title"
      data-lenis-prevent
    >
      {detail && (
        <>
          <div className="dialog-top">
            <span>
              {c.taskStatuses[detail.status]} / {detail.stage}
            </span>
            <button
              className="icon-button"
              aria-label={c.close}
              onClick={() => ref.current?.close()}
            >
              <X />
            </button>
          </div>
          <div className="dialog-heading">
            <h2 id="real-task-title">{detail.request.client}</h2>
            <p>{detail.request.request}</p>
          </div>
          <div className="real-detail-body">
            {detail.error && (
              <p className="real-notice">
                <strong>{c.error}</strong> {detail.error}
              </p>
            )}
            {detail.result && (
              <section>
                <h3>{c.summary}</h3>
                <p>{detail.result.summary}</p>
              </section>
            )}
            {action && (
              <section>
                <span className="eyebrow">{c.approvalTitle}</span>
                <p className="real-notice">{c.approvalNotice}</p>
                <dl className="real-action-meta">
                  <div>
                    <dt>{c.recipient}</dt>
                    <dd>{action.recipient}</dd>
                  </div>
                  <div>
                    <dt>{c.account}</dt>
                    <dd>{action.account}</dd>
                  </div>
                </dl>
                <h3>{action.subject}</h3>
                <p className="real-preformatted">{action.body}</p>
                <h3>{c.commitments}</h3>
                <ul>
                  {action.commitments.map((item, index) => (
                    <li key={index}>{item}</li>
                  ))}
                </ul>
                <h3>{c.sourceIds}</h3>
                <ul>
                  {action.source_ids.map((id) => (
                    <li key={id}>
                      <code>{id}</code>
                    </li>
                  ))}
                </ul>
                <p className="real-small">
                  {c.expiry}:{" "}
                  {new Date(detail.approval!.expires_at).toLocaleString()}
                </p>
                <code className="real-hash">
                  {detail.approval!.payload_hash}
                </code>
              </section>
            )}
            {detail.receipt && (
              <section className="real-receipt">
                <ShieldCheck size={25} />
                <h3>{c.receipt}</h3>
                <p>{detail.receipt.verification}</p>
                <code>{detail.receipt.id}</code>
                {detail.status === "completed" && (
                  <button
                    type="button"
                    className="button button-outline"
                    onClick={downloadReceipt}
                  >
                    {c.downloadReceipt}
                    <Download size={17} />
                  </button>
                )}
              </section>
            )}
            <section>
              <h3>{c.events}</h3>
              <ol className="real-events">
                {detail.events.map((event, index) => (
                  <li key={index}>
                    <span>{event.kind}</span>
                    <time>{new Date(event.created_at).toLocaleString()}</time>
                  </li>
                ))}
              </ol>
            </section>
            <div className="real-button-row">
              {detail.status === "approval" && canDecide && (
                <>
                  <button
                    className="button button-dark"
                    disabled={busy}
                    onClick={() => onDecision("approve")}
                  >
                    {c.approve}
                    <Check size={17} />
                  </button>
                  <button
                    className="button button-outline"
                    disabled={busy}
                    onClick={() => onDecision("reject")}
                  >
                    {c.reject}
                  </button>
                </>
              )}
              {canCancel &&
                ["queued", "running", "approval"].includes(detail.status) && (
                  <button
                    className="button button-outline"
                    disabled={busy}
                    onClick={onCancel}
                  >
                    {c.cancel}
                  </button>
                )}
              {canPropose && action && PROPOSABLE.includes(detail.status) && (
                <button
                  className="button button-outline"
                  disabled={busy}
                  aria-describedby="propose-draft-help"
                  onClick={() => onProposeAction()}
                >
                  {c.actions.proposeDraft}
                </button>
              )}
              {canPropose &&
                action &&
                gmailChoice &&
                PROPOSABLE.includes(detail.status) && (
                  <button
                    className="button button-outline"
                    disabled={busy}
                    aria-describedby="propose-draft-help"
                    onClick={() => onProposeAction(gmailChoice.name)}
                  >
                    {fill(c.actions.proposeViaGmail, {
                      account: gmailChoice.account,
                    })}
                  </button>
                )}
            </div>
            {canPropose && action && PROPOSABLE.includes(detail.status) && (
              <p id="propose-draft-help" className="real-small">
                {fill(c.actions.proposeDraftHelp, {
                  connection: proposeConnection,
                })}
              </p>
            )}
            {proposeError && (
              <p role="alert" className="real-error">
                {proposeError}
              </p>
            )}
          </div>
        </>
      )}
    </dialog>
  );
}

export function Operations() {
  const [session, setSession] = useState<OwnerSession | null | undefined>(
    undefined,
  );
  const [workspace, setWorkspace] = useState("");
  const [tab, setTab] = useState(0);
  // Back from Google's consent screen (?connection=...): open Connections, which says what happened.
  useEffect(() => {
    if (!returnedOutcome(window.location.search)) return;
    const opened = window.setTimeout(() => setTab(CONNECTIONS_TAB), 0);
    return () => window.clearTimeout(opened);
  }, []);
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [tasks, setTasks] = useState<RealTask[]>([]);
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  // Each part loads on its own, so one failing endpoint never hides the others.
  const [loads, setLoads] = useState<LoadStates>(loadingAll);
  const [memory, setMemory] = useState<WorkspaceMemory>({
    episodes: [],
    commitments: [],
  });
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const detailId = useRef<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [proposeError, setProposeError] = useState("");
  const [busy, setBusy] = useState(false);
  const [mfaPending, setMfaPending] = useState(false);
  const [invite, setInvite] = useState<string | null>(null);
  const submissions = useRef(
    new Map<string, { payload: string; key: string }>(),
  );
  const inFlight = useRef(false);
  const scope = useRef({ workspace: "", generation: 0 });
  const switchWorkspace = useCallback((next: string) => {
    scope.current = {
      workspace: next,
      generation: scope.current.generation + 1,
    };
    detailId.current = null;
    if (!next) submissions.current.clear();
    setDetail(null);
    setDocuments([]);
    setTasks([]);
    setMemory({ episodes: [], commitments: [] });
    setCapabilities(null);
    setLoads(loadingAll);
    setError("");
    setNotice("");
    setWorkspace(next);
  }, []);
  const fail = useCallback(
    (error: unknown) => {
      // Reset first: switchWorkspace clears the error, so setting it before would hide it (a wrong
      // password at sign-in showed nothing at all).
      if (error instanceof ApiError && error.status === 401) {
        switchWorkspace("");
        setSession(null);
      }
      setError(userMessage(error));
    },
    [switchWorkspace],
  );
  const acceptSession = useCallback(
    (value: OwnerSession) => {
      setSession(value);
      const current = scope.current.workspace;
      switchWorkspace(
        value.workspaces.some((w) => w.id === current)
          ? current
          : (value.workspaces[0]?.id ?? ""),
      );
    },
    [switchWorkspace],
  );
  useEffect(() => {
    // Invitation links carry the token in the fragment, which never reaches a server.
    function readInvitation() {
      const match = /^#invite=([A-Za-z0-9_-]{20,128})$/.exec(
        window.location.hash,
      );
      if (!match) return;
      const token = match[1];
      window.history.replaceState(null, "", window.location.pathname);
      setInvite(token);
    }
    // A link opened in an already loaded console arrives as a fragment change only.
    window.addEventListener("hashchange", readInvitation);
    queueMicrotask(readInvitation);
    return () => window.removeEventListener("hashchange", readInvitation);
  }, []);
  useEffect(() => {
    let active = true;
    coreApi("/session")
      .then((value) => {
        if (active) acceptSession(sessionSchema.parse(value));
      })
      .catch((error) => {
        if (active) {
          setSession(null);
          if (!(error instanceof ApiError && error.status === 401)) fail(error);
        }
      });
    return () => {
      active = false;
    };
  }, [acceptSession, fail]);
  const refresh = useCallback(async () => {
    if (!workspace || !session) return;
    const generation = scope.current.generation;
    const selectedTask = detailId.current;
    const path = `/workspaces/${workspace}`;
    const values = await Promise.allSettled([
      coreApi(path + "/documents").then((v) =>
        z.array(documentSchema).parse(v),
      ),
      coreApi(path + "/tasks").then((v) => z.array(taskSchema).parse(v)),
      coreApi("/capabilities").then((v) => capabilitiesSchema.parse(v)),
      coreApi(path + "/memory").then((v) => memorySchema.parse(v)),
    ]);
    if (
      scope.current.generation !== generation ||
      scope.current.workspace !== workspace
    )
      return;
    const [documentList, taskList, published, workspaceMemory] = values;
    if (documentList.status === "fulfilled") setDocuments(documentList.value);
    if (taskList.status === "fulfilled") setTasks(taskList.value);
    if (published.status === "fulfilled") setCapabilities(published.value);
    if (workspaceMemory.status === "fulfilled")
      setMemory(workspaceMemory.value);
    // A part that loaded once stays shown (marked "ready") while a later poll fails.
    setLoads((previous) => ({
      documents: settled(documentList, previous.documents),
      capabilities: settled(published, previous.capabilities),
      memory: settled(workspaceMemory, previous.memory),
    }));
    const failed = values.find((value) => value.status === "rejected");
    if (failed) throw failed.reason;
    if (selectedTask) {
      const value = detailSchema.parse(
        await coreApi(path + "/tasks/" + selectedTask),
      );
      if (
        scope.current.generation === generation &&
        scope.current.workspace === workspace &&
        detailId.current === selectedTask
      )
        setDetail(value);
    }
  }, [workspace, session]);
  useEffect(() => {
    let active = true;
    const update = () =>
      refresh().catch((error) => {
        if (active) fail(error);
      });
    void update();
    const timer = setInterval(update, settings.core.pollMilliseconds);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [refresh, fail]);
  async function action(work: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true;
    const generation = scope.current.generation;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await work();
    } catch (error) {
      if (scope.current.generation === generation) fail(error);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    await action(async () => {
      const result = loginResultSchema.parse(
        await coreApi("/login", {
          method: "POST",
          body: { email: data.get("email"), password: data.get("password") },
        }),
      );
      form.reset();
      if (result.status === "mfa_required") {
        setMfaPending(true);
        return;
      }
      acceptSession(sessionSchema.parse(await coreApi("/session")));
    });
  }
  async function verifySecondFactor(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const code = String(new FormData(form).get("code") ?? "").trim();
    await action(async () => {
      try {
        await coreApi("/login/mfa", { method: "POST", body: { code } });
      } catch (error) {
        // 410: the pending sign-in expired or used up its attempts; start from the password.
        if (error instanceof ApiError && error.status === 410)
          setMfaPending(false);
        throw error;
      }
      form.reset();
      setMfaPending(false);
      acceptSession(sessionSchema.parse(await coreApi("/session")));
    });
  }
  async function acceptInvitation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!invite) return;
    const data = new FormData(event.currentTarget);
    await action(async () => {
      await coreApi("/invitations/accept", {
        method: "POST",
        body: {
          token: invite,
          email: String(data.get("email") ?? "")
            .trim()
            .toLowerCase(),
          password: data.get("password"),
        },
      });
      setInvite(null);
      setNotice(c.inviteJoined);
    });
  }
  async function createTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    const generation = scope.current.generation;
    const form = event.currentTarget;
    const data = new FormData(form);
    const body = {
      request: data.get("request"),
      client: data.get("client"),
      recipient: data.get("recipient"),
      account: settings.core.draftAccount,
      document_ids: data.getAll("document_ids"),
    };
    const payload = JSON.stringify(body);
    const submissionId = workspace + ":" + payload;
    const pending = submissions.current.get(submissionId) ?? {
      payload,
      key: crypto.randomUUID(),
    };
    submissions.current.set(submissionId, pending);
    await action(async () => {
      await coreApi(`/workspaces/${workspace}/tasks`, {
        method: "POST",
        csrf: session!.csrf,
        idempotencyKey: pending.key,
        body,
      });
      if (submissions.current.get(submissionId) === pending)
        submissions.current.delete(submissionId);
      if (scope.current.generation !== generation) return;
      form.reset();
      await refresh();
    });
  }
  async function openTask(id: string) {
    if (inFlight.current) return;
    const generation = scope.current.generation;
    detailId.current = id;
    await action(async () => {
      const value = detailSchema.parse(
        await coreApi(`/workspaces/${workspace}/tasks/${id}`),
      );
      if (
        scope.current.generation === generation &&
        scope.current.workspace === workspace &&
        detailId.current === id
      )
        setDetail(value);
    });
  }
  function closeDetail() {
    detailId.current = null;
    setDetail(null);
    setProposeError("");
  }
  async function decide(decision: "approve" | "reject") {
    if (!detail?.approval) return;
    await action(async () => {
      await coreApi(`/workspaces/${workspace}/tasks/${detail.id}/decision`, {
        method: "POST",
        csrf: session!.csrf,
        body: { decision, payload_hash: detail.approval!.payload_hash },
      });
      await refresh();
    });
  }
  // The person's active Gmail connection, offered as a second way to send a task draft. Kept per
  // task so a reply for an earlier dialog never shows in a later one.
  const detailTask = detail?.id ?? null;
  const [gmailFor, setGmailFor] = useState<{
    task: string;
    choice: { name: string; account: string } | null;
  } | null>(null);
  const gmailChoice =
    gmailFor && gmailFor.task === detailTask ? gmailFor.choice : null;
  // Hooks run before the signed-out early return, so the role is read from the session here.
  const editsTasks = ["owner", "operator"].includes(
    session?.workspaces.find((space) => space.id === workspace)?.role ?? "",
  );
  useEffect(() => {
    if (!detailTask || !workspace || !editsTasks) return;
    let cancelled = false;
    coreApi(`/workspaces/${workspace}/connections`)
      .then((value) => {
        if (cancelled) return;
        const listed = connectionsSchema.parse(value);
        // Only the person's own connection: the server refuses anyone else's (403).
        const gmail = listed.enabled
          ? (connectionFor(
              "gmail",
              listed.connections.filter((item) => item.mine),
            ) ?? null)
          : null;
        setGmailFor({
          task: detailTask,
          choice:
            gmail && gmail.account
              ? { name: `gmail-${gmail.id}`, account: gmail.account }
              : null,
        });
      })
      .catch(() => {
        // Unreadable: only the default (simulator) choice is offered.
      });
    return () => {
      cancelled = true;
    };
  }, [detailTask, workspace, editsTasks]);

  async function proposeDraft(connection?: string) {
    if (!detail || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setProposeError("");
    try {
      await coreApi(
        `/workspaces/${workspace}/tasks/${detail.id}/propose-action`,
        {
          method: "POST",
          csrf: session!.csrf,
          body: connection ? { connection } : {},
        },
      );
      closeDetail();
      setTab(ACTIONS_TAB);
      setNotice(c.actions.proposed);
      window.requestAnimationFrame(() =>
        document.getElementById("actions-title")?.focus(),
      );
    } catch (error) {
      // The dialog stays open: the reason belongs next to the button that failed.
      if (error instanceof ApiError && error.status === 401) fail(error);
      else setProposeError(userMessage(error));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  const refreshSession = useCallback(() => {
    // A reply that lands after a sign-out or a workspace switch must not restore the old session.
    const generation = scope.current.generation;
    coreApi("/session")
      .then((value) => {
        if (scope.current.generation === generation)
          setSession(sessionSchema.parse(value));
      })
      .catch((error) => {
        if (scope.current.generation === generation) fail(error);
      });
  }, [fail]);
  async function cancelTask() {
    if (!detail) return;
    await action(async () => {
      await coreApi(`/workspaces/${workspace}/tasks/${detail.id}/cancel`, {
        method: "POST",
        csrf: session!.csrf,
        body: {},
      });
      await refresh();
    });
  }
  async function createWorkspace(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    await action(async () => {
      const value = z.object({ id: z.string() }).parse(
        await coreApi("/workspaces", {
          method: "POST",
          csrf: session!.csrf,
          body: { name: data.get("name") },
        }),
      );
      acceptSession(sessionSchema.parse(await coreApi("/session")));
      switchWorkspace(value.id);
      form.reset();
    });
  }
  if (session === undefined)
    return (
      <main id="main" className="real-loading">
        <Brand />
        <p>{c.loading}</p>
      </main>
    );
  if (!session)
    return (
      <main id="main" className="real-login">
        <div className="real-login-art">
          <Brand light />
          <span className="eyebrow">{c.eyebrow}</span>
          <h1>{c.title}</h1>
          <p>{c.description}</p>
          <Link href={settings.routes.home}>
            <ArrowLeft size={16} />
            {c.back}
          </Link>
        </div>
        <div className="real-login-form">
          {invite ? (
            <>
              <h2>{c.inviteTitle}</h2>
              <p>{c.inviteDescription}</p>
              <form key="invite" onSubmit={acceptInvitation}>
                <label>
                  {c.email}
                  <input
                    name="email"
                    type="email"
                    required
                    autoComplete="username"
                    maxLength={254}
                  />
                </label>
                <label>
                  {c.invitePassword}
                  <input
                    name="password"
                    type="password"
                    required
                    autoComplete="new-password"
                    maxLength={1024}
                  />
                </label>
                <button className="button button-dark" disabled={busy}>
                  {busy ? c.busy : c.inviteJoin}
                  <ArrowUpRight size={18} />
                </button>
              </form>
            </>
          ) : mfaPending ? (
            <>
              <h2>{c.mfaStepTitle}</h2>
              <p>{c.mfaStepDescription}</p>
              <form key="second-factor" onSubmit={verifySecondFactor}>
                <label>
                  {c.mfaStepCode}
                  <input
                    name="code"
                    required
                    autoComplete="one-time-code"
                    inputMode="text"
                    minLength={6}
                    maxLength={40}
                  />
                </label>
                <button className="button button-dark" disabled={busy}>
                  {busy ? c.busy : c.mfaStepVerify}
                  <ArrowUpRight size={18} />
                </button>
                <button
                  type="button"
                  className="button button-outline"
                  disabled={busy}
                  onClick={() => {
                    setMfaPending(false);
                    setError("");
                  }}
                >
                  <ArrowLeft size={18} />
                  {c.mfaStepBack}
                </button>
              </form>
            </>
          ) : (
            <>
              <h2>{c.loginTitle}</h2>
              <p>{c.loginDescription}</p>
              <form key="password" onSubmit={login}>
                <label>
                  {c.email}
                  <input
                    name="email"
                    type="email"
                    required
                    autoComplete="username"
                    maxLength={254}
                  />
                </label>
                <label>
                  {c.password}
                  <input
                    name="password"
                    type="password"
                    required
                    autoComplete="current-password"
                    maxLength={1024}
                  />
                </label>
                <button className="button button-dark" disabled={busy}>
                  {busy ? c.busy : c.signIn}
                  <ArrowUpRight size={18} />
                </button>
              </form>
            </>
          )}
          {notice && (
            <p role="status" className="real-success">
              {notice}
            </p>
          )}
          {error && (
            <p role="alert" className="real-error">
              {error}
            </p>
          )}
        </div>
      </main>
    );
  const role =
    session.workspaces.find((space) => space.id === workspace)?.role ??
    "auditor";
  const canEdit = role === "owner" || role === "operator";
  const canDecide = role === "owner" || role === "approver";
  const knowledgeStatus: LimitsStatus =
    loads.capabilities === "ready"
      ? capabilities?.knowledge
        ? "ready"
        : "unavailable"
      : loads.capabilities;
  // Only documents every role may read can be task evidence (the API enforces the same rule).
  const evidence = documents.filter(isShared);
  // Batches need the core07 limits; against an older core the form stays closed.
  const published = capabilities?.limits;
  // The policy a task's draft becomes, as the server names it (actionLimits.draftOperation).
  const draftOperation = capabilities?.actionLimits?.draftOperation;
  const draftPolicy = draftOperation
    ? capabilities?.actions?.[draftOperation]
    : undefined;
  const batchLimits =
    published?.batchItems &&
    published.bodyBytes &&
    published.requestMinChars &&
    published.evidenceItems &&
    published.titleChars &&
    published.clientChars &&
    published.recipientChars
      ? {
          maxItems: published.batchItems,
          minChars: published.requestMinChars,
          maxChars: published.requestChars,
          maxEvidence: published.evidenceItems,
          maxBodyBytes: published.bodyBytes,
          titleChars: published.titleChars,
          clientChars: published.clientChars,
          recipientChars: published.recipientChars,
        }
      : null;
  const activeCount = tasks.filter((task) =>
    ["queued", "running"].includes(task.status),
  ).length;
  return (
    <div className="real-shell">
      <aside className="real-sidebar">
        <Brand />
        <Link href={settings.routes.home} className="real-back">
          <ArrowLeft size={15} />
          {c.back}
        </Link>
        <label className="real-workspace-label">
          {c.workspace}
          <select
            disabled={busy}
            value={workspace}
            onChange={(event) => {
              closeDetail();
              switchWorkspace(event.target.value);
            }}
          >
            {session.workspaces.map((space) => (
              <option key={space.id} value={space.id}>
                {space.name}
              </option>
            ))}
          </select>
        </label>
        <p className="real-role">
          {c.roleLabel}: {c.access.roles[role]}
        </p>
        <nav aria-label="Operations navigation">
          {c.tabs.map((name, index) => {
            const Icon = [
              LayoutDashboard,
              Layers,
              FileText,
              Network,
              ShieldCheck,
              Users,
              Send,
              CalendarClock,
              Activity,
              GitFork,
              Sparkles,
            ][index];
            // Skills are platform-wide: only the platform administrator sees the tab.
            if (index === SKILLS_TAB && !session.is_admin) return null;
            return (
              <button
                key={name}
                // The visible label is hidden on narrow sidebars; keep the accessible name.
                aria-label={name}
                aria-current={tab === index ? "page" : undefined}
                onClick={() => setTab(index)}
              >
                <Icon size={18} />
                <span>{name}</span>
              </button>
            );
          })}
        </nav>
        <div className="real-sidebar-bottom">
          <span>{session.email}</span>
          <button
            disabled={busy}
            onClick={() =>
              void action(async () => {
                await coreApi("/logout", {
                  method: "POST",
                  csrf: session.csrf,
                  body: {},
                });
                setSession(null);
                switchWorkspace("");
                closeDetail();
              })
            }
          >
            <LogOut size={16} />
            {c.signOut}
          </button>
        </div>
      </aside>
      <main id="main" className="real-main" key={workspace}>
        <header className="real-heading">
          <div>
            <span className="eyebrow">{c.eyebrow}</span>
            <h1>{c.title}</h1>
            <p>{c.description}</p>
          </div>
          <button
            aria-label={c.refresh}
            className="icon-button"
            onClick={() => void action(refresh)}
            disabled={busy}
          >
            <RefreshCw size={19} />
          </button>
        </header>
        {workspace && (
          <DegradationBanner
            workspace={workspace}
            onOpenHealth={() => setTab(HEALTH_TAB)}
            onSessionExpired={fail}
          />
        )}
        <div aria-live="polite">
          {error && (
            <p role="alert" className="real-error">
              {error}
            </p>
          )}
          {notice && <p className="real-success">{notice}</p>}
          {invite && (
            // The token stays in memory so the form appears after signing out.
            <p className="real-success">
              {c.inviteSignedIn}{" "}
              <button
                type="button"
                className="button button-outline"
                onClick={() => setInvite(null)}
              >
                {c.inviteDismiss}
              </button>
            </p>
          )}
        </div>
        {tab === 0 && (
          <>
            <div className="real-metrics">
              {[
                [String(tasks.length), c.metricLabels[0]],
                [String(activeCount), c.metricLabels[1]],
                [
                  String(tasks.filter((t) => t.status === "approval").length),
                  c.metricLabels[2],
                ],
                [
                  String(tasks.filter((t) => t.status === "completed").length),
                  c.metricLabels[3],
                ],
              ].map(([value, label]) => (
                <div key={label}>
                  <span>{label}</span>
                  <strong>{value.padStart(2, "0")}</strong>
                </div>
              ))}
            </div>
            <section className="real-card">
              <h2>{c.newTask}</h2>
              <p className="real-muted">
                {canEdit ? c.taskNotice : c.readOnly}
              </p>
              <form
                onSubmit={createTask}
                className="real-form"
                hidden={!canEdit}
              >
                <label className="real-full">
                  {c.request}
                  <textarea
                    name="request"
                    required
                    minLength={10}
                    maxLength={capabilities?.limits.requestChars}
                    rows={3}
                  />
                </label>
                <label>
                  {c.client}
                  <input
                    name="client"
                    required
                    maxLength={capabilities?.limits.clientChars}
                  />
                </label>
                <label>
                  {c.recipient}
                  <input
                    name="recipient"
                    type="email"
                    required
                    maxLength={capabilities?.limits.recipientChars}
                  />
                </label>
                <fieldset className="real-full">
                  <legend>{c.evidence}</legend>
                  {evidence.length < documents.length && (
                    <p className="real-small">{c.knowledge.restrictedNote}</p>
                  )}
                  {evidence.length ? (
                    evidence.map((document) => (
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
                    <p className="real-muted">{c.emptyKnowledge}</p>
                  )}
                </fieldset>
                <button
                  className="button button-dark"
                  disabled={busy || !evidence.length}
                >
                  {busy ? c.busy : c.submitTask}
                  <ArrowUpRight size={17} />
                </button>
              </form>
            </section>
            <section className="real-card">
              <div className="real-section-top">
                <h2>{c.queueTitle}</h2>
                <span>{c.roles}</span>
              </div>
              {tasks.length ? (
                <div className="real-task-list">
                  {tasks.map((task) => (
                    <button
                      key={task.id}
                      onClick={() => void openTask(task.id)}
                      className="real-task-row"
                      disabled={busy}
                    >
                      <span>
                        <strong>{task.request.client}</strong>
                        <small>{task.request.request}</small>
                      </span>
                      <span
                        className={`real-status real-status-${task.status}`}
                      >
                        {c.taskStatuses[task.status]}
                      </span>
                      <ArrowUpRight size={18} />
                    </button>
                  ))}
                </div>
              ) : (
                <p className="real-empty">{c.emptyTasks}</p>
              )}
            </section>
          </>
        )}
        {tab === 1 &&
          (batchLimits ? (
            <BatchPanel
              key={workspace}
              workspace={workspace}
              csrf={session.csrf}
              userId={session.user_id}
              isOwner={role === "owner"}
              canEdit={canEdit}
              documents={evidence}
              limits={batchLimits}
              onError={fail}
            />
          ) : (
            // Capabilities still loading, or an older core without batches: no polling, no errors.
            <section className="real-panel" aria-live="polite">
              <p className="real-muted">
                {capabilities ? c.batches.unavailable : c.loading}
              </p>
            </section>
          ))}
        {/* Kept mounted while other tabs show, so drafts and answers survive a tab change. */}
        <div hidden={tab !== 2}>
          <KnowledgePanel
            key={workspace}
            workspace={workspace}
            csrf={session.csrf}
            role={role}
            canEdit={canEdit}
            documents={documents}
            listState={loads.documents}
            status={knowledgeStatus}
            limits={capabilities?.knowledge}
            documentChars={capabilities?.limits.documentChars}
            onChanged={refresh}
            onSessionExpired={fail}
          />
        </div>
        <div hidden={tab !== 3}>
          <MemoryPanel
            key={workspace}
            workspace={workspace}
            csrf={session.csrf}
            canEdit={canEdit}
            memory={memory}
            listState={loads.memory}
            correctionChars={capabilities?.knowledge?.correctionChars}
            onChanged={refresh}
            onSessionExpired={fail}
          />
        </div>
        {tab === CONNECTIONS_TAB && (
          <>
            <ConnectionsPanel
              key={workspace}
              workspace={workspace}
              csrf={session.csrf}
              isOwner={role === "owner"}
              canDecide={canDecide}
              mfaEnabled={session.mfa_enabled}
              mfaRequired={capabilities?.actionsRequireMfa ?? true}
              accounts={capabilities?.accounts}
              active={tab === CONNECTIONS_TAB}
              onSessionExpired={fail}
            />
            <section className="real-card">
              <h2>{c.connectionsTitle}</h2>
              <p>{c.connectionsNotice}</p>
              {capabilities && (
                <>
                  <div className="real-connection">
                    <strong>{c.localOnly}</strong>
                    <span>
                      {capabilities.model} ·{" "}
                      {capabilities.model_available
                        ? c.modelAvailable
                        : c.modelUnavailable}
                    </span>
                  </div>
                  {Object.entries(capabilities.connectors).map(
                    ([name, status]) => (
                      <div className="real-connection" key={name}>
                        <strong>{name}</strong>
                        <span>{status}</span>
                      </div>
                    ),
                  )}
                  <p className="real-small">
                    {capabilities.engine} · {capabilities.revision}
                  </p>
                </>
              )}
            </section>
            {session.is_admin && (
              <section className="real-card">
                <h2>{c.newWorkspace}</h2>
                <form onSubmit={createWorkspace} className="real-form">
                  <label>
                    {c.workspaceName}
                    <input name="name" required minLength={2} maxLength={80} />
                  </label>
                  <button className="button button-dark" disabled={busy}>
                    {c.createWorkspace}
                  </button>
                </form>
              </section>
            )}
          </>
        )}
        {tab === 5 && (
          <AccessPanel
            workspace={workspace}
            role={role}
            csrf={session.csrf}
            currentUser={session.user_id}
            onError={fail}
            onMfaChanged={refreshSession}
          />
        )}
        {/* Kept mounted, like Knowledge, so a half-written proposal survives a tab change. */}
        <div hidden={tab !== ACTIONS_TAB}>
          <ActionsPanel
            key={workspace}
            workspace={workspace}
            csrf={session.csrf}
            canEdit={canEdit}
            canDecide={canDecide}
            mfaEnabled={session.mfa_enabled}
            mfaRequired={capabilities?.actionsRequireMfa ?? true}
            documents={documents}
            documentsState={loads.documents}
            policies={capabilities?.actions}
            limits={capabilities?.actionLimits}
            accounts={capabilities?.accounts}
            capabilitiesState={loads.capabilities}
            active={tab === ACTIONS_TAB}
            onSessionExpired={fail}
          />
        </div>
        {tab === SCHEDULES_TAB && (
          <SchedulesPanel
            key={workspace}
            workspace={workspace}
            csrf={session.csrf}
            canEdit={canEdit}
            documents={documents}
            limits={capabilities?.limits}
            active={tab === SCHEDULES_TAB}
            onSessionExpired={fail}
          />
        )}
        {tab === HEALTH_TAB && (
          <HealthPanel
            key={workspace}
            workspace={workspace}
            isOwner={role === "owner"}
            active={tab === HEALTH_TAB}
            onSessionExpired={fail}
          />
        )}
        {tab === RELATIONSHIPS_TAB && (
          <RelationshipsPanel
            key={workspace}
            workspace={workspace}
            active={tab === RELATIONSHIPS_TAB}
            onSessionExpired={fail}
          />
        )}
        {tab === SKILLS_TAB && session.is_admin && (
          <SkillsPanel
            csrf={session.csrf}
            mfaEnabled={session.mfa_enabled}
            active={tab === SKILLS_TAB}
            onSessionExpired={fail}
          />
        )}
      </main>
      <TaskDialog
        detail={detail}
        onClose={closeDetail}
        onDecision={(decision) => void decide(decision)}
        onCancel={() => void cancelTask()}
        onProposeAction={(connection) => void proposeDraft(connection)}
        gmailChoice={gmailChoice}
        proposeError={proposeError}
        proposeConnection={draftPolicy?.connections[0] ?? ""}
        canPropose={canEdit && Boolean(draftPolicy)}
        busy={busy}
        canDecide={canDecide}
        canCancel={
          canEdit && (role === "owner" || detail?.owner_id === session.user_id)
        }
      />
    </div>
  );
}
