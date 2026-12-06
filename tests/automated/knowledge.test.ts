import { describe, expect, it } from "vitest";
import { operationsContent } from "../../src/lib/content";
import {
  assistantAnswerSchema,
  characters,
  checkFile,
  acceptList,
  citationState,
  extensionNames,
  documentDeletedSchema,
  documentTextSchema,
  episodeView,
  ingestionState,
  isShared,
  knowledgeLimitsSchema,
  looksBinary,
  readableRoles,
} from "../../src/lib/knowledge";
import {
  capabilitiesSchema,
  documentSchema,
  memorySchema,
} from "../../src/lib/operations";

const documentId = "11111111-1111-4111-8111-111111111111";
const citation = {
  document_id: documentId,
  title: "Billing policy",
  version: 2,
  ordinal: 0,
  start: 0,
  end: 40,
  excerpt: "Invoices are issued on the first working day.",
};

describe("ingestion state", () => {
  it("reports legacy, keyword-only, indexing and ready documents", () => {
    expect(ingestionState({}, true)).toBe("legacy");
    expect(ingestionState({ chunks: 0, embedded: 0 }, true)).toBe("legacy");
    expect(ingestionState({ chunks: 3, embedded: 0 }, false)).toBe("keywords");
    expect(ingestionState({ chunks: 3, embedded: 1 }, true)).toBe("indexing");
    expect(ingestionState({ chunks: 3, embedded: 3 }, true)).toBe("ready");
  });
});

describe("citations", () => {
  const current = [{ id: documentId, title: "Billing policy", version: 2 }];
  it("is current while the cited version is still active", () => {
    expect(citationState(citation, current, 100)).toBe("current");
  });
  it("is stale after a new version, or when a complete list no longer holds it", () => {
    expect(
      citationState(
        citation,
        [
          {
            id: "22222222-2222-4222-8222-222222222222",
            title: "Billing policy",
            version: 3,
          },
        ],
        100,
      ),
    ).toBe("stale");
    expect(citationState(citation, [], 100)).toBe("stale");
  });
  it("is unknown when the list was cut at the server's limit", () => {
    const full = Array.from({ length: 3 }, (_, index) => ({
      id: `3333333${index}-3333-4333-8333-333333333333`,
      title: `Other ${index}`,
      version: 1,
    }));
    expect(citationState(citation, full, 3)).toBe("unknown");
    expect(citationState(citation, full, undefined)).toBe("unknown");
  });
  it("parses answered and insufficient-evidence replies, and rejects citations on a refusal", () => {
    expect(
      assistantAnswerSchema.parse({
        status: "answered",
        mode: "retrieval",
        citations: [citation],
      }).status,
    ).toBe("answered");
    const refusal = assistantAnswerSchema.parse({
      status: "insufficient_evidence",
      citations: [],
      next_step: "add_or_share_document",
    });
    expect(refusal.status).toBe("insufficient_evidence");
    expect(() =>
      assistantAnswerSchema.parse({
        status: "insufficient_evidence",
        citations: [citation],
        next_step: "x",
      }),
    ).toThrow();
  });
  it("has copy for every next step the server sends", () => {
    // The two next steps in backend/praxis/api.py workspace_assistant.
    expect(Object.keys(operationsContent.knowledge.nextSteps).sort()).toEqual([
      "add_or_share_document",
      "try_again_later",
    ]);
  });
  it("parses a checked answer", () => {
    expect(
      assistantAnswerSchema.parse({
        status: "answered",
        mode: "checked",
        citations: [citation],
      }).status,
    ).toBe("answered");
  });
});

describe("file checks", () => {
  const all = ["text/plain", "text/markdown", "text/csv"] as const;
  it("maps extensions to the allowed media types", () => {
    expect(checkFile({ name: "Notes.MD", size: 10 }, all, 100)).toEqual({
      mediaType: "text/markdown",
    });
    expect(checkFile({ name: "table.csv", size: 10 }, all, 100)).toEqual({
      mediaType: "text/csv",
    });
    expect(
      checkFile({ name: "plain.txt", size: 10 }, ["text/plain"], 100),
    ).toEqual({ mediaType: "text/plain" });
  });
  it("refuses other types, disallowed types and files that cannot fit", () => {
    expect(checkFile({ name: "report.pdf", size: 10 }, all, 100)).toEqual({
      problem: "type",
    });
    expect(checkFile({ name: "archive.zip", size: 10 }, all, 100)).toEqual({
      problem: "type",
    });
    expect(checkFile({ name: "noextension", size: 10 }, all, 100)).toEqual({
      problem: "type",
    });
    expect(
      checkFile({ name: "table.csv", size: 10 }, ["text/plain"], 100),
    ).toEqual({ problem: "type" });
    expect(checkFile({ name: "big.txt", size: 401 }, all, 100)).toEqual({
      problem: "size",
    });
  });
  it("detects decoded binary content", () => {
    expect(looksBinary("plain text")).toBe(false);
    expect(looksBinary("PK\u0003\u0004\u0000")).toBe(true);
    expect(looksBinary("bad � byte")).toBe(true);
  });
  it("counts code points like the server", () => {
    expect(characters("café 👋")).toBe(6);
  });
  it("has copy for every file problem", () => {
    expect(
      Object.keys(operationsContent.knowledge.fileProblems).sort(),
    ).toEqual(["binary", "read", "size", "type"]);
  });
  it("builds the picker and the copy from the server's formats", () => {
    expect(extensionNames(["text/csv"])).toEqual([".csv"]);
    expect(acceptList(["text/plain"])).toBe(".txt,.text,text/plain");
  });
});

