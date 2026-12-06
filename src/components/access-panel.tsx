"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { z } from "zod";
import { operationsContent, settings } from "@/lib/content";
import { coreApi } from "@/lib/operations";
import { SetupQr } from "./setup-qr";

const c = operationsContent.access;
export const workspaceRoles = [
  "owner",
  "operator",
  "approver",
  "auditor",
] as const;
export type WorkspaceRole = (typeof workspaceRoles)[number];
const invitableRoles = ["operator", "approver", "auditor"] as const;

const accessSchema = z.object({
  members: z.array(
    z.object({
      user_id: z.uuid(),
      email: z.string(),
      role: z.enum(workspaceRoles),
      mfa: z.boolean(),
      added_at: z.string(),
    }),
  ),
  invitations: z.array(
    z.object({
      id: z.uuid(),
      email: z.string(),
      role: z.enum(invitableRoles),
      expires_at: z.string(),
    }),
  ),
});
type Access = z.infer<typeof accessSchema>;
const invitationSchema = z.object({
  token: z.string().min(20),
  expires_at: z.string(),
});
const mfaStatusSchema = z.object({
  enabled: z.boolean(),
  required: z.boolean(),
});
const enrolSchema = z.object({ secret: z.string(), uri: z.string() });
const recoverySchema = z.object({ recovery_codes: z.array(z.string()) });

/** The invitation link carries its token in the fragment, which browsers never send to servers. */
export function invitationLink(origin: string, token: string): string {
  return `${origin}${settings.routes.operations}#invite=${encodeURIComponent(token)}`;
}

