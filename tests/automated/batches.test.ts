import { describe, expect, it } from "vitest";
import {
  type BatchDetail,
  batchDetailSchema,
  batchProgress,
  buildBatch,
  canRequeue,
  deadLetterSchema,
  fill,
  hasCancellable,
} from "../../src/lib/batches";
import { operationsContent } from "../../src/lib/content";

const shared = {
  client: " Synthetic project ",
  recipient: "reviewer@example.test",
  account: "internal-drafts",
  document_ids: ["22222222-2222-4222-8222-222222222222"],
};
const limits = {
  maxItems: 3,
  minChars: 10,
  maxChars: 60,
  maxEvidence: 2,
  maxBodyBytes: 4000,
  titleChars: 160,
  clientChars: 120,
  recipientChars: 254,
};

describe("buildBatch", () => {
  it("turns non-empty lines into items with shared fields", () => {
    const built = buildBatch(
      " Weekly ",
      "Prepare the first follow-up\n\n  Prepare the second follow-up  \n",
      shared,
      false,
      limits,
    );
    const item = (request: string) => ({
      request,
      client: "Synthetic project",
      recipient: shared.recipient,
      account: "internal-drafts",
      document_ids: shared.document_ids,
      depends_on: [],
    });
    expect(built).toEqual({
      ok: true,
      body: {
        title: "Weekly",
        items: [
          item("Prepare the first follow-up"),
          item("Prepare the second follow-up"),
        ],
      },
    });
  });

  it("chains items only backwards when run in order", () => {
    const built = buildBatch(
      "t",
      "Request number one\nRequest number two\nRequest number three",
      shared,
      true,
      limits,
    );
    if (!built.ok) throw new Error("expected a batch");
    expect(
      built.body.items.map(
        (item) => (item as { depends_on: number[] }).depends_on,
      ),
    ).toEqual([[], [0], [1]]);
  });

  it("refuses empty, oversized and out-of-bounds input before any request", () => {
    expect(buildBatch("t", " \n ", shared, false, limits)).toEqual({
      ok: false,
      reason: "empty",
    });
    expect(
      buildBatch(
        "t",
        "Request number one\nRequest number two\nRequest number three\nRequest number four",
        shared,
        false,
        limits,
      ),
    ).toEqual({ ok: false, reason: "tooMany" });
    expect(buildBatch("t", "short", shared, false, limits)).toEqual({
      ok: false,
      reason: "length",
    });
    expect(buildBatch("t", "x".repeat(61), shared, false, limits)).toEqual({
      ok: false,
      reason: "length",
    });
  });

  it("refuses a blank name or client that the browser's required check lets through", () => {
    const request = "Prepare the first follow-up";
    expect(buildBatch("   ", request, shared, false, limits)).toEqual({
      ok: false,
      reason: "blank",
    });
    expect(
      buildBatch("t", request, { ...shared, client: "  " }, false, limits),
    ).toEqual({ ok: false, reason: "blank" });
    expect(
      buildBatch("t", request, { ...shared, recipient: " " }, false, limits),
    ).toEqual({ ok: false, reason: "blank" });
  });

  it("counts characters as the server does (code points, not UTF-16 units)", () => {
    const emoji = String.fromCodePoint(0x1f600);
    // Five emoji are ten UTF-16 units but five characters: below the minimum of ten.
    expect(buildBatch("t", emoji.repeat(5), shared, false, limits)).toEqual({
      ok: false,
      reason: "length",
    });
    // Sixty emoji are 120 UTF-16 units but sixty characters: within the maximum.
    expect(buildBatch("t", emoji.repeat(60), shared, false, limits).ok).toBe(
      true,
    );
  });

  it("refuses evidence selections and bodies the server would reject", () => {
    const request = "Prepare the first follow-up";
    for (const document_ids of [[], ["a", "b", "c"]]) {
      expect(
        buildBatch("t", request, { ...shared, document_ids }, false, limits),
      ).toEqual({ ok: false, reason: "evidence" });
    }
    expect(
      buildBatch("t", request, shared, false, { ...limits, maxBodyBytes: 100 }),
    ).toEqual({ ok: false, reason: "size" });
  });
});