describe("copy coverage", () => {
  const k = operationsContent.knowledge;
  it("has copy for every ingestion state, format and role", () => {
    expect(Object.keys(k.states).sort()).toEqual([
      "indexing",
      "keywords",
      "legacy",
      "ready",
    ]);
    expect(Object.keys(k.mediaTypes).sort()).toEqual([
      "text/csv",
      "text/markdown",
      "text/plain",
    ]);
    expect(Object.keys(k.roleNames).sort()).toEqual([
      "approver",
      "auditor",
      "operator",
      "owner",
    ]);
  });
  it("keeps every template placeholder the panels fill", () => {
    expect(k.deleteConfirm).toContain("{version}");
    expect(k.deleted).toContain("{commitments}");
    expect(k.counter).toContain("{max}");
    expect(k.file).toContain("{formats}");
  });
});

describe("roles and memory", () => {
  it("lists readers in a stable order and ignores unknown roles", () => {
    expect(readableRoles(["auditor", "owner", "intruder"])).toEqual([
      "owner",
      "auditor",
    ]);
  });
  it("prefers the correction and marks expiry", () => {
    expect(
      episodeView({
        summary: "Original text",
        corrected_summary: null,
        expired_at: null,
      }),
    ).toEqual({
      text: "Original text",
      corrected: false,
      expired: false,
      removed: false,
    });
    expect(
      episodeView({
        summary: "Original text",
        corrected_summary: "Corrected text",
        expired_at: "2026-12-05T10:00:00Z",
      }),
    ).toEqual({
      text: "Corrected text",
      corrected: true,
      expired: true,
      removed: false,
    });
    expect(
      episodeView({
        summary: "",
        corrected_summary: null,
        expired_at: "2026-12-05T10:00:00Z",
      }),
    ).toEqual({ text: "", corrected: false, expired: true, removed: true });
    // The server's flag decides when it is present.
    expect(
      episodeView({
        summary: "",
        expired_at: "2026-12-05T10:00:00Z",
        source_deleted: false,
      }).removed,
    ).toBe(false);
    expect(
      episodeView({
        summary: "",
        expired_at: "2026-12-05T10:00:00Z",
        source_deleted: true,
      }).removed,
    ).toBe(true);
  });
});

describe("contract compatibility", () => {
  const capabilities = {
    engine: "Nous Hermes Agent",
    revision: "abc",
    model: "local",
    local_only: true,
    model_available: true,
    limits: { requestChars: 4000, documentChars: 50000 },
    roles: [],
    connectors: {},
  };
  it("accepts a core07 reply without knowledge limits", () => {
    expect(capabilitiesSchema.parse(capabilities).knowledge).toBeUndefined();
  });
  it("accepts and validates core08 knowledge limits", () => {
    const knowledge = {
      mediaTypes: ["text/plain", "text/markdown", "text/csv"],
      titleChars: 160,
      sourceChars: 500,
      documentMinChars: 20,
      questionChars: [3, 1000],
      correctionChars: [10, 3000],
      semantic: true,
    };
    expect(
      capabilitiesSchema.parse({ ...capabilities, knowledge }).knowledge
        ?.semantic,
    ).toBe(true);
    expect(() =>
      knowledgeLimitsSchema.parse({
        ...knowledge,
        mediaTypes: ["application/pdf"],
      }),
    ).toThrow();
  });
  it("accepts documents and memory with and without the Phase 4 fields", () => {
    const document = {
      id: documentId,
      title: "Billing policy",
      source: "Synthetic",
      version: 1,
      content_hash: "a".repeat(64),
      content: "Invoices are issued monthly.",
      created_at: "2026-12-05T10:00:00Z",
    };
    expect(documentSchema.parse(document).chunks).toBeUndefined();
    expect(
      documentSchema.parse({
        ...document,
        media_type: "text/plain",
        allowed_roles: ["owner"],
        chunks: 2,
        embedded: 1,
      }).embedded,
    ).toBe(1);
    const episode = {
      id: "e",
      summary: "Summary text",
      task_id: "t",
      created_at: "2026-12-05T10:00:00Z",
    };
    expect(
      memorySchema.parse({ episodes: [episode], commitments: [] }).episodes,
    ).toHaveLength(1);
    expect(
      memorySchema.parse({
        episodes: [
          { ...episode, corrected_summary: "Better text", expired_at: null },
        ],
        commitments: [],
      }).episodes[0].corrected_summary,
    ).toBe("Better text");
  });
  it("parses the deletion reply", () => {
    expect(
      documentDeletedSchema.parse({
        status: "deleted_from_retrieval",
        chunksRemoved: 3,
      }).chunksRemoved,
    ).toBe(3);
  });
});

describe("task evidence and deletion (review fixes)", () => {
  it("offers only documents every role may read as task evidence", () => {
    expect(isShared({})).toBe(true);
    expect(
      isShared({ allowed_roles: ["owner", "operator", "approver", "auditor"] }),
    ).toBe(true);
    expect(isShared({ allowed_roles: ["owner", "operator"] })).toBe(false);
  });
  it("parses the whole-title deletion reply and the per-document text", () => {
    const reply = documentDeletedSchema.parse({
      status: "deleted_from_retrieval",
      chunksRemoved: 4,
      versionsRemoved: 2,
      episodesExpired: 1,
      commitmentsRemoved: 1,
    });
    expect(reply.commitmentsRemoved).toBe(1);
    expect(reply.versionsRemoved).toBe(2);
    expect(
      documentTextSchema.parse({ id: documentId, version: 2, content: "Text" })
        .content,
    ).toBe("Text");
  });
  it("accepts a document list without text (core08)", () => {
    expect(
      documentSchema.parse({
        id: documentId,
        title: "Plan",
        source: "Synthetic",
        version: 1,
        content_hash: "a".repeat(64),
        created_at: "2026-12-05T10:00:00Z",
      }).content,
    ).toBeUndefined();
  });
});
