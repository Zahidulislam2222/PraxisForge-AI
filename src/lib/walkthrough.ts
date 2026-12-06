import type { WalkthroughTask, TaskStatus } from "./content";

export function visibleTasks(
  tasks: WalkthroughTask[],
  query: string,
  status: TaskStatus | "all",
) {
  const term = query.trim().toLocaleLowerCase();
  return tasks.filter(
    (task) =>
      (status === "all" || task.status === status) &&
      `${task.title} ${task.client} ${task.id}`
        .toLocaleLowerCase()
        .includes(term),
  );
}

export function decideProposal(
  tasks: WalkthroughTask[],
  id: string,
  decision: "approve" | "reject",
): WalkthroughTask[] {
  return tasks.map((task) =>
    task.id === id && task.status === "approval"
      ? { ...task, status: decision === "approve" ? "completed" : "rejected" }
      : task,
  );
}

export function summarizeTasks(tasks: WalkthroughTask[]) {
  return [
    tasks.length,
    tasks.filter((t) => t.status === "approval").length,
    tasks.filter((t) => t.status === "completed").length,
    tasks.filter((t) => t.status === "blocked" || t.status === "unknown")
      .length,
  ];
}
