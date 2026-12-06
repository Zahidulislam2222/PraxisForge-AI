import { z } from "zod";
import { operationsContent, settings } from "./content";
import { knowledgeLimitsSchema } from "./knowledge";

export const sessionSchema = z.object({
  email: z.string(),
  user_id: z.uuid(),
  csrf: z.string(),
  mfa_enabled: z.boolean(),
  is_admin: z.boolean(),
  workspaces: z.array(
    z.object({
      id: z.uuid(),
      name: z.string(),
      role: z.enum(["owner", "operator", "approver", "auditor"]),
    }),
  ),
});
export const loginResultSchema = z.object({
  status: z.enum(["signed_in", "mfa_required"]),
});
export type OwnerSession = z.infer<typeof sessionSchema>;
export const documentSchema = z.object({
  id: z.uuid(),
  title: z.string(),
  source: z.string(),
  version: z.number(),
  content_hash: z.string(),
  // core07 lists the text; core08 lists metadata only and serves text per document.
  content: z.string().optional(),
  created_at: z.string(),
  // Added in core08 (Phase 4); optional so the console keeps working against core07.
  media_type: z.string().optional(),
  allowed_roles: z.array(z.string()).optional(),
  chunks: z.number().int().nonnegative().optional(),
  embedded: z.number().int().nonnegative().optional(),
});
export type KnowledgeDocument = z.infer<typeof documentSchema>;
const requestSchema = z.object({
  request: z.string(),
  client: z.string(),
  recipient: z.string(),
  account: z.string(),
  document_ids: z.array(z.string()),
});
export const taskSchema = z.object({
  id: z.uuid(),
  // The requester: only they or a workspace owner may cancel (the server enforces the same rule).
  owner_id: z.uuid().optional(),
  status: z.enum([
    "queued",
    "running",
    "approval",
    "completed",
    "blocked",
    "failed",
    "cancelled",
    "rejected",
  ]),
  stage: z.string(),
  attempt: z.number(),
  request: requestSchema,
  error: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
});
export type RealTask = z.infer<typeof taskSchema>;
const actionSchema = z.object({
  workspace_id: z.uuid(),
  actor_id: z.uuid(),
  task_id: z.uuid(),
  expires_at: z.iso.datetime({ offset: true }),
  subject: z.string(),
  body: z.string(),
  recipient: z.string(),
  account: z.string(),
  operation: z.string(),
  commitments: z.array(z.string()),
  source_ids: z.array(z.uuid()),
  source_hashes: z.record(z.uuid(), z.string().regex(/^[a-f0-9]{64}$/)),
});
export const detailSchema = taskSchema.extend({
  result: z
    .object({ summary: z.string(), source_ids: z.array(z.string()) })
    .nullable(),
  approval: z
    .object({
      payload: actionSchema,
      payload_hash: z.string(),
      expires_at: z.string(),
      decision: z.string().nullable(),
    })
    .nullable(),
  receipt: z
    .object({
      id: z.string(),
      verification: z.string(),
      artifact: actionSchema,
    })
    .nullable(),
  events: z.array(
    z.object({
      kind: z.string(),
      detail: z.record(z.string(), z.unknown()),
      created_at: z.string(),
    }),
  ),
});
export type TaskDetail = z.infer<typeof detailSchema>;
export const capabilitiesSchema = z.object({
  engine: z.string(),
  revision: z.string(),
  model: z.string(),
  local_only: z.boolean(),
  // Null when a hosted test profile is active (no local model to probe).
  model_available: z.boolean().nullable(),
  limits: z.object({
    requestChars: z.number().int().positive(),
    documentChars: z.number().int().positive(),
    // Added in core07; optional so the console keeps working against core06.
    batchItems: z.number().int().positive().optional(),
    bodyBytes: z.number().int().positive().optional(),
    requestMinChars: z.number().int().positive().optional(),
    evidenceItems: z.number().int().positive().optional(),
    titleChars: z.number().int().positive().optional(),
    clientChars: z.number().int().positive().optional(),
    recipientChars: z.number().int().positive().optional(),
    // Added in core10 (Phase 7).
    recipientMinChars: z.number().int().positive().optional(),
    scheduleNameChars: z.number().int().positive().optional(),
    scheduleMinIntervalMinutes: z.number().int().positive().optional(),
    scheduleMaxIntervalMinutes: z.number().int().positive().optional(),
    timezoneChars: z.number().int().positive().optional(),
  }),
  knowledge: knowledgeLimitsSchema.optional(),
  // Added in core08 (Phase 5); absent on older cores, which have no external actions.
  actions: z
    .record(
      z.string(),
      z.object({
        connections: z.array(z.string()).min(1),
        target: z.enum(["recipient", "resource"]),
        targetPattern: z.string(),
        fields: z.record(
          z.string(),
          z.tuple([z.number().int(), z.number().int()]),
        ),
        evidence: z.tuple([z.number().int(), z.number().int()]),
        approvalMinutes: z.number().int().positive(),
      }),
    )
    .optional(),
  // Added in core08: deciding external actions needs two-step sign-in.
  actionsRequireMfa: z.boolean().optional(),
  actionLimits: z
    .object({
      targetChars: z.number().int().positive(),
      reasonChars: z.number().int().positive(),
      resolveReasonMinChars: z.number().int().nonnegative(),
      draftOperation: z.string(),
      listLimit: z.number().int().positive(),
    })
    .optional(),
  roles: z.array(z.string()),
  connectors: z.record(z.string(), z.string()),
  // Added in core09 (Phase 6): account connections; absent on older cores.
  accounts: z
    .object({
      enabled: z.boolean(),
      kinds: z.record(
        z.string(),
        z.object({
          label: z.string(),
          scopes: z.array(z.string()),
          read: z.array(z.string()),
          write: z.array(z.string()),
          limits: z.array(z.string()),
        }),
      ),
      allowedRecipients: z.array(z.string()),
      driveTarget: z.string().nullable(),
      telegramBot: z.string().nullable(),
    })
    .optional(),
});
export type Capabilities = z.infer<typeof capabilitiesSchema>;
export const memorySchema = z.object({
  episodes: z.array(
    z.object({
      id: z.string(),
      summary: z.string(),
      task_id: z.string(),
      created_at: z.string(),
      // Added in core08: owner/operator corrections and expiry.
      corrected_summary: z.string().nullable().optional(),
      // Added in core08: the summary was erased because a source document was deleted.
      source_deleted: z.boolean().optional(),
      corrected_at: z.string().nullable().optional(),
      expired_at: z.string().nullable().optional(),
    }),
  ),
  commitments: z.array(
    z.object({
      id: z.string(),
      description: z.string(),
      task_id: z.string(),
      created_at: z.string(),
    }),
  ),
});
export type WorkspaceMemory = z.infer<typeof memorySchema>;
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
/** Text shown to a person for a failed request: the API's own message, otherwise the maintained
 * generic copy. Schema and network errors are technical: logged, never shown. */
