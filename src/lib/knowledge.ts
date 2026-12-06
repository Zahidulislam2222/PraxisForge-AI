import { z } from "zod";

/** Workspace roles that may be granted read access to a document; the owner always may. */
export const documentRoles = [
  "owner",
  "operator",
  "approver",
  "auditor",
] as const;
export type DocumentRole = (typeof documentRoles)[number];
export const mediaTypes = ["text/plain", "text/markdown", "text/csv"] as const;
export type MediaType = (typeof mediaTypes)[number];

/** Published by core08 /capabilities; absent on older cores. */
export const knowledgeLimitsSchema = z.object({
  mediaTypes: z.array(z.enum(mediaTypes)).min(1),
  titleChars: z.number().int().positive(),
  sourceChars: z.number().int().positive(),
  documentMinChars: z.number().int().positive(),
  questionChars: z.tuple([
    z.number().int().positive(),
    z.number().int().positive(),
  ]),
  correctionChars: z.tuple([
    z.number().int().positive(),
    z.number().int().positive(),
  ]),
  semantic: z.boolean(),
  // Added after the first core08 build; optional so either build parses.
  listLimit: z.number().int().positive().optional(),
  answerCheck: z.boolean().optional(),
});
export type KnowledgeLimits = z.infer<typeof knowledgeLimitsSchema>;

export const citationSchema = z.object({
  document_id: z.uuid(),
  title: z.string(),
  version: z.number().int().positive(),
  ordinal: z.number().int().nonnegative(),
  start: z.number().int().nonnegative(),
  end: z.number().int().positive(),
  excerpt: z.string(),
});
export type Citation = z.infer<typeof citationSchema>;
export const assistantAnswerSchema = z.discriminatedUnion("status", [
  z.object({
    status: z.literal("answered"),
    mode: z.string(),
    citations: z.array(citationSchema),
  }),
  z.object({
    status: z.literal("insufficient_evidence"),
    citations: z.array(citationSchema).length(0),
    next_step: z.string(),
  }),
]);
export type AssistantAnswer = z.infer<typeof assistantAnswerSchema>;
export const documentSavedSchema = z.object({
  id: z.uuid(),
  version: z.number().int().positive(),
  duplicate: z.boolean().optional(),
  chunks: z.number().int().nonnegative().optional(),
});
export const documentDeletedSchema = z.object({
  status: z.literal("deleted_from_retrieval"),
  chunksRemoved: z.number().int().nonnegative(),
  // core08: every version of the title goes, and memory built from it expires.
  versionsRemoved: z.number().int().positive().optional(),
  episodesExpired: z.number().int().nonnegative().optional(),
  commitmentsRemoved: z.number().int().nonnegative().optional(),
});
export const documentTextSchema = z.object({
  id: z.uuid(),
  version: z.number().int().positive(),
  content: z.string(),
});

/**
 * Task results, approvals and memory are visible to every workspace role, so only documents every
 * role may read can be task evidence (the server refuses the rest). Older cores have no roles.
 */
export function isShared(document: { allowed_roles?: string[] }): boolean {
  return (
    !document.allowed_roles ||
    documentRoles.every((role) => document.allowed_roles?.includes(role))
  );
}

/** Where a document is in ingestion, from the chunk counts the documents list returns. */
export type IngestionState = "keywords" | "indexing" | "ready" | "legacy";
export function ingestionState(
  document: { chunks?: number; embedded?: number },
  semantic: boolean,
): IngestionState {
  // Older cores return no counts; a document stored before chunks existed has zero until backfill.
  if (document.chunks === undefined || document.chunks === 0) return "legacy";
  if (!semantic) return "keywords";
  return (document.embedded ?? 0) >= document.chunks ? "ready" : "indexing";
}

/**
 * Whether a cited document is still the current version. "stale" only when the list proves it:
 * the same title now has another version, or a complete list no longer holds the document. A
 * list cut at the server's limit cannot prove removal, so a missing document is "unknown".
 */
export type CitationState = "current" | "stale" | "unknown";
export function citationState(
  citation: Citation,
  documents: { id: string; title: string; version: number }[],
  listLimit: number | undefined,
): CitationState {
  if (
    documents.some(
      (item) =>
        item.id === citation.document_id && item.version === citation.version,
    )
  )
    return "current";
  if (documents.some((item) => item.title === citation.title)) return "stale";
  const complete = listLimit !== undefined && documents.length < listLimit;
  return complete ? "stale" : "unknown";
}

const extensions: Record<string, MediaType> = {
  txt: "text/plain",
  text: "text/plain",
  md: "text/markdown",
  markdown: "text/markdown",
  csv: "text/csv",
};

/** The extensions a person can pick, for copy such as ".txt, .md". */
export function extensionNames(allowed: readonly MediaType[]): string[] {
  return Object.entries(extensions)
    .filter(([, type]) => allowed.includes(type))
    .map(([extension]) => "." + extension);
}

/** The file picker's accept list, built from the formats the server allows. */
export function acceptList(allowed: readonly MediaType[]): string {
  return [...extensionNames(allowed), ...allowed].join(",");
}

export type FileProblem = "type" | "size" | "binary" | "read";
/**
 * Check a chosen file before reading it in the browser. The server checks again (type,
 * size, binary content and CSV shape); this only spares an upload that cannot succeed.
 */
export function checkFile(
  file: { name: string; size: number },
  allowed: readonly MediaType[],
  maxChars: number,
): { mediaType: MediaType } | { problem: FileProblem } {
  const extension = file.name.toLowerCase().split(".").pop() ?? "";
  const mediaType = extensions[extension];
  if (!mediaType || !allowed.includes(mediaType)) return { problem: "type" };
  // UTF-8 uses at most 4 bytes per character, so a larger file can never fit.
  if (file.size > maxChars * 4) return { problem: "size" };
  return { mediaType };
}

/** Text that decoded with replacement characters or NUL bytes is not a text file. */
export function looksBinary(text: string): boolean {
  return text.includes("\u0000") || text.includes("�");
}

/** Code-point length, matching the server's character limits. */
export function characters(text: string): number {
  return Array.from(text).length;
}

export function readableRoles(roles: readonly string[]): DocumentRole[] {
  return documentRoles.filter((role) => roles.includes(role));
}

/** What an episode shows: the correction when there is one; nothing new once expired. An expired
 * summary built from a deleted document has its text removed by the server (`removed`). */
export function episodeView(episode: {
  summary: string;
  corrected_summary?: string | null;
  expired_at?: string | null;
  source_deleted?: boolean;
}): { text: string; corrected: boolean; expired: boolean; removed: boolean } {
  const text = episode.corrected_summary || episode.summary;
  const expired = Boolean(episode.expired_at);
  return {
    text,
    corrected: Boolean(episode.corrected_summary),
    expired,
    // The server says why the text is gone; an older core without the flag falls back to it.
    removed: expired && !text.trim() && (episode.source_deleted ?? true),
  };
}
