"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { content, settings } from "@/lib/content";
import {
  askAssistant,
  assistantContract,
  type AssistantAnswer,
  type AssistantScope,
  sendFeedback,
  type Turn,
} from "@/lib/assistant";
import { ApiError } from "@/lib/operations";

const copy = content.assistant;
const limit = assistantContract.questionChars;
const minimum = assistantContract.questionMinChars;
const fallbackContact = settings.routes.contact;

type NewMessage =
  | { role: "user"; text: string }
  | { role: "assistant"; answer: AssistantAnswer }
  | { role: "notice"; text: string };
type Message = NewMessage & { id: number };

function errorText(error: unknown): string {
  if (error instanceof ApiError && error.status === 429)
    return copy.rateLimited;
  if (error instanceof ApiError && error.status === 503)
    return copy.unavailable;
  return copy.error;
}

export function AssistantWidget({
  scope = { kind: "public" },
}: {
  scope?: AssistantScope;
}) {
  const [open, setOpen] = useState(false);
  const [question, setQuestion] = useState("");
  const [messages, setMessages] = useState<Message[]>([]);
  const [busy, setBusy] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const nextId = useRef(0);
  const launcher = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const panel = useRef<HTMLElement>(null);
  const panelId = useId();
  const titleId = useId();
  const countId = useId();

  const add = useCallback((message: NewMessage) => {
    nextId.current += 1;
    const id = nextId.current;
    setMessages((current) => [...current, { ...message, id }]);
  }, []);

  const close = useCallback(() => {
    setOpen(false);
    launcher.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return;
    input.current?.focus();
    // Escape closes the panel from anywhere inside it and returns focus to the launcher.
    function onKey(event: KeyboardEvent) {
      if (
        event.key === "Escape" &&
        panel.current?.contains(document.activeElement)
      )
        close();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, close]);

  useEffect(() => () => controller.current?.abort(), []);

  function history(): Turn[] {
    return messages.flatMap((message): Turn[] =>
      message.role === "user"
        ? [{ role: "user", text: message.text }]
        : message.role === "assistant"
          ? [{ role: "assistant", text: message.answer.answer }]
          : [],
    );
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const text = question.trim();
    if (text.length < minimum || busy) return;
    const previous = history();
    add({ role: "user", text });
    setQuestion("");
    setBusy(true);
    const current = new AbortController();
    controller.current = current;
    try {
      const answer = await askAssistant(scope, text, previous, current.signal);
      if (controller.current === current) add({ role: "assistant", answer });
    } catch (error) {
      // A restart clears the controller first, so a superseded request adds nothing.
      if (controller.current === current) {
        add({
          role: "notice",
          text: current.signal.aborted ? copy.stopped : errorText(error),
        });
      }
    } finally {
      if (controller.current === current) controller.current = null;
      // A newer request owns the busy state; a superseded one must not clear it.
      if (controller.current === null) setBusy(false);
      input.current?.focus();
    }
  }

  function stop() {
    controller.current?.abort();
  }

  function restart() {
    const pending = controller.current;
    controller.current = null;
    pending?.abort();
    setBusy(false);
    setMessages([]);
    setQuestion("");
    input.current?.focus();
  }

  return (
    <div className="assistant">
      <section
        ref={panel}
        id={panelId}
        className="assistant-panel"
        aria-labelledby={titleId}
        hidden={!open}
      >
        <header className="assistant-header">
          <h2 id={titleId}>{copy.title}</h2>
          <button
            type="button"
            className="assistant-icon"
            aria-label={copy.close}
            onClick={close}
          >
            ×
          </button>
        </header>
        <p className="assistant-disclosure">{copy.disclosure}</p>
        {scope.kind === "public" && (
          <p className="assistant-privacy">{copy.privacy}</p>
        )}
        <div className="assistant-log" role="log" aria-live="polite">
          {messages.length === 0 && (
            <p className="assistant-empty">{copy.empty}</p>
          )}
          {messages.map((message) => (
            <AssistantMessage
              key={message.id}
              message={message}
              scope={scope}
            />
          ))}
          {busy && (
            <p className="assistant-thinking" role="status">
              {copy.thinking}
            </p>
          )}
        </div>
        <form className="assistant-form" onSubmit={submit}>
          <label htmlFor={`${panelId}-question`}>{copy.label}</label>
          <textarea
            ref={input}
            id={`${panelId}-question`}
            value={question}
            maxLength={limit}
            rows={2}
            placeholder={copy.placeholder}
            aria-describedby={countId}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                event.currentTarget.form?.requestSubmit();
              }
            }}
          />
          <p id={countId} className="assistant-count">
            {limit - question.length} {copy.characters}
          </p>
          <div className="assistant-actions">
            {busy ? (
              <button
                type="button"
                className="button button-outline"
                onClick={stop}
              >
                {copy.stop}
              </button>
            ) : (
              <button
                type="submit"
                className="button button-dark"
                disabled={question.trim().length < minimum}
              >
                {copy.send}
              </button>
            )}
            <button
              type="button"
              className="button button-outline"
              onClick={restart}
              disabled={messages.length === 0 && !busy}
            >
              {copy.restart}
            </button>
            <a className="assistant-contact" href={fallbackContact}>
              {copy.contact}
            </a>
          </div>
        </form>
      </section>
      {/* After the panel: it sits below the open panel, so focus order matches the layout. */}
      <button
        ref={launcher}
        type="button"
        className="assistant-launcher button button-dark"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => (open ? close() : setOpen(true))}
      >
        {copy.launcher}
      </button>
    </div>
  );
}

