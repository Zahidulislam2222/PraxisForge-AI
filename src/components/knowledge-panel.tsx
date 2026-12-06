"use client";

import { ArrowUpRight } from "lucide-react";
import {
  type ChangeEvent,
  type FormEvent,
  type KeyboardEvent,
  useEffect,
  useRef,
  useState,
} from "react";
import { fill } from "@/lib/batches";
import { operationsContent } from "@/lib/content";
import {
  type AssistantAnswer,
  type DocumentRole,
  type KnowledgeLimits,
  type MediaType,
  acceptList,
  assistantAnswerSchema,
  characters,
  checkFile,
  citationState,
  documentDeletedSchema,
  documentTextSchema,
  documentRoles,
  documentSavedSchema,
  extensionNames,
  ingestionState,
  looksBinary,
  readableRoles,
} from "@/lib/knowledge";
import {
  ApiError,
  type KnowledgeDocument,
  coreApi,
  userMessage,
} from "@/lib/operations";

const c = operationsContent;
const k = operationsContent.knowledge;
const mediaNames: Record<string, string> = k.mediaTypes;
const roleNames: Record<string, string> = k.roleNames;
const stateText: Record<string, string> = k.states;
const nextSteps: Record<string, string> = k.nextSteps;
const fileProblems: Record<string, string> = k.fileProblems;

/** ready: limits published; unavailable: an older core without knowledge; loading or error. */
export type LimitsStatus = "loading" | "ready" | "unavailable" | "error";
export type ListState = "loading" | "ready" | "error";

/**
 * Knowledge tab: add documents with a format and reader roles, follow their indexing, remove
 * them, and ask questions answered only with cited passages. Mounted per workspace.
 */
