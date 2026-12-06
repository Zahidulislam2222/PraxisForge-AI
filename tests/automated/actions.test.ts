import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import {
  type ActionState,
  actionDetailSchema,
  actionListSchema,
  actionStates,
  changeLabel,
  destination,
  manifestChanges,
  mergeViews,
  minutesLeft,
  queueOf,
} from "@/lib/actions";
import { operationsContent } from "@/lib/content";
import { capabilitiesSchema } from "@/lib/operations";

const ids = {
  workspace: "4f2c1f0e-1d2b-4c7a-9a65-0d4c1f9e8b10",
  user: "9b6f2a1c-3e4d-4f5a-8b7c-6d5e4f3a2b10",
  doc: "1a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c80",
  action: "7c6b5a4d-3e2f-4a1b-9c8d-7e6f5a4b3c20",
};

const manifest = {
  workspace_id: ids.workspace,
  proposed_by: ids.user,
  origin: "person" as const,
  operation: "send_message",
  connection: "simulator-mail",
  recipient: "alex@example.test",
  fields: { subject: "Agenda", body: "Line one\nLine two" },
  evidence: { [ids.doc]: "a".repeat(64) },
  policy: { id: "send-message", version: "1" },
  expires_at: "2026-12-06T12:00:00+00:00",
};

const row = {
  id: ids.action,
  task_id: null,
  proposed_by: ids.user,
  supersedes: null,
  operation: "send_message",
  connection: "simulator-mail",
  manifest,
  manifest_digest: "b".repeat(64),
  policy_id: "send-message",
  policy_version: "1",
  expires_at: "2026-12-06T12:00:00+00:00",
  state: "awaiting_approval",
  approved_by: null,
  approved_at: null,
  decided_by: null,
  reason: null,
  created_at: "2026-12-06T11:00:00+00:00",
  state_changed_at: "2026-12-06T11:00:00+00:00",
  expired: false,
};

