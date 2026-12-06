import { z } from "zod";

export const failureClasses = [
  "transient",
  "invalid_output",
  "no_evidence",
  "budget",
  "lease_exhausted",
  "dependency",
  "poison",
] as const;
const statusEnum = z.enum([
  "queued",
  "running",
  "approval",
  "completed",
  "blocked",
  "failed",
  "cancelled",
  "rejected",
]);

export const batchSummarySchema = z.object({
  id: z.uuid(),
  title: z.string(),
  item_count: z.number().int().positive(),
  created_at: z.string(),
  statuses: z.record(z.string(), z.number().int().nonnegative()),
});
export type BatchSummary = z.infer<typeof batchSummarySchema>;

export const batchDetailSchema = batchSummarySchema.extend({
  owner_id: z.uuid(),
  items: z.array(
    z.object({
      id: z.uuid(),
      position: z.number().int().nonnegative(),
      status: statusEnum,
      stage: z.string(),
      attempt: z.number().int().nonnegative(),
      failure_class: z.enum(failureClasses).nullable(),
      error: z.string().nullable(),
      next_attempt_at: z.string().nullable(),
      dead_lettered_at: z.string().nullable(),
      depends_on: z.array(z.number().int().nonnegative()),
    }),
  ),
});
export type BatchDetail = z.infer<typeof batchDetailSchema>;

export const deadLetterSchema = z.object({
  id: z.uuid(),
  status: statusEnum,
  failure_class: z.enum(failureClasses).nullable(),
  error: z.string().nullable(),
  attempt: z.number().int().nonnegative(),
  batch_id: z.uuid().nullable(),
  batch_position: z.number().int().nonnegative().nullable(),
  dead_lettered_at: z.string(),
});
export type DeadLetter = z.infer<typeof deadLetterSchema>;

export const batchCreatedSchema = z.object({
  id: z.uuid(),
  items: z.number().int().positive(),
  replayed: z.boolean().optional(),
});

/** Statuses after which an item does nothing more on its own (blocked waits for a requeue). */
const finished = ["completed", "cancelled", "rejected", "failed", "blocked"];
/** A prerequisite in one of these states blocks its dependents again on the next pass. */
const unsuccessful = ["failed", "cancelled", "rejected", "blocked"];

/** Share of items that reached a terminal outcome, as a whole percentage. */
export function batchProgress(batch: BatchSummary): number {
  const done = finished.reduce(
    (sum, status) => sum + (batch.statuses[status] ?? 0),
    0,
  );
  return Math.round(
    (100 * Math.min(done, batch.item_count)) / batch.item_count,
  );
}

/** Whether a batch still has items the cancel endpoint can stop. */
export function hasCancellable(batch: BatchDetail): boolean {
  return batch.items.some((item) =>
    ["queued", "running", "approval"].includes(item.status),
  );
}

/**
 * Requeue is useful only for a dead-lettered failure, or for a dependency-blocked item whose
 * prerequisites have not ended unsuccessfully (otherwise the worker blocks it again at once).
 */
export function canRequeue(
  item: BatchDetail["items"][number],
  items: BatchDetail["items"],
): boolean {
  if (item.status === "failed") return item.dead_lettered_at !== null;
  if (item.status !== "blocked" || item.failure_class !== "dependency")
    return false;
  return item.depends_on.every((position) => {
    const prerequisite = items.find((other) => other.position === position);
    return (
      prerequisite !== undefined && !unsuccessful.includes(prerequisite.status)
    );
  });
}

/** Bounds published by the API's /capabilities; the console never restates them. */
export type BatchLimits = {
  maxItems: number;
  minChars: number;
  maxChars: number;
  maxEvidence: number;
  maxBodyBytes: number;
  titleChars: number;
  clientChars: number;
  recipientChars: number;
};

export type BatchBuild =
  | { ok: true; body: { title: string; items: object[] } }
  | {
      ok: false;
      reason: "blank" | "empty" | "tooMany" | "length" | "evidence" | "size";
    };

/** Characters as the server counts them (code points, not UTF-16 units). */
function characters(text: string): number {
  return [...text].length;
}

/** Turns one-request-per-line text into the batch API body; mirrors the server's own checks. */
export function buildBatch(
  title: string,
  text: string,
  shared: {
    client: string;
    recipient: string;
    account: string;
    document_ids: string[];
  },
  inOrder: boolean,
  limits: BatchLimits,
): BatchBuild {
  // The browser's `required` accepts spaces; the server's minimum length does not.
  if (!title.trim() || !shared.client.trim() || !shared.recipient.trim())
    return { ok: false, reason: "blank" };
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  if (!lines.length) return { ok: false, reason: "empty" };
  if (lines.length > limits.maxItems) return { ok: false, reason: "tooMany" };
  if (
    lines.some(
      (line) =>
        characters(line) < limits.minChars ||
        characters(line) > limits.maxChars,
    )
  )
    return { ok: false, reason: "length" };
  if (
    !shared.document_ids.length ||
    shared.document_ids.length > limits.maxEvidence
  )
    return { ok: false, reason: "evidence" };
  const body = {
    title: title.trim(),
    items: lines.map((request, position) => ({
      request,
      client: shared.client.trim(),
      recipient: shared.recipient.trim(),
      account: shared.account,
      document_ids: shared.document_ids,
      depends_on: inOrder && position > 0 ? [position - 1] : [],
    })),
  };
  if (
    new TextEncoder().encode(JSON.stringify(body)).length > limits.maxBodyBytes
  )
    return { ok: false, reason: "size" };
  return { ok: true, body };
}

/** Fills {name} placeholders in maintained copy with published values. */
export function fill(
  text: string,
  values: Record<string, number | string>,
): string {
  return text.replace(/\{(\w+)\}/g, (match, name: string) =>
    name in values ? String(values[name]) : match,
  );
}
