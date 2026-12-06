import { z } from "zod";

/** Phase 9: versioned workflow-role prompts (GET /skills) and the relationships view. */
export const skillRoles = ["coordinator", "researcher", "operator"] as const;
export type SkillRole = (typeof skillRoles)[number];
export const skillStates = [
  "candidate",
  "tested",
  "evaluated",
  "approved",
  "rejected",
  "retired",
] as const;
export type SkillState = (typeof skillStates)[number];

const evaluationSchema = z.object({
  set: z.string(),
  set_sha256: z.string(),
  cases: z.number().int(),
  repeats: z.number().int(),
  score: z.number(),
  run_at: z.string(),
});

export const skillVersionSchema = z.object({
  id: z.string(),
  role: z.enum(skillRoles),
  version: z.number().int().positive(),
  digest: z.string().regex(/^[a-f0-9]{64}$/),
  body: z.string(),
  parent_id: z.string().nullable(),
  state: z.enum(skillStates),
  evaluation: evaluationSchema.nullable(),
  created_at: z.string(),
  tested_at: z.string().nullable(),
  approved_at: z.string().nullable(),
  retired_at: z.string().nullable(),
});
export type SkillVersion = z.infer<typeof skillVersionSchema>;

export const skillListSchema = z.object({
  evaluationSet: z.string().nullable(),
  // Added in core10: an evaluation counts only when it ran every case of the set.
  evaluationSetCases: z.number().int().nonnegative().optional(),
  promotionFloor: z.number(),
  versions: z.array(skillVersionSchema),
});
export type SkillList = z.infer<typeof skillListSchema>;

export const createdSkillSchema = z.object({
  id: z.string(),
  state: z.enum(skillStates),
  contract_failures: z.array(z.string()),
});

/** Why the server would refuse promotion, shown before the request so the button explains itself. */
export function promotionBlocker(
  version: SkillVersion,
  approved: SkillVersion | undefined,
  list: Pick<SkillList, "evaluationSet" | "promotionFloor"> &
    Partial<Pick<SkillList, "evaluationSetCases">>,
): "state" | "set" | "cases" | "floor" | "baseline" | "regression" | null {
  if (version.state !== "evaluated" || !version.evaluation) return "state";
  if (
    !list.evaluationSet ||
    version.evaluation.set_sha256 !== list.evaluationSet
  )
    return "set";
  const full = (cases: number) =>
    list.evaluationSetCases === undefined || cases === list.evaluationSetCases;
  if (!full(version.evaluation.cases)) return "cases";
  if (version.evaluation.score < list.promotionFloor) return "floor";
  if (approved) {
    if (
      !approved.evaluation ||
      approved.evaluation.set_sha256 !== version.evaluation.set_sha256 ||
      !full(approved.evaluation.cases)
    )
      return "baseline";
    if (version.evaluation.score < approved.evaluation.score)
      return "regression";
  }
  return null;
}

export const shortDigest = (digest: string) => digest.slice(0, 12);

const commitmentSchema = z.object({
  id: z.string(),
  description: z.string(),
  createdAt: z.string(),
  sourceIds: z.array(z.string()),
});

export const relationshipsSchema = z.object({
  clients: z.array(
    z.object({
      name: z.string(),
      tasks: z.array(
        z.object({
          id: z.string(),
          status: z.string(),
          createdAt: z.string(),
          documentIds: z.array(z.string()),
          commitments: z.array(commitmentSchema),
        }),
      ),
    }),
  ),
  documents: z.record(
    z.string(),
    z.object({ title: z.string(), createdAt: z.string() }),
  ),
  limit: z.number().int(),
});
export type Relationships = z.infer<typeof relationshipsSchema>;