function Feedback({
  scope,
  answer,
}: {
  scope: AssistantScope;
  answer: AssistantAnswer;
}) {
  const [state, setState] = useState<"ask" | "sending" | "sent">("ask");
  async function give(helpful: boolean) {
    setState("sending");
    try {
      await sendFeedback(scope, answer, helpful);
    } catch (error) {
      // A lost verdict is not worth interrupting the conversation for.
      console.error(error);
    }
    setState("sent");
  }
  if (state === "sent")
    return (
      <p className="assistant-meta" role="status">
        {copy.feedbackThanks}
      </p>
    );
  return (
    <div
      className="assistant-feedback"
      role="group"
      aria-label={copy.feedbackPrompt}
    >
      <span className="assistant-meta">{copy.feedbackPrompt}</span>
      <button
        type="button"
        disabled={state === "sending"}
        onClick={() => void give(true)}
      >
        {copy.helpful}
      </button>
      <button
        type="button"
        disabled={state === "sending"}
        onClick={() => void give(false)}
      >
        {copy.notHelpful}
      </button>
    </div>
  );
}

function AssistantMessage({
  message,
  scope,
}: {
  message: Message;
  scope: AssistantScope;
}) {
  if (message.role === "user") {
    return (
      <div className="assistant-turn assistant-turn-user">
        <p className="assistant-speaker">{copy.you}</p>
        <p>{message.text}</p>
      </div>
    );
  }
  if (message.role === "notice") {
    return (
      <div className="assistant-turn assistant-turn-notice">
        <p>{message.text}</p>
        <a href={fallbackContact}>{copy.contact}</a>
      </div>
    );
  }
  const { answer } = message;
  return (
    <div className="assistant-turn assistant-turn-assistant">
      <p className="assistant-speaker">{copy.assistant}</p>
      <p>{answer.answer}</p>
      {answer.degraded && <p className="assistant-meta">{copy.degraded}</p>}
      {answer.citations.length > 0 ? (
        <>
          <p className="assistant-meta">{copy.sources}</p>
          <ul className="assistant-sources">
            {answer.citations.map((citation) => (
              <li key={citation.id}>
                <a href={citation.url}>{citation.title}</a>
              </li>
            ))}
          </ul>
        </>
      ) : (
        <p className="assistant-meta">
          {copy.noSource} <a href={answer.contact_url}>{copy.contact}</a>
        </p>
      )}
      <Feedback scope={scope} answer={answer} />
    </div>
  );
}
