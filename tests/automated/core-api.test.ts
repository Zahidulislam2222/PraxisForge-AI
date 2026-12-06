import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, coreApi, userMessage } from "../../src/lib/operations";
import { operationsContent } from "../../src/lib/content";

function stubFetch() {
  const calls: { url: string; init: RequestInit }[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return new Response("{}", { status: 200 });
  });
  return calls;
}

afterEach(() => vi.unstubAllGlobals());

describe("user-facing error text", () => {
  it("shows the API's message, and only generic copy for anything technical", () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(userMessage(new ApiError(409, "Document changed"))).toBe(
      "Document changed",
    );
    expect(userMessage(new Error('[{"path":[0,"request"]}]'))).toBe(
      operationsContent.genericError,
    );
    expect(userMessage(new TypeError("Failed to fetch"))).toBe(
      operationsContent.genericError,
    );
    expect(logged).toHaveBeenCalledTimes(2);
    logged.mockRestore();
  });
});

describe("core API requests", () => {
  // The API refuses POST/PUT/PATCH without a JSON body and a length (413/415). Batch cancel,
  // task requeue and memory expiry carry no fields, and were refused before this rule.
  it("sends an empty JSON object for a command without fields", async () => {
    const calls = stubFetch();
    await coreApi("/workspaces/w/batches/b/cancel", {
      method: "POST",
      csrf: "token",
    });
    const headers = calls[0].init.headers as Record<string, string>;
    expect(calls[0].init.body).toBe("{}");
    expect(headers["Content-Type"]).toBe("application/json");
    expect(headers["X-CSRF-Token"]).toBe("token");
  });

  it("keeps given bodies and sends no body on reads and deletes", async () => {
    const calls = stubFetch();
    await coreApi("/x", { method: "POST", body: { summary: "s" } });
    await coreApi("/x");
    await coreApi("/x", { method: "DELETE", csrf: "token" });
    expect(calls[0].init.body).toBe('{"summary":"s"}');
    for (const call of calls.slice(1)) {
      expect(call.init.body).toBeUndefined();
      expect(
        (call.init.headers as Record<string, string>)["Content-Type"],
      ).toBeUndefined();
    }
  });
});