export function AccessPanel({
  workspace,
  role,
  csrf,
  currentUser,
  onError,
  onMfaChanged,
}: {
  workspace: string;
  role: WorkspaceRole;
  csrf: string;
  currentUser: string;
  onError: (error: unknown) => void;
  /** Two-step sign-in was turned on: the console re-reads the session (other tabs depend on it). */
  onMfaChanged?: () => void;
}) {
  const [access, setAccess] = useState<Access | null>(null);
  const [link, setLink] = useState("");
  const [mfa, setMfa] = useState<z.infer<typeof mfaStatusSchema> | null>(null);
  const [enrolment, setEnrolment] = useState<z.infer<
    typeof enrolSchema
  > | null>(null);
  const [codes, setCodes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const owner = role === "owner";
  const base = `/workspaces/${workspace}`;

  const fetchState = useCallback(async () => {
    const status = mfaStatusSchema.parse(await coreApi("/mfa"));
    // An owner who must turn on two-step sign-in may not manage members yet: asking would be
    // refused (403) and hide the very control that turns it on.
    const members =
      owner && (status.enabled || !status.required)
        ? accessSchema.parse(await coreApi(base + "/members"))
        : null;
    return { status, members };
  }, [base, owner]);

  const load = useCallback(async () => {
    const next = await fetchState();
    setMfa(next.status);
    setAccess(next.members);
  }, [fetchState]);

  useEffect(() => {
    let active = true;
    fetchState()
      .then((next) => {
        if (!active) return;
        setMfa(next.status);
        setAccess(next.members);
      })
      .catch(onError);
    return () => {
      active = false;
    };
  }, [fetchState, onError]);

  async function run(work: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setNotice("");
    try {
      await work();
    } catch (error) {
      onError(error);
    } finally {
      setBusy(false);
    }
  }

  function invite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const target = event.currentTarget;
    void run(async () => {
      const created = invitationSchema.parse(
        await coreApi(base + "/invitations", {
          method: "POST",
          csrf,
          body: {
            email: String(form.get("email") ?? "")
              .trim()
              .toLowerCase(),
            role: String(form.get("role") ?? "operator"),
          },
        }),
      );
      setLink(invitationLink(window.location.origin, created.token));
      target.reset();
      await load();
    });
  }

  function changeRole(userId: string, next: string) {
    void run(async () => {
      await coreApi(`${base}/members/${userId}`, {
        method: "PATCH",
        csrf,
        body: { role: next },
      });
      setNotice(c.saved);
      await load();
    });
  }

  function remove(userId: string) {
    void run(async () => {
      await coreApi(`${base}/members/${userId}`, { method: "DELETE", csrf });
      setNotice(c.removed);
      await load();
    });
  }

  function revoke(invitationId: string) {
    void run(async () => {
      await coreApi(`${base}/invitations/${invitationId}`, {
        method: "DELETE",
        csrf,
      });
      await load();
    });
  }

  function enrol() {
    void run(async () => {
      setEnrolment(
        enrolSchema.parse(
          await coreApi("/mfa/enroll", { method: "POST", csrf, body: {} }),
        ),
      );
    });
  }

  function confirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const code = String(new FormData(event.currentTarget).get("code") ?? "");
    void run(async () => {
      const result = recoverySchema.parse(
        await coreApi("/mfa/confirm", { method: "POST", csrf, body: { code } }),
      );
      setEnrolment(null);
      setCodes(result.recovery_codes);
      await load();
      onMfaChanged?.();
    });
  }

  return (
    <section className="real-panel access-panel" aria-labelledby="access-title">
      <h2 id="access-title">{c.title}</h2>
      <p className="real-muted">{c.description}</p>
      {notice && (
        <p role="status" className="real-notice">
          {notice}
        </p>
      )}

      <h3>{c.mfaTitle}</h3>
      {mfa === null ? (
        <p>{c.loading}</p>
      ) : mfa.enabled ? (
        <p className="access-state access-state-on">{c.mfaOn}</p>
      ) : (
        <>
          <p className="access-state">
            {mfa.required ? c.mfaRequired : c.mfaOff}
          </p>
          {!enrolment && (
            <button
              type="button"
              className="button button-dark"
              onClick={enrol}
              disabled={busy}
            >
              {c.mfaStart}
            </button>
          )}
        </>
      )}
      {enrolment && (
        <form onSubmit={confirm} className="real-form">
          <p>{c.mfaInstructions}</p>
          <SetupQr uri={enrolment.uri} label={c.mfaQrLabel} />
          <p className="access-secret">
            <span>{c.mfaSecret}</span> <code>{enrolment.secret}</code>
          </p>
          <label>
            {c.mfaCode}
            <input
              name="code"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]{6}"
              maxLength={6}
              required
            />
          </label>
          <button className="button button-dark" disabled={busy}>
            {c.mfaConfirm}
          </button>
        </form>
      )}
      {codes.length > 0 && (
        <div className="access-codes" role="region" aria-label={c.codesTitle}>
          <h4>{c.codesTitle}</h4>
          <p>{c.codesNotice}</p>
          <ul>
            {codes.map((code) => (
              <li key={code}>
                <code>{code}</code>
              </li>
            ))}
          </ul>
          <button
            type="button"
            className="button button-outline"
            onClick={() => setCodes([])}
          >
            {c.codesDone}
          </button>
        </div>
      )}

      {!owner ? (
        <p className="real-muted">{c.ownerOnly}</p>
      ) : access === null ? (
        <p>{c.loading}</p>
      ) : (
        <>
          <h3>{c.membersTitle}</h3>
          <table className="access-table">
            <thead>
              <tr>
                <th scope="col">{c.email}</th>
                <th scope="col">{c.role}</th>
                <th scope="col">{c.mfaColumn}</th>
                <th scope="col">
                  <span className="sr-only">{c.actions}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {access.members.map((member) => {
                const self = member.user_id === currentUser;
                return (
                  <tr key={member.user_id}>
                    <td>{member.email}</td>
                    <td>
                      <select
                        aria-label={`${c.role}: ${member.email}`}
                        value={member.role}
                        disabled={busy || self}
                        onChange={(event) =>
                          changeRole(member.user_id, event.target.value)
                        }
                      >
                        {workspaceRoles.map((value) => (
                          <option key={value} value={value}>
                            {c.roles[value]}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>{member.mfa ? c.yes : c.no}</td>
                    <td>
                      {!self && (
                        <button
                          type="button"
                          className="button button-outline"
                          disabled={busy}
                          onClick={() => remove(member.user_id)}
                        >
                          {c.remove}
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          <h3>{c.inviteTitle}</h3>
          <form onSubmit={invite} className="real-form access-invite">
            <label>
              {c.email}
              <input name="email" type="email" required maxLength={254} />
            </label>
            <label>
              {c.role}
              <select name="role" defaultValue="operator">
                {invitableRoles.map((value) => (
                  <option key={value} value={value}>
                    {c.roles[value]}
                  </option>
                ))}
              </select>
            </label>
            <button className="button button-dark" disabled={busy}>
              {c.invite}
            </button>
          </form>
          {link && (
            <div className="access-link" role="status">
              <p>{c.linkNotice}</p>
              <code>{link}</code>
            </div>
          )}
          {access.invitations.length === 0 ? (
            <p className="real-muted">{c.noInvitations}</p>
          ) : (
            <ul className="access-invitations">
              {access.invitations.map((invitation) => (
                <li key={invitation.id}>
                  <span>
                    {invitation.email} · {c.roles[invitation.role]} ·{" "}
                    {c.expires}{" "}
                    {new Date(invitation.expires_at).toLocaleString()}
                  </span>
                  <button
                    type="button"
                    className="button button-outline"
                    disabled={busy}
                    onClick={() => revoke(invitation.id)}
                  >
                    {c.revoke}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