describe("batch display", () => {
  it("counts every terminal outcome toward progress and caps at 100", () => {
    const base = {
      id: "11111111-1111-4111-8111-111111111111",
      title: "t",
      item_count: 4,
      created_at: "2026-12-05T00:00:00Z",
    };
    expect(batchProgress({ ...base, statuses: { queued: 4 } })).toBe(0);
    expect(
      batchProgress({
        ...base,
        statuses: { completed: 1, failed: 1, running: 2 },
      }),
    ).toBe(50);
    expect(batchProgress({ ...base, statuses: { completed: 9 } })).toBe(100);
    // A blocked item does nothing more on its own, so the batch can reach 100%.
    expect(
      batchProgress({ ...base, statuses: { completed: 3, blocked: 1 } }),
    ).toBe(100);
  });

  it("parses the server's batch detail and dead-letter shapes", () => {
    const item = {
      id: "33333333-3333-4333-8333-333333333333",
      position: 1,
      status: "blocked",
      stage: "blocked",
      attempt: 0,
      failure_class: "dependency",
      error: null,
      next_attempt_at: null,
      dead_lettered_at: null,
      depends_on: [0],
      updated_at: "x",
    };
    const detail = batchDetailSchema.parse({
      id: item.id,
      title: "t",
      item_count: 2,
      created_at: "x",
      owner_id: item.id,
      statuses: { blocked: 1 },
      items: [item],
    });
    expect(detail.items[0].failure_class).toBe("dependency");
    expect(detail.owner_id).toBe(item.id);
    expect(() =>
      deadLetterSchema.parse({
        ...item,
        failure_class: "unknown",
        batch_id: null,
        batch_position: null,
        dead_lettered_at: "x",
      }),
    ).toThrow();
  });

  it("has a readable label for every failure class the backend can report", () => {
    const labels = operationsContent.batches.failureClasses as Record<
      string,
      string
    >;
    for (const name of [
      "transient",
      "invalid_output",
      "no_evidence",
      "budget",
      "lease_exhausted",
      "dependency",
      "poison",
    ]) {
      expect(labels[name]?.length).toBeGreaterThan(5);
    }
    expect(operationsContent.tabs).toContain("Batches");
  });
});

describe("batch actions", () => {
  type Item = BatchDetail["items"][number];
  const row = (
    position: number,
    status: Item["status"],
    extra: Partial<Item> = {},
  ): Item => ({
    id: `00000000-0000-4000-8000-00000000000${position}`,
    position,
    status,
    stage: status,
    attempt: 0,
    failure_class: null,
    error: null,
    next_attempt_at: null,
    dead_lettered_at: null,
    depends_on: [],
    ...extra,
  });

  it("offers requeue only where the worker would actually run the item", () => {
    const blocked = (on: number) =>
      row(2, "blocked", { failure_class: "dependency", depends_on: [on] });
    const items = [row(0, "failed"), row(1, "completed")];
    expect(canRequeue(blocked(0), items)).toBe(false);
    expect(canRequeue(blocked(1), items)).toBe(true);
    expect(canRequeue(row(0, "failed"), items)).toBe(false);
    expect(canRequeue(row(0, "failed", { dead_lettered_at: "x" }), items)).toBe(
      true,
    );
    expect(canRequeue(row(0, "blocked"), items)).toBe(false);
  });

  it("offers cancel only while something can still be stopped", () => {
    const detail = (items: Item[]): BatchDetail => ({
      id: "11111111-1111-4111-8111-111111111111",
      title: "t",
      item_count: items.length,
      created_at: "x",
      owner_id: "11111111-1111-4111-8111-111111111111",
      statuses: {},
      items,
    });
    expect(
      hasCancellable(detail([row(0, "completed"), row(1, "failed")])),
    ).toBe(false);
    expect(
      hasCancellable(detail([row(0, "completed"), row(1, "approval")])),
    ).toBe(true);
  });

  it("fills published limits into maintained copy", () => {
    expect(
      fill(operationsContent.batches.lineLength, { min: 10, chars: 4000 }),
    ).toBe("Each request needs between 10 and 4000 characters.");
    expect(fill("{unknown} stays", {})).toBe("{unknown} stays");
  });
});
