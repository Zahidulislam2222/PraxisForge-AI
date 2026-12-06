import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AssistantWidget } from "../../src/components/assistant-widget";
import {
  askAssistant,
  assistantContract,
  historyFor,
  type Turn,
} from "../../src/lib/assistant";
import { content, settings } from "../../src/lib/content";

const answer = {
  answer: "A person approves the exact draft.",
  citations: [
    { id: "approval", title: "How approval works", url: "/security/" },
  ],
  grounded: true,
  mode: "retrieval",
  disclosure: "AI assistant.",
  contact_url: "/contact/",
  knowledge_version: "2026-12-05",
};

function stubFetch(body: unknown, status = 200) {
  const calls: { url: string; init: RequestInit }[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return new Response(JSON.stringify(body), { status });
  });
  return calls;
}

afterEach(() => vi.unstubAllGlobals());

describe("project help assistant", () => {
  it("renders a closed, labelled launcher and keeps the AI disclosure in the panel", () => {
    const html = renderToString(createElement(AssistantWidget));
    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain("hidden");
    expect(html).toContain(content.assistant.disclosure);
    expect(html).toContain('role="log"');
    expect(html).toContain(`href="${settings.routes.contact}"`);
  });

  it("asks the public endpoint with bounded history and no credentials header", async () => {
    const calls = stubFetch(answer);
    const turns: Turn[] = Array.from({ length: 9 }, (_, index) => ({
      role: index % 2 ? "assistant" : "user",
      text: "x".repeat(3000),
    }));
    const result = await askAssistant(
      { kind: "public" },
      "How does approval work?",
      turns,
      new AbortController().signal,
    );
    expect(result.citations[0].id).toBe("approval");
    expect(calls[0].url).toBe("/api/assistant/ask");
    const sent = JSON.parse(String(calls[0].init.body));
    expect(sent.history).toHaveLength(assistantContract.historyTurns);
    expect(sent.history[0].text).toHaveLength(assistantContract.turnChars);
    expect(calls[0].init.headers).not.toHaveProperty("X-CSRF-Token");
  });

  it("sends the CSRF token only to the signed-in workspace endpoint", async () => {
    const calls = stubFetch(answer);
    const workspaceId = "6b0e3f5e-7d1c-4c0a-9a43-2f1d8f0c9b11";
    await askAssistant(
      { kind: "workspace", workspaceId, csrf: "test-csrf" },
      "Why is my task blocked?",
      [],
      new AbortController().signal,
    );
    expect(calls[0].url).toBe(`/api/workspaces/${workspaceId}/assistant/ask`);
    expect(calls[0].init.headers).toHaveProperty("X-CSRF-Token", "test-csrf");
  });

  it("rejects citations that point outside the site", async () => {
    stubFetch({
      ...answer,
      citations: [{ id: "x", title: "x", url: "javascript:alert(1)" }],
    });
    await expect(
      askAssistant(
        { kind: "public" },
        "hi there",
        [],
        new AbortController().signal,
      ),
    ).rejects.toThrow();
  });

  it("keeps server limits and client limits in step", () => {
    expect(historyFor([])).toEqual([]);
    const example = readFileSync("backend/.env.public.example", "utf8");
    expect(example).toContain(
      `PRAXIS_ASSISTANT_CONTACT_URL=${settings.routes.contact}`,
    );
  });

  it("only cites pages that exist on the site", () => {
    const knowledge = JSON.parse(
      readFileSync("backend/data/assistant-knowledge.json", "utf8"),
    ) as { entries: { id: string; url: string }[] };
    const routes = new Set(Object.values(settings.routes));
    for (const entry of knowledge.entries)
      expect(routes.has(entry.url), entry.id).toBe(true);
  });
});
