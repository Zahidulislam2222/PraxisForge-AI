import { z } from "zod";
import contract from "../../backend/data/assistant-contract.json";
import { coreApi } from "./operations";

// Internal links only: a citation can never become an external or script URL.
const internalPath = z.string().regex(/^\/(?:[a-z0-9-]+\/)*$/);

export const assistantAnswerSchema = z.object({
  answer: z.string(),
  citations: z.array(
    z.object({ id: z.string(), title: z.string(), url: internalPath }),
  ),
  grounded: z.boolean(),
  mode: z.enum(["retrieval", "model"]),
  degraded: z.string().optional(),
  disclosure: z.string(),
  contact_url: internalPath,
  knowledge_version: z.string(),
});
export type AssistantAnswer = z.infer<typeof assistantAnswerSchema>;

export type Turn = { role: "user" | "assistant"; text: string };

export type AssistantScope =
  { kind: "public" } | { kind: "workspace"; workspaceId: string; csrf: string };

/** Last turns sent as context, each bounded to the server's accepted size. */
export const assistantContract = contract;
export function historyFor(turns: Turn[]): Turn[] {
  const { historyTurns, turnChars } = contract;
  // slice(-0) would keep everything, so zero turns is handled explicitly.
  if (historyTurns === 0) return [];
  return turns
    .slice(-historyTurns)
    .map((turn) => ({ role: turn.role, text: turn.text.slice(0, turnChars) }));
}

export async function askAssistant(
  scope: AssistantScope,
  question: string,
  turns: Turn[],
  signal: AbortSignal,
): Promise<AssistantAnswer> {
  const path =
    scope.kind === "public"
      ? "/assistant/ask"
      : `/workspaces/${scope.workspaceId}/assistant/ask`;
  const body = { question, history: historyFor(turns) };
  const raw = await coreApi(path, {
    method: "POST",
    body,
    signal,
    ...(scope.kind === "workspace" ? { csrf: scope.csrf } : {}),
  });
  return assistantAnswerSchema.parse(raw);
}

/** Phase 7 (D12): a yes/no verdict on one answer. Never the question or any free text. */
export async function sendFeedback(
  scope: AssistantScope,
  answer: Pick<AssistantAnswer, "knowledge_version" | "grounded">,
  helpful: boolean,
): Promise<void> {
  const path =
    scope.kind === "public"
      ? "/assistant/feedback"
      : `/workspaces/${scope.workspaceId}/assistant/feedback`;
  await coreApi(path, {
    method: "POST",
    body: {
      knowledge_version: answer.knowledge_version,
      helpful,
      grounded: answer.grounded,
    },
    ...(scope.kind === "workspace" ? { csrf: scope.csrf } : {}),
  });
}
