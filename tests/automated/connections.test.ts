import { describe, expect, it } from "vitest";
import {
  accountKindOf,
  connectionFor,
  connectionsSchema,
  connectionStatuses,
  lastFailure,
  pairingSchema,
  returnedOutcome,
  settling,
} from "@/lib/connections";
import { operationsContent } from "@/lib/content";
import { capabilitiesSchema } from "@/lib/operations";

const row = (changes: Record<string, unknown>) => ({
  id: "c1",
  kind: "gmail",
  account: "tester@example.test",
  status: "active",
  lastError: null,
  healthCheckedAt: null,
  createdAt: "2026-12-06T10:00:00+00:00",
  ownerEmail: "owner@example.test",
  mine: false,
  ...changes,
});

describe("connections", () => {
  it("parses the list and never needs a token", () => {
    const parsed = connectionsSchema.parse({
      enabled: true,
      connections: [row({})],
      telegram: { bot: "example_test_bot", chats: [] },
      inbound: { waiting: 1, total: 3, last: null },
    });
    expect(parsed.connections[0].status).toBe("active");
    expect(JSON.stringify(parsed)).not.toMatch(/token|secret/i);
  });

  it("reads the private recipients from the workspace list, empty when absent", () => {
    const base = {
      enabled: true,
      connections: [],
      telegram: { bot: null, chats: [] },
      inbound: { waiting: 0, total: 0, last: null },
    };
    expect(connectionsSchema.parse(base).allowedRecipients).toEqual([]);
    expect(
      connectionsSchema.parse({
        ...base,
        allowedRecipients: ["owner@example.test"],
      }).allowedRecipients,
    ).toEqual(["owner@example.test"]);
  });

  it("shows why the person's newest attempt failed, and nothing once a newer one works", () => {
    const refused = row({
      id: "f1",
      mine: true,
      status: "failed",
      account: null,
      lastError: "This Google account is not on the owner's list",
      createdAt: "2026-12-06T10:00:00+00:00",
    });
    const parse = connectionsSchema.shape.connections.parse;
    expect(lastFailure("gmail", parse([refused]))?.id).toBe("f1");
    expect(lastFailure("drive", parse([refused]))).toBeNull();
    const working = row({
      id: "a1",
      mine: true,
      createdAt: "2026-12-06T10:05:00+00:00",
    });
    expect(lastFailure("gmail", parse([refused, working]))).toBeNull();
    // Someone else's failure is not this person's to read.
    expect(
      lastFailure("gmail", parse([{ ...refused, mine: false }])),
    ).toBeNull();
  });

  it("knows which operations need an account", () => {
    expect(accountKindOf(["gmail"])).toBe("gmail");
    expect(accountKindOf(["drive"])).toBe("drive");
    expect(accountKindOf(["simulator-mail"])).toBeNull();
  });

  it("prefers the person's own active connection and ignores inactive ones", () => {
    const list = connectionsSchema.shape.connections.parse([
      row({ id: "other" }),
      row({ id: "mine", mine: true }),
      row({ id: "broken", mine: true, status: "needs_reconnect" }),
      row({ id: "drive", kind: "drive", mine: true }),
    ]);
    expect(connectionFor("gmail", list)?.id).toBe("mine");
    expect(connectionFor("drive", list)?.id).toBe("drive");
    expect(
      connectionFor(
        "gmail",
        list.filter((item) => item.status !== "active"),
      ),
    ).toBeNull();
  });

  it("keeps reading while a connection settles", () => {
    const list = connectionsSchema.shape.connections.parse([
      row({ status: "pending" }),
    ]);
    expect(settling(list)).toBe(true);
    expect(settling(connectionsSchema.shape.connections.parse([row({})]))).toBe(
      false,
    );
  });

  it("reads only the known return markers", () => {
    expect(returnedOutcome("?connection=pending")).toBe("pending");
    expect(returnedOutcome("?connection=declined&x=1")).toBe("declined");
    expect(returnedOutcome("?connection=<script>")).toBeNull();
    expect(returnedOutcome("")).toBeNull();
  });

  it("accepts only well-formed pairing codes", () => {
    expect(
      pairingSchema.safeParse({
        code: "ABCD2345",
        bot: null,
        expiresInMinutes: 10,
      }).success,
    ).toBe(true);
    expect(
      pairingSchema.safeParse({ code: "abcd", bot: null, expiresInMinutes: 10 })
        .success,
    ).toBe(false);
  });

  it("has copy for every status and every return marker", () => {
    const copy = operationsContent.accounts;
    for (const status of connectionStatuses)
      expect(copy.statuses[status]).toBeTruthy();
    for (const marker of ["pending", "declined", "invalid"] as const)
      expect(copy.returned[marker]).toBeTruthy();
  });

  it("reads the account matrix from capabilities, and works without it", () => {
    const base = {
      engine: "e",
      revision: "r",
      model: "m",
      local_only: true,
      model_available: true,
      limits: { requestChars: 1, documentChars: 1 },
      roles: [],
      connectors: {},
    };
    expect(capabilitiesSchema.parse(base).accounts).toBeUndefined();
    const parsed = capabilitiesSchema.parse({
      ...base,
      accounts: {
        enabled: true,
        kinds: {
          gmail: {
            label: "Gmail",
            scopes: ["s"],
            read: [],
            write: ["send_email"],
            limits: [],
          },
        },
        allowedRecipients: ["owner@example.test"],
        driveTarget: "drive:folder/testfolder123456",
        telegramBot: null,
      },
    });
    expect(parsed.accounts?.allowedRecipients).toEqual(["owner@example.test"]);
  });
});
