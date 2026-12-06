import { z } from "zod";

/** Phase 5 action states, in the order the database allows them (migration 0007). */
export const actionStates = [
  "proposed",
  "policy_validated",
  "awaiting_approval",
  "approved",
  "executing",
  "accepted",
  "verified",
  "failed",
  "outcome_unknown",
  "referred",
  "rejected",
  "revoked",
  "expired",
] as const;
export type ActionState = (typeof actionStates)[number];

const manifestSchema = z
  .object({
    workspace_id: z.uuid(),
    proposed_by: z.uuid(),
    origin: z.enum(["person", "assistant"]),
    operation: z.string(),
    connection: z.string(),
    recipient: z.string().optional(),
    resource: z.string().optional(),
    fields: z.record(z.string(), z.string()),
    evidence: z.record(z.uuid(), z.string().regex(/^[a-f0-9]{64}$/)),
    policy: z.object({ id: z.string(), version: z.string() }),
    expires_at: z.string(),
  })
  .loose();
export type ActionManifest = z.infer<typeof manifestSchema>;

export const actionSchema = z.object({
  id: z.uuid(),
  task_id: z.uuid().nullable(),
  proposed_by: z.uuid(),
  supersedes: z.uuid().nullable(),
  operation: z.string(),
  connection: z.string(),
  manifest: manifestSchema,
  manifest_digest: z.string().regex(/^[a-f0-9]{64}$/),
  policy_id: z.string(),
  policy_version: z.string(),
  expires_at: z.string(),
  state: z.enum(actionStates),
  approved_by: z.uuid().nullable(),
  approved_at: z.string().nullable(),
  decided_by: z.uuid().nullable(),
  reason: z.string().nullable(),
  created_at: z.string(),
  state_changed_at: z.string(),
  expired: z.boolean(),
});
export type WorkspaceAction = z.infer<typeof actionSchema>;
export const actionListSchema = z.array(actionSchema);

export const actionDetailSchema = actionSchema.extend({
  previous: z
    .object({
      id: z.uuid(),
      manifest: manifestSchema,
      manifest_digest: z.string(),
      state: z.enum(actionStates),
    })
    .nullable(),
  successor: z.uuid().nullable(),
  events: z.array(
    z.object({
      from_state: z.string().nullable(),
      to_state: z.string(),
      actor: z.enum(["app", "executor"]),
      detail: z.record(z.string(), z.unknown()),
      created_at: z.string(),
    }),
  ),
});
export type ActionDetail = z.infer<typeof actionDetailSchema>;

/** Where the action goes: a message recipient or a record. */
export function destination(manifest: ActionManifest): string {
  return manifest.recipient ?? manifest.resource ?? "";
}

export type ManifestChange = { path: string; before: string; after: string };

function flatten(value: unknown, prefix: string, out: Map<string, string>) {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    for (const [key, item] of Object.entries(value)) {
      flatten(item, prefix ? `${prefix}.${key}` : key, out);
    }
  } else {
    out.set(prefix, Array.isArray(value) ? value.join(", ") : String(value));
  }
}

/** Field-by-field difference between two manifest revisions, in a stable order. Fields that
 * are always new on a revision (its expiry) are left out unless asked for. */
export function manifestChanges(
  before: ActionManifest,
  after: ActionManifest,
  ignore: readonly string[] = ["expires_at"],
): ManifestChange[] {
  const left = new Map<string, string>();
  const right = new Map<string, string>();
  flatten(before, "", left);
  flatten(after, "", right);
  const paths = [...new Set([...left.keys(), ...right.keys()])].sort();
  return paths
    .filter((path) => !ignore.includes(path))
    .filter((path) => left.get(path) !== right.get(path))
    .map((path) => ({
      path,
      before: left.get(path) ?? "",
      after: right.get(path) ?? "",
    }));
}

/** Whole minutes until expiry (0 once past), for the visible expiry line. */
export function minutesLeft(expiresAt: string, now: Date = new Date()): number {
  const left = new Date(expiresAt).getTime() - now.getTime();
  return left > 0 ? Math.ceil(left / 60000) : 0;
}

/** A readable name for one manifest path in the change table. */
export function changeLabel(
  path: string,
  fieldLabels: Record<string, string>,
  names: {
    to: string;
    evidence: string;
    policy: string;
    named: Record<string, string>;
  },
): string {
  if (path === "recipient" || path === "resource") return names.to;
  if (path.startsWith("fields.")) {
    const field = path.slice("fields.".length);
    return fieldLabels[field] ?? field;
  }
  if (path.startsWith("evidence.")) return names.evidence;
  if (path.startsWith("policy.")) return names.policy;
  return names.named[path] ?? path;
}

/** One list from several API views (newest, waiting, uncertain): each action once, newest first.
 * The views are read in parallel, so the same action can arrive in two states: the row whose state
 * changed last is kept (on a tie, the later view's). */
export function mergeViews(views: WorkspaceAction[][]): WorkspaceAction[] {
  const merged = new Map<string, WorkspaceAction>();
  for (const view of views)
    for (const row of view) {
      const seen = merged.get(row.id);
      if (!seen || row.state_changed_at >= seen.state_changed_at)
        merged.set(row.id, row);
    }
  return [...merged.values()].sort((left, right) =>
    right.created_at.localeCompare(left.created_at),
  );
}

/** Which queue an action belongs in on the console. */
export function queueOf(
  action: Pick<WorkspaceAction, "state">,
): "decide" | "running" | "uncertain" | "done" {
  if (action.state === "awaiting_approval") return "decide";
  if (action.state === "outcome_unknown" || action.state === "referred")
    return "uncertain";
  if (["approved", "executing", "accepted"].includes(action.state))
    return "running";
  return "done";
}