describe("actions", () => {
  it("parses the API list and detail shapes", () => {
    expect(actionListSchema.parse([row])[0].state).toBe("awaiting_approval");
    const detail = actionDetailSchema.parse({
      ...row,
      previous: null,
      successor: null,
      events: [
        {
          from_state: null,
          to_state: "proposed",
          actor: "app",
          detail: {},
          created_at: row.created_at,
        },
      ],
    });
    expect(detail.events).toHaveLength(1);
    expect(() => actionListSchema.parse([{ ...row, state: "sent" }])).toThrow();
  });

  it("shows every changed field between revisions and ignores the new expiry", () => {
    const changed = {
      ...manifest,
      recipient: "sam@example.test",
      fields: { ...manifest.fields, body: "Line one" },
      expires_at: "2026-12-06T13:00:00+00:00",
    };
    expect(manifestChanges(manifest, changed)).toEqual([
      { path: "fields.body", before: "Line one\nLine two", after: "Line one" },
      {
        path: "recipient",
        before: "alex@example.test",
        after: "sam@example.test",
      },
    ]);
    expect(manifestChanges(manifest, manifest)).toEqual([]);
  });

  it("names the destination of a message or a record", () => {
    expect(destination(manifest)).toBe("alex@example.test");
    const record = { ...manifest, recipient: undefined };
    expect(destination({ ...record, resource: "crm:deal/D-1" })).toBe(
      "crm:deal/D-1",
    );
  });

  it("counts whole minutes to expiry and stops at zero", () => {
    const now = new Date("2026-12-06T11:58:30+00:00");
    expect(minutesLeft("2026-12-06T12:00:00+00:00", now)).toBe(2);
    expect(minutesLeft("2026-12-06T11:00:00+00:00", now)).toBe(0);
  });

  it("puts every state in exactly one queue", () => {
    const expected: Record<ActionState, string> = {
      proposed: "done",
      policy_validated: "done",
      awaiting_approval: "decide",
      approved: "running",
      executing: "running",
      accepted: "running",
      verified: "done",
      failed: "done",
      outcome_unknown: "uncertain",
      referred: "uncertain",
      rejected: "done",
      revoked: "done",
      expired: "done",
    };
    for (const state of actionStates) {
      expect(queueOf({ state })).toBe(expected[state]);
    }
  });

  it("names every changed path in words", () => {
    const a = operationsContent.actions;
    const names = {
      to: a.to,
      evidence: a.evidenceItem,
      policy: a.policyLabel,
      named: a.fieldNames,
    };
    const fields = a.operations.send_message.fields;
    expect(changeLabel("recipient", fields, names)).toBe(a.to);
    expect(changeLabel("resource", fields, names)).toBe(a.to);
    expect(changeLabel("fields.body", fields, names)).toBe(fields.body);
    expect(changeLabel(`evidence.${ids.doc}`, fields, names)).toBe(
      a.evidenceItem,
    );
    expect(changeLabel("policy.version", fields, names)).toBe(a.policyLabel);
    expect(changeLabel("fields.unknown", fields, names)).toBe("unknown");
  });

  it("has a label for every state, actor and queue", () => {
    const a = operationsContent.actions;
    for (const state of actionStates) expect(a.states[state]).toBeTruthy();
    for (const actor of ["app", "executor"] as const)
      expect(a.by[actor]).toBeTruthy();
    for (const queue of ["decide", "running", "uncertain", "done"] as const) {
      expect(a.queues[queue]).toBeTruthy();
      expect(a.emptyQueue[queue]).toBeTruthy();
    }
  });

  it("labels every operation and field in the backend policy file", () => {
    const policies = JSON.parse(
      readFileSync("backend/data/action-policies.json", "utf8"),
    ) as {
      operations: Record<
        string,
        { target: "recipient" | "resource"; fields: Record<string, unknown> }
      >;
    };
    const copy = operationsContent.actions.operations as Record<
      string,
      { label: string; fields: Record<string, string> }
    >;
    for (const [name, policy] of Object.entries(policies.operations)) {
      expect(copy[name]?.label, name).toBeTruthy();
      for (const field of Object.keys(policy.fields)) {
        expect(copy[name].fields[field], `${name}.${field}`).toBeTruthy();
      }
      expect(operationsContent.actions.targets[policy.target]).toBeTruthy();
    }
  });

  it("merges the three views: each action once, newest first, the latest state winning", () => {
    const [parsed] = actionListSchema.parse([row]);
    const older = {
      ...parsed,
      id: "older",
      created_at: "2026-12-06T10:00:00+00:00",
    };
    const newer = {
      ...parsed,
      id: "newer",
      created_at: "2026-12-06T12:00:00+00:00",
    };
    const moved = {
      ...older,
      state: "outcome_unknown" as const,
      state_changed_at: "2026-12-06T11:30:00+00:00",
    };
    const merged = mergeViews([[newer, older], [older], [moved]]);
    expect(merged.map((item) => item.id)).toEqual(["newer", "older"]);
    expect(merged[1].state).toBe("outcome_unknown");
    // A view read a moment earlier never takes a card back to an older state.
    const stale = { ...older, state: "approved" as const };
    expect(mergeViews([[moved], [stale]])[0].state).toBe("outcome_unknown");
    expect(mergeViews([[], [], []])).toEqual([]);
  });

  it("reads the server's capabilities, including the two-step rule", () => {
    const capabilities = capabilitiesSchema.parse({
      engine: "e",
      revision: "r",
      model: "m",
      local_only: true,
      model_available: true,
      limits: { requestChars: 10, documentChars: 10 },
      roles: [],
      connectors: {},
      actionsRequireMfa: true,
      actionLimits: {
        targetChars: 200,
        reasonChars: 500,
        resolveReasonMinChars: 10,
        draftOperation: "send_message",
        listLimit: 100,
      },
      actions: {
        send_message: {
          connections: ["simulator-mail"],
          target: "recipient",
          targetPattern: "^[a-z]+@example\\.test$",
          fields: { subject: [1, 200], body: [1, 5000] },
          evidence: [1, 6],
          approvalMinutes: 60,
        },
      },
    });
    expect(capabilities.actionsRequireMfa).toBe(true);
    expect(capabilities.actionLimits?.draftOperation).toBe("send_message");
    expect(Object.keys(capabilities.actions ?? {})).toEqual(["send_message"]);
  });
});
