"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { operationsContent } from "@/lib/content";
import { ApiError, coreApi } from "@/lib/operations";
import { type Relationships, relationshipsSchema } from "@/lib/skills";

const t = operationsContent.relationships;

export function RelationshipsPanel({
  workspace,
  active,
  onSessionExpired,
}: {
  workspace: string;
  active: boolean;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [data, setData] = useState<Relationships | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const mounted = useRef(true);

  const load = useCallback(async () => {
    try {
      const next = relationshipsSchema.parse(
        await coreApi(`/workspaces/${workspace}/relationships`),
      );
      if (!mounted.current) return;
      setData(next);
      setState("ready");
    } catch (problem) {
      if (!mounted.current) return;
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
      else {
        console.error(problem);
        setState("error");
      }
    }
  }, [workspace, onSessionExpired]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (!active) return;
    const first = window.setTimeout(() => void load(), 0);
    return () => window.clearTimeout(first);
  }, [active, load]);

  if (state === "loading" && !data)
    return <p className="real-muted">{t.loading}</p>;
  if (state === "error" && !data)
    return (
      <p role="alert" className="real-error">
        {t.loadError}
      </p>
    );
  if (!data) return null;
  const title = (id: string) => data.documents[id]?.title ?? id;

  return (
    <section className="real-card" aria-labelledby="relationships-title">
      <h2 id="relationships-title">{t.title}</h2>
      <p className="real-muted">{t.intro}</p>
      <button
        type="button"
        className="button button-outline"
        onClick={() => void load()}
      >
        {t.refresh}
      </button>
      {data.clients.length === 0 ? (
        <p className="real-muted">{t.empty}</p>
      ) : (
        <ul className="real-tree">
          {data.clients.map((client) => (
            <li key={client.name}>
              <h3>{client.name}</h3>
              <ul>
                {client.tasks.map((task) => (
                  <li key={task.id}>
                    <p>
                      <strong>{t.task}</strong>{" "}
                      {operationsContent.taskStatuses[
                        task.status as keyof typeof operationsContent.taskStatuses
                      ] ?? task.status}{" "}
                      · {new Date(task.createdAt).toLocaleDateString()}{" "}
                      <code className="real-small">{task.id.slice(0, 8)}</code>
                    </p>
                    {task.documentIds.length > 0 && (
                      <p className="real-small">
                        {t.documents}: {task.documentIds.map(title).join(", ")}
                      </p>
                    )}
                    {task.commitments.length > 0 && (
                      <ul>
                        {task.commitments.map((commitment) => (
                          <li key={commitment.id}>
                            {commitment.description}
                            {commitment.sourceIds.length > 0 && (
                              <span className="real-small">
                                {" "}
                                ({t.sources}:{" "}
                                {commitment.sourceIds.map(title).join(", ")})
                              </span>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </li>
                ))}
              </ul>
            </li>
          ))}
        </ul>
      )}
      <p className="real-small">
        {t.limitNote.replace("{limit}", String(data.limit))}
      </p>
    </section>
  );
}
