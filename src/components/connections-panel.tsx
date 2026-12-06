"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { fill } from "@/lib/batches";
import {
  type AccountConnection,
  type AccountKind,
  accountKinds,
  type Connections,
  connectionsSchema,
  lastFailure,
  pairingSchema,
  returnedOutcome,
  settling,
  startSchema,
} from "@/lib/connections";
import { operationsContent, settings } from "@/lib/content";
import {
  ApiError,
  type Capabilities,
  coreApi,
  userMessage,
} from "@/lib/operations";

const t = operationsContent.accounts;
// The person who connected it, or the workspace owner, may disconnect a connection.
const DISCONNECTABLE = new Set(["pending", "active", "needs_reconnect"]);

type Pairing = { code: string; bot: string | null; minutes: number };

export function ConnectionsPanel({
  workspace,
  csrf,
  isOwner,
  canDecide,
  mfaEnabled,
  mfaRequired,
  accounts,
  active,
  onSessionExpired,
}: {
  workspace: string;
  csrf: string;
  isOwner: boolean;
  canDecide: boolean;
  mfaEnabled: boolean;
  mfaRequired: boolean;
  accounts: Capabilities["accounts"];
  /** The Connections tab is showing: read now, and keep reading while a change settles. */
  active: boolean;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [data, setData] = useState<Connections | null>(null);
  const [listState, setListState] = useState<"loading" | "ready" | "error">(
    "loading",
  );
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);
  const mounted = useRef(true);
  const request = useRef(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const base = `/workspaces/${workspace}`;
  const enabled = Boolean(accounts?.enabled);
  const mayConnect = canDecide && (!mfaRequired || mfaEnabled);

  const load = useCallback(async () => {
    const ticket = ++request.current;
    try {
      const next = connectionsSchema.parse(
        await coreApi(base + "/connections"),
      );
      if (!mounted.current || ticket !== request.current) return;
      setData(next);
      setListState("ready");
    } catch (problem) {
      if (!mounted.current || ticket !== request.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else {
        console.error(problem);
        setListState((previous) => (previous === "ready" ? previous : "error"));
      }
    }
  }, [base, onSessionExpired]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // Back from Google's consent screen: say what happened, then drop the marker from the address.
  useEffect(() => {
    const outcome = returnedOutcome(window.location.search);
    if (!outcome) return;
    const shown = window.setTimeout(() => setNotice(t.returned[outcome]), 0);
    const url = new URL(window.location.href);
    url.searchParams.delete("connection");
    window.history.replaceState(null, "", url.toString());
    return () => window.clearTimeout(shown);
  }, []);

  useEffect(() => {
    if (!active || !enabled) return;
    const first = window.setTimeout(() => void load(), 0);
    return () => window.clearTimeout(first);
  }, [active, enabled, load]);

  // A connection being redeemed or revoked settles within seconds: read again until it has.
  const waiting = Boolean(data && settling(data.connections));
  useEffect(() => {
    if (!active || !waiting) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, settings.core.pollMilliseconds);
    return () => window.clearInterval(timer);
  }, [active, waiting, load]);

  async function run(work: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await work();
    } catch (problem) {
      if (!mounted.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else setError(userMessage(problem));
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  function connect(kind: AccountKind) {
    void run(async () => {
      const started = startSchema.parse(
        await coreApi(base + "/connections", {
          method: "POST",
          csrf,
          body: { kind },
        }),
      );
      setNotice(t.opening);
      // Google's consent screen; it returns to /operations/?connection=...
      window.location.assign(started.url);
    });
  }

  function disconnect(item: AccountConnection) {
    void run(async () => {
      await coreApi(`${base}/connections/${item.id}/disconnect`, {
        method: "POST",
        csrf,
        body: {},
      });
      setConfirming(null);
      setNotice(t.disconnecting);
      await load();
      window.requestAnimationFrame(() => heading.current?.focus());
    });
  }

  function pair() {
    void run(async () => {
      const made = pairingSchema.parse(
        await coreApi(base + "/telegram/pairing", {
          method: "POST",
          csrf,
          body: {},
        }),
      );
      setPairing({
        code: made.code,
        bot: made.bot,
        minutes: made.expiresInMinutes,
      });
    });
  }

  function unpair(id: string) {
    void run(async () => {
      await coreApi(`${base}/telegram/chats/${id}`, { method: "DELETE", csrf });
      setNotice(t.unpaired);
      await load();
    });
  }

  function row(item: AccountConnection) {
    const removable = DISCONNECTABLE.has(item.status) && (item.mine || isOwner);
    const label =
      item.account ?? fill(t.connectedBy, { email: item.ownerEmail });
    return (
      <li key={item.id} className="real-connection">
        <strong>{t.statuses[item.status]}</strong>
        <span>
          {item.account && <>{item.account} · </>}
          {fill(t.connectedBy, { email: item.ownerEmail })}
          {item.healthCheckedAt && (
            <>
              {" · "}
              {fill(t.checked, {
                time: new Date(item.healthCheckedAt).toLocaleString(),
              })}
            </>
          )}
        </span>
        {item.lastError && <span className="real-error">{item.lastError}</span>}
        {removable &&
          (confirming === item.id ? (
            <span
              className="real-notice"
              role="group"
              aria-label={t.disconnect}
            >
              <span>{fill(t.disconnectConfirm, { account: label })}</span>
              <button
                type="button"
                className="button button-dark"
                disabled={busy}
                onClick={() => disconnect(item)}
              >
                {t.disconnectYes}
              </button>
              <button
                type="button"
                className="real-text-button"
                onClick={() => setConfirming(null)}
              >
                {t.keep}
              </button>
            </span>
          ) : (
            <button
              type="button"
              className="real-text-button"
              onClick={() => setConfirming(item.id)}
            >
              {t.disconnect}
            </button>
          ))}
      </li>
    );
  }

  return (
    <section className="real-card" aria-labelledby="accounts-title">
      <h2 id="accounts-title" ref={heading} tabIndex={-1}>
        {t.title}
      </h2>
      {!enabled || !accounts ? (
        <p className="real-muted">{t.unavailable}</p>
      ) : (
        <>
          <p>{t.intro}</p>
          {notice && (
            <p role="status" className="real-notice">
              {notice}
            </p>
          )}
          {error && (
            <p role="alert" className="real-error">
              {error}
            </p>
          )}
          {listState === "loading" && !data ? (
            <p className="real-muted">{t.loading}</p>
          ) : listState === "error" && !data ? (
            <p className="real-error">{t.loadError}</p>
          ) : data ? (
            <>
              {accountKinds.map((kind) => {
                const info = accounts.kinds[kind];
                if (!info) return null;
                const rows = data.connections.filter(
                  (item) => item.kind === kind && item.status !== "failed",
                );
                const own = rows.find((item) => item.mine);
                const failure = lastFailure(kind, data.connections);
                const needsReconnect = own?.status === "needs_reconnect";
                const canStart = mayConnect && (!own || needsReconnect);
                return (
                  <div key={kind} className="account-kind">
                    <h3>{info.label}</h3>
                    {rows.length ? (
                      <ul className="account-list">{rows.map(row)}</ul>
                    ) : (
                      <p className="real-muted">{t.none}</p>
                    )}
                    {failure && (
                      <p className="real-error">
                        {fill(t.lastFailed, {
                          reason: failure.lastError ?? "",
                        })}
                      </p>
                    )}
                    <details>
                      <summary>{t.permissions}</summary>
                      <ul>
                        {info.scopes.map((scope) => (
                          <li key={scope}>
                            <code>{scope}</code>
                          </li>
                        ))}
                      </ul>
                      <p className="real-small">{t.limits}</p>
                      <ul>
                        {info.limits.map((limit) => (
                          <li key={limit}>{limit}</li>
                        ))}
                      </ul>
                    </details>
                    {canStart ? (
                      <button
                        type="button"
                        className="button button-dark"
                        disabled={busy}
                        onClick={() => connect(kind)}
                      >
                        {fill(needsReconnect ? t.reconnect : t.connect, {
                          label: info.label,
                        })}
                      </button>
                    ) : (
                      !mayConnect && (
                        <p className="real-small">{t.needsDecide}</p>
                      )
                    )}
                  </div>
                );
              })}
              <p className="real-small">
                {fill(t.inbound, {
                  total: data.inbound.total,
                  waiting: data.inbound.waiting,
                })}
              </p>
              <h3>{t.telegramTitle}</h3>
              <p>{t.telegramIntro}</p>
              {data.telegram.bot ? (
                <>
                  {mayConnect && (
                    <button
                      type="button"
                      className="button"
                      disabled={busy}
                      onClick={pair}
                    >
                      {t.pair}
                    </button>
                  )}
                  {pairing && (
                    <p role="status" className="real-notice">
                      {fill(t.pairInstructions, {
                        code: pairing.code,
                        bot: pairing.bot ?? data.telegram.bot,
                        minutes: pairing.minutes,
                      })}
                    </p>
                  )}
                  <h4>{t.pairedChats}</h4>
                  {data.telegram.chats.length ? (
                    <ul className="account-list">
                      {data.telegram.chats.map((chat) => (
                        <li key={chat.id} className="real-connection">
                          <span>
                            {fill(t.pairedBy, {
                              email: chat.email,
                              time: new Date(chat.pairedAt).toLocaleString(),
                            })}
                          </span>
                          {(chat.mine || isOwner) && (
                            <button
                              type="button"
                              className="real-text-button"
                              disabled={busy}
                              onClick={() => unpair(chat.id)}
                            >
                              {t.unpair}
                            </button>
                          )}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="real-muted">{t.noChats}</p>
                  )}
                </>
              ) : (
                <p className="real-muted">{t.telegramUnavailable}</p>
              )}
            </>
          ) : null}
        </>
      )}
    </section>
  );
}