export function KnowledgePanel({
  workspace,
  csrf,
  role,
  canEdit,
  documents,
  listState,
  status,
  limits,
  documentChars,
  onChanged,
  onSessionExpired,
}: {
  workspace: string;
  csrf: string;
  role: DocumentRole;
  canEdit: boolean;
  documents: KnowledgeDocument[];
  listState: ListState;
  status: LimitsStatus;
  limits: KnowledgeLimits | undefined;
  documentChars: number | undefined;
  onChanged: () => Promise<void>;
  /** Only an expired session goes to the console; every other error stays in this panel. */
  onSessionExpired: (error: unknown) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [content, setContent] = useState("");
  const [chosenType, setChosenType] = useState<MediaType | null>(null);
  const [roles, setRoles] = useState<DocumentRole[]>([...documentRoles]);
  const [expanded, setExpanded] = useState<string | null>(null);
  // Text of the expanded document, keyed by id and version (the list carries metadata only).
  const [text, setText] = useState<{ key: string; content: string } | null>(
    null,
  );
  const [confirming, setConfirming] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<AssistantAnswer | null>(null);
  const [askFailed, setAskFailed] = useState(false);
  const [asking, setAsking] = useState(false);
  const keepButton = useRef<HTMLButtonElement>(null);
  const listHeading = useRef<HTMLHeadingElement>(null);
  const returnFocus = useRef<string | null>(null);
  const expandedRef = useRef<string | null>(null);
  const busyRef = useRef(false);
  const mounted = useRef(true);
  const base = `/workspaces/${workspace}`;
  // The selected format follows the server's list: a stale default is never sent.
  const mediaType =
    limits && chosenType && limits.mediaTypes.includes(chosenType)
      ? chosenType
      : limits?.mediaTypes[0];
  const formats = limits ? extensionNames(limits.mediaTypes).join(", ") : "";

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    // The confirmation replaces the delete button: move focus to its safe choice. When it
    // closes, focus returns to the delete button it replaced.
    if (confirming) {
      keepButton.current?.focus();
    } else if (returnFocus.current) {
      document.getElementById(returnFocus.current)?.focus();
      returnFocus.current = null;
    }
  }, [confirming]);

  function report(problem: unknown) {
    if (!mounted.current) return;
    if (problem instanceof ApiError && problem.status === 401) {
      onSessionExpired(problem);
      return;
    }
    setError(userMessage(problem));
  }

  // After a change succeeded, a failed list refresh is not that change's failure: the console's
  // own poll reports it. Only an expired session is handled here.
  async function refreshed() {
    try {
      await onChanged();
    } catch (problem) {
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
    }
  }

  async function run(work: () => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setNotice("");
    setError("");
    try {
      await work();
    } catch (problem) {
      report(problem);
    } finally {
      busyRef.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function loadFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    if (!file || !limits || !documentChars) return;
    setError("");
    const checked = checkFile(file, limits.mediaTypes, documentChars);
    if ("problem" in checked) {
      setNotice(
        fill(fileProblems[checked.problem], { formats, max: documentChars }),
      );
      return;
    }
    let loaded: string;
    try {
      loaded = await file.text();
    } catch {
      if (mounted.current) setNotice(fileProblems.read);
      return;
    }
    if (!mounted.current) return;
    if (looksBinary(loaded)) {
      setNotice(fileProblems.binary);
      return;
    }
    // The byte check above is a quick bound; the text itself must fit too.
    if (characters(loaded) > documentChars) {
      setNotice(fill(fileProblems.size, { max: documentChars }));
      return;
    }
    setContent(loaded);
    setChosenType(checked.mediaType);
    setNotice(fill(k.fileLoaded, { name: file.name }));
  }

  function toggleRole(name: DocumentRole, checked: boolean) {
    setRoles((value) =>
      checked
        ? [...new Set([...value, name])]
        : value.filter((item) => item !== name),
    );
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    if (limits && !roles.includes(role)) {
      setNotice(k.ownRoleRequired);
      return;
    }
    await run(async () => {
      const body = {
        title: data.get("title"),
        source: data.get("source"),
        content,
        ...(limits ? { media_type: mediaType, allowed_roles: roles } : {}),
      };
      const saved = documentSavedSchema.parse(
        await coreApi(`${base}/documents`, { method: "POST", csrf, body }),
      );
      if (!mounted.current) return;
      if (saved.duplicate) {
        setNotice(k.duplicate);
        return;
      }
      form.reset();
      setContent("");
      setRoles([...documentRoles]);
      setChosenType(null);
      setNotice(
        saved.chunks === undefined
          ? c.saved
          : fill(k.savedVersion, {
              version: saved.version,
              chunks: saved.chunks,
            }),
      );
      await refreshed();
    });
  }

  function cancelDelete(id: string) {
    returnFocus.current = `delete-${id}`;
    setConfirming(null);
  }

  async function remove(document: KnowledgeDocument) {
    // Confirmed: focus goes to the list heading once the list is refreshed, not back to the
    // delete button of a document that is about to disappear.
    returnFocus.current = null;
    setConfirming(null);
    setDeleting(document.id);
    let removed = false;
    await run(async () => {
      try {
        const result = await coreApi(`${base}/documents/${document.id}`, {
          method: "DELETE",
          csrf,
        });
        if (!mounted.current) return;
        removed = true;
        const parsed = documentDeletedSchema.safeParse(result);
        setNotice(
          parsed.success
            ? fill(k.deleted, {
                chunks: parsed.data.chunksRemoved,
                versions: parsed.data.versionsRemoved ?? 1,
                episodes: parsed.data.episodesExpired ?? 0,
                commitments: parsed.data.commitmentsRemoved ?? 0,
              })
            : k.deletedUnknown,
        );
        await refreshed();
      } finally {
        if (mounted.current) {
          setDeleting(null);
          // Removed: its controls are gone, so continue from the list heading. Refused: the
          // document is still there, so focus returns to its delete button.
          if (removed) listHeading.current?.focus();
          else window.document.getElementById(`delete-${document.id}`)?.focus();
        }
      }
    });
  }

  async function toggleText(document: KnowledgeDocument) {
    if (expanded === document.id) {
      expandedRef.current = null;
      setExpanded(null);
      return;
    }
    expandedRef.current = document.id;
    setExpanded(document.id);
    if (document.content !== undefined) return;
    const key = `${document.id}:${document.version}`;
    if (text?.key === key) return;
    try {
      const loaded = documentTextSchema.parse(
        await coreApi(`${base}/documents/${document.id}`),
      );
      // A slower earlier request must not replace the text of the document now open.
      if (mounted.current && expandedRef.current === loaded.id)
        setText({
          key: `${loaded.id}:${loaded.version}`,
          content: loaded.content,
        });
    } catch (problem) {
      if (mounted.current && expandedRef.current === document.id) {
        expandedRef.current = null;
        setExpanded(null);
      }
      report(problem);
    }
  }

  async function ask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (asking) return;
    setAsking(true);
    setAnswer(null);
    setAskFailed(false);
    setError("");
    try {
      const reply = assistantAnswerSchema.parse(
        await coreApi(`${base}/assistant`, {
          method: "POST",
          csrf,
          body: { question },
        }),
      );
      if (mounted.current) setAnswer(reply);
    } catch (problem) {
      // Shown where the answer appears (the fourth answer state), not in the alert above the form.
      if (problem instanceof ApiError && problem.status === 401)
        report(problem);
      else if (mounted.current) {
        if (!(problem instanceof ApiError)) console.error(problem);
        setAskFailed(true);
      }
    } finally {
      if (mounted.current) setAsking(false);
    }
  }

  function escapeTo(id: string) {
    return (event: KeyboardEvent<HTMLElement>) => {
      if (event.key === "Escape") cancelDelete(id);
    };
  }

  const limitsMessage =
    status === "loading"
      ? k.limitsLoading
      : status === "error"
        ? k.limitsError
        : k.unavailable;
  // An older core without published limits still takes documents; the server checks them.
  const formOpen = canEdit && (status === "ready" || status === "unavailable");
  return (
    <>
      <section className="real-card" aria-labelledby="knowledge-title">
        <h2 id="knowledge-title">{c.knowledgeTitle}</h2>
        <p className="real-muted">
          {canEdit ? c.knowledgeDescription : c.readOnly}
        </p>
        {/* Always mounted, so screen readers announce each new message. */}
        <p role="status" className={notice ? "real-notice" : "sr-only"}>
          {notice}
        </p>
        {error && (
          <p role="alert" className="real-error">
            {error}
          </p>
        )}
        {canEdit && !formOpen && <p className="real-muted">{limitsMessage}</p>}
        {formOpen && (
          <form onSubmit={save} className="real-form">
            <label>
              {c.documentTitle}
              <input name="title" required maxLength={limits?.titleChars} />
            </label>
            <label>
              {c.documentSource}
              <input name="source" required maxLength={limits?.sourceChars} />
            </label>
            {limits && (
              <>
                <label>
                  {k.mediaType}
                  <select
                    value={mediaType}
                    onChange={(event) =>
                      setChosenType(event.currentTarget.value as MediaType)
                    }
                  >
                    {limits.mediaTypes.map((type) => (
                      <option key={type} value={type}>
                        {mediaNames[type] ?? type}
                      </option>
                    ))}
                  </select>
                </label>
                {documentChars && (
                  <label>
                    {fill(k.file, { formats })}
                    <input
                      type="file"
                      accept={acceptList(limits.mediaTypes)}
                      onChange={(event) => void loadFile(event)}
                    />
                  </label>
                )}
                <fieldset className="real-full knowledge-roles">
                  <legend>{k.rolesLegend}</legend>
                  <p className="real-small">{k.rolesHint}</p>
                  {documentRoles.map((name) => (
                    <label className="real-checkbox" key={name}>
                      <input
                        type="checkbox"
                        checked={name === "owner" || roles.includes(name)}
                        disabled={name === "owner"}
                        onChange={(event) =>
                          toggleRole(name, event.currentTarget.checked)
                        }
                      />
                      <span>{roleNames[name]}</span>
                    </label>
                  ))}
                </fieldset>
              </>
            )}
            <label className="real-full">
              {c.documentText}
              <textarea
                name="content"
                required
                minLength={limits?.documentMinChars}
                maxLength={documentChars}
                rows={8}
                value={content}
                aria-describedby={
                  documentChars ? "knowledge-counter" : undefined
                }
                onChange={(event) => setContent(event.currentTarget.value)}
              />
            </label>
            {documentChars && (
              <small id="knowledge-counter" className="real-full">
                {fill(k.counter, {
                  count: characters(content),
                  max: documentChars,
                })}
              </small>
            )}
            <button className="button button-dark" disabled={busy}>
              {busy ? c.busy : c.saveDocument}
              <ArrowUpRight size={17} />
            </button>
          </form>
        )}
      </section>

      <section className="real-card" aria-labelledby="ask-title">
        <h2 id="ask-title">{k.askTitle}</h2>
        {status === "ready" && limits ? (
          <>
            <p className="real-muted">
              {k.askDescription}{" "}
              {limits.semantic ? k.semanticOn : k.semanticOff}
            </p>
            <form onSubmit={ask} className="real-form knowledge-ask">
              <label className="real-full">
                {k.question}
                <input
                  value={question}
                  onChange={(event) => setQuestion(event.currentTarget.value)}
                  required
                  minLength={limits.questionChars[0]}
                  maxLength={limits.questionChars[1]}
                />
              </label>
              <button className="button button-dark" disabled={asking}>
                {asking ? (limits.answerCheck ? k.checking : k.asking) : k.ask}
              </button>
            </form>
            <div aria-live="polite">
              {askFailed && (
                <div className="real-notice knowledge-answer">
                  <h3>{k.askFailedTitle}</h3>
                  <p>{k.askFailed}</p>
                </div>
              )}
              {answer?.status === "insufficient_evidence" && (
                <div className="real-notice knowledge-answer">
                  <h3>{k.insufficientTitle}</h3>
                  <p>{k.insufficient}</p>
                  <p>
                    {nextSteps[answer.next_step] ??
                      nextSteps.add_or_share_document}
                  </p>
                </div>
              )}
              {answer?.status === "answered" && (
                <div className="knowledge-answer">
                  <p>
                    {answer.mode === "checked" ? k.checkedIntro : k.answerIntro}
                  </p>
                  <ol className="knowledge-citations">
                    {answer.citations.map((item) => (
                      <li key={`${item.document_id}:${item.ordinal}`}>
                        <strong>
                          {fill(k.citation, {
                            title: item.title,
                            version: item.version,
                            part: item.ordinal + 1,
                          })}
                        </strong>
                        <div
                          className="knowledge-excerpt"
                          role="region"
                          tabIndex={0}
                          aria-label={fill(k.excerptLabel, {
                            title: item.title,
                          })}
                        >
                          <blockquote className="real-preformatted">
                            {item.excerpt}
                          </blockquote>
                        </div>
                        <small>{k.untrusted}</small>
                        {citationState(item, documents, limits.listLimit) ===
                          "stale" && <p className="real-error">{k.stale}</p>}
                      </li>
                    ))}
                  </ol>
                </div>
              )}
            </div>
          </>
        ) : (
          <p className="real-muted">{limitsMessage}</p>
        )}
      </section>

      <section className="real-card" aria-labelledby="knowledge-list-title">
        <h2 id="knowledge-list-title" ref={listHeading} tabIndex={-1}>
          {k.listTitle}
        </h2>
        {listState === "error" && !documents.length ? (
          <p className="real-error">{k.listError}</p>
        ) : listState === "loading" ? (
          <p className="real-muted">{k.listLoading}</p>
        ) : documents.length ? (
          documents.map((document) => {
            const state = ingestionState(document, Boolean(limits?.semantic));
            const readers = readableRoles(
              document.allowed_roles ?? documentRoles,
            );
            return (
              <article key={document.id} className="real-document">
                <div className="real-section-top">
                  <h3>{document.title}</h3>
                  <span>
                    {fill(k.versionLabel, { version: document.version })}
                  </span>
                </div>
                <p className="real-small">
                  {document.media_type
                    ? fill(k.sourceLine, {
                        source: document.source,
                        format:
                          mediaNames[document.media_type] ??
                          document.media_type,
                      })
                    : document.source}
                </p>
                {document.allowed_roles && (
                  <p className="real-small">
                    {fill(k.visibleTo, {
                      roles: readers
                        .map((name) => roleNames[name])
                        .join(k.roleSeparator),
                    })}
                  </p>
                )}
                {document.chunks !== undefined && (
                  <p
                    className={`real-status knowledge-state knowledge-state-${state}`}
                  >
                    {fill(stateText[state], {
                      chunks: document.chunks,
                      embedded: document.embedded ?? 0,
                    })}
                  </p>
                )}
                <button
                  className="real-text-button"
                  aria-expanded={expanded === document.id}
                  onClick={() => void toggleText(document)}
                >
                  {expanded === document.id ? k.hideText : k.showText}
                </button>
                {expanded === document.id && (
                  <div
                    className="real-preformatted"
                    role="region"
                    tabIndex={0}
                    aria-label={fill(k.textLabel, { title: document.title })}
                  >
                    {document.content ??
                      (text?.key === `${document.id}:${document.version}`
                        ? text.content
                        : k.loadingText)}
                  </div>
                )}
                <code className="real-hash">{document.content_hash}</code>
                {canEdit &&
                  (confirming === document.id ? (
                    <div
                      className="real-notice"
                      role="group"
                      aria-labelledby={`delete-question-${document.id}`}
                    >
                      <p id={`delete-question-${document.id}`}>
                        {fill(k.deleteConfirm, {
                          title: document.title,
                          version: document.version,
                        })}
                      </p>
                      <div className="real-button-row">
                        <button
                          className="button button-dark"
                          disabled={busy}
                          onClick={() => void remove(document)}
                          onKeyDown={escapeTo(document.id)}
                        >
                          {k.deleteYes}
                        </button>
                        <button
                          ref={keepButton}
                          className="button button-outline"
                          onClick={() => cancelDelete(document.id)}
                          onKeyDown={escapeTo(document.id)}
                        >
                          {k.deleteNo}
                        </button>
                      </div>
                    </div>
                  ) : (
                    <button
                      id={`delete-${document.id}`}
                      className="real-text-button"
                      disabled={busy}
                      onClick={() => setConfirming(document.id)}
                    >
                      {deleting === document.id ? k.deleting : c.deleteDocument}
                    </button>
                  ))}
              </article>
            );
          })
        ) : (
          <p className="real-empty">{c.emptyKnowledge}</p>
        )}
      </section>
    </>
  );
}
