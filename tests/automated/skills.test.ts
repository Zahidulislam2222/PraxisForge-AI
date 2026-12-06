import { describe, expect, it } from "vitest";
import operations from "@/data/operations.json";
import {
  promotionBlocker,
  relationshipsSchema,
  skillListSchema,
  type SkillVersion,
} from "@/lib/skills";

const SET = "a".repeat(64);

function version(overrides: Partial<SkillVersion> = {}): SkillVersion {
  return {
    id: "00000000-0000-4000-8000-000000000001",
    role: "operator",
    version: 2,
    digest: "b".repeat(64),
    body: "Operator instructions for tests.",
    parent_id: null,
    state: "evaluated",
    evaluation: {
      set: "dev",
      set_sha256: SET,
      cases: 20,
      repeats: 1,
      score: 0.9,
      run_at: "2026-12-06T00:00:00Z",
    },
    created_at: "2026-12-06T00:00:00Z",
    tested_at: "2026-12-06T00:00:00Z",
    approved_at: null,
    retired_at: null,
    ...overrides,
  };
}

const list = { evaluationSet: SET, promotionFloor: 0.8 };

describe("skill promotion explanation mirrors the server gate", () => {
  it("allows an evaluated version that is not worse than the approved one", () => {
    const approved = version({ state: "approved", version: 1 });
    expect(promotionBlocker(version(), approved, list)).toBeNull();
  });
  it("names each refusal reason", () => {
    expect(
      promotionBlocker(
        version({ state: "tested", evaluation: null }),
        undefined,
        list,
      ),
    ).toBe("state");
    expect(
      promotionBlocker(version(), undefined, { ...list, evaluationSet: null }),
    ).toBe("set");
    expect(
      promotionBlocker(
        version({ evaluation: { ...version().evaluation!, score: 0.7 } }),
        undefined,
        list,
      ),
    ).toBe("floor");
    expect(
      promotionBlocker(
        version(),
        version({ state: "approved", evaluation: null }),
        list,
      ),
    ).toBe("baseline");
    const stronger = version({
      state: "approved",
      evaluation: { ...version().evaluation!, score: 0.95 },
    });
    expect(promotionBlocker(version(), stronger, list)).toBe("regression");
    const counted = { ...list, evaluationSetCases: 20 };
    const partial = version({
      evaluation: { ...version().evaluation!, cases: 3 },
    });
    expect(promotionBlocker(partial, undefined, counted)).toBe("cases");
    const partialBaseline = version({
      state: "approved",
      version: 1,
      evaluation: { ...version().evaluation!, cases: 3 },
    });
    expect(promotionBlocker(version(), partialBaseline, counted)).toBe(
      "baseline",
    );
  });
  it("has copy for every reason, role and state", () => {
    const copy = operations.skills;
    for (const key of ["state", "set", "floor", "baseline", "regression"])
      expect(copy.blockers).toHaveProperty(key);
    expect(Object.keys(copy.roles).sort()).toEqual([
      "coordinator",
      "operator",
      "researcher",
    ]);
    expect(Object.keys(copy.states)).toHaveLength(6);
  });
});

describe("response schemas", () => {
  it("parses the skills list and rejects a malformed digest", () => {
    expect(
      skillListSchema.parse({ ...list, versions: [version()] }).versions,
    ).toHaveLength(1);
    expect(() =>
      skillListSchema.parse({
        ...list,
        versions: [version({ digest: "short" })],
      }),
    ).toThrow();
  });
  it("parses the relationships view", () => {
    const parsed = relationshipsSchema.parse({
      clients: [
        {
          name: "Harbour Bakery",
          tasks: [
            {
              id: "t1",
              status: "completed",
              createdAt: "2026-12-06T00:00:00Z",
              documentIds: ["d1"],
              commitments: [
                {
                  id: "c1",
                  description: "Robin sends the plan",
                  createdAt: "2026-12-06T00:00:00Z",
                  sourceIds: ["d1"],
                },
              ],
            },
          ],
        },
      ],
      documents: { d1: { title: "Notes", createdAt: "2026-12-06T00:00:00Z" } },
      limit: 50,
    });
    expect(parsed.clients[0].tasks[0].commitments[0].sourceIds).toEqual(["d1"]);
  });
  it("lists the two new tabs in order", () => {
    expect(operations.tabs.slice(-2)).toEqual(["Relationships", "Skills"]);
  });
});
