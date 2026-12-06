import { z } from "zod";

/** Phase 6 account connections (GET /workspaces/{id}/connections). Never carries a token. */
export const connectionStatuses = [
  "pending",
  "active",
  "needs_reconnect",
  "disconnect_requested",
  "disconnected",
  "failed",
] as const;
export type ConnectionStatus = (typeof connectionStatuses)[number];

export const accountKinds = ["gmail", "drive"] as const;
export type AccountKind = (typeof accountKinds)[number];

const connectionSchema = z.object({
  id: z.string(),
  kind: z.enum(accountKinds),
  account: z.string().nullable(),
  status: z.enum(connectionStatuses),
  lastError: z.string().nullable(),
  healthCheckedAt: z.string().nullable(),
  createdAt: z.string(),
  ownerEmail: z.string(),
  mine: z.boolean(),
});
export type AccountConnection = z.infer<typeof connectionSchema>;

export const connectionsSchema = z.object({
  enabled: z.boolean(),
  connections: z.array(connectionSchema),
  telegram: z.object({
    bot: z.string().nullable(),
    chats: z.array(
      z.object({
        id: z.string(),
        pairedAt: z.string(),
        email: z.string(),
        mine: z.boolean(),
      }),
    ),
  }),
  inbound: z.object({
    waiting: z.number().int().nonnegative(),
    total: z.number().int().nonnegative(),
    last: z.string().nullable(),
  }),
  /** Owner-controlled Gmail recipients: sent only to members who may propose or decide. */
  allowedRecipients: z.array(z.string()).default([]),
});
export type Connections = z.infer<typeof connectionsSchema>;

export const startSchema = z.object({
  id: z.string(),
  url: z.string().url(),
  expiresInMinutes: z.number().int().positive(),
});

export const pairingSchema = z.object({
  code: z.string().regex(/^[A-Z0-9]{8}$/),
  bot: z.string().nullable(),
  expiresInMinutes: z.number().int().positive(),
});

/** The account kind an operation's policy needs, or null for a fixed (simulator) connection. */
export function accountKindOf(
  connections: readonly string[],
): AccountKind | null {
  const found = connections.find((name): name is AccountKind =>
    (accountKinds as readonly string[]).includes(name),
  );
  return found ?? null;
}

/** The connection a proposal goes through: the person's own active one first, then any active
 * one in the workspace (the server decides whether this person may use it). */
export function connectionFor(
  kind: AccountKind,
  list: readonly AccountConnection[],
): AccountConnection | null {
  const active = list.filter(
    (item) => item.kind === kind && item.status === "active",
  );
  return active.find((item) => item.mine) ?? active[0] ?? null;
}

/** The person's newest attempt for an account kind, when that attempt failed: its reason is
 * shown on the card (a refused consent would otherwise just read "Not connected"). */
export function lastFailure(
  kind: AccountKind,
  list: readonly AccountConnection[],
): AccountConnection | null {
  const mine = list
    .filter((item) => item.kind === kind && item.mine)
    .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));
  const newest = mine[0];
  return newest && newest.status === "failed" && newest.lastError
    ? newest
    : null;
}

/** Statuses the executor is still working on: the panel keeps reading until they settle. */
export function settling(list: readonly AccountConnection[]): boolean {
  return list.some(
    (item) =>
      item.status === "pending" || item.status === "disconnect_requested",
  );
}

/** The console's return note after Google's redirect (?connection=...), or null. */
export function returnedOutcome(
  search: string,
): "pending" | "declined" | "invalid" | null {
  const value = new URLSearchParams(search).get("connection");
  return value === "pending" || value === "declined" || value === "invalid"
    ? value
    : null;
}