export function userMessage(problem: unknown): string {
  if (problem instanceof ApiError) return problem.message;
  console.error(problem);
  return operationsContent.genericError;
}

export async function coreApi(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    csrf?: string;
    idempotencyKey?: string;
    signal?: AbortSignal;
  } = {},
): Promise<unknown> {
  const method = options.method ?? "GET";
  // The API accepts state-changing requests only as JSON with a length (413/415 otherwise),
  // so a command without fields (cancel, requeue, expire) still sends an empty object.
  const body =
    options.body === undefined && ["POST", "PUT", "PATCH"].includes(method)
      ? {}
      : options.body;
  const response = await fetch(settings.core.apiPrefix + path, {
    method,
    credentials: "same-origin",
    cache: "no-store",
    ...(options.signal ? { signal: options.signal } : {}),
    headers: {
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...(options.csrf ? { "X-CSRF-Token": options.csrf } : {}),
      ...(options.idempotencyKey
        ? { "Idempotency-Key": options.idempotencyKey }
        : {}),
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) {
    let message = operationsContent.genericError;
    try {
      const error = await response.json();
      if (typeof error.detail === "string") message = error.detail;
    } catch {
      message = operationsContent.genericError;
    }
    throw new ApiError(response.status, message);
  }
  return response.json();
}
