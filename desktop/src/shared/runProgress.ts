import type { WorkflowNodeDto, WorkflowNodeRunDto } from "./types";

const waiting = new Set(["awaiting_human", "awaiting_approval", "paused_conflict", "paused_unknown"]);

// Count the current snapshot once per node. History and prior attempts stay available in the bill.
export function runProgress(nodes: WorkflowNodeDto[], runs: Map<string, WorkflowNodeRunDto>) {
  const latest = nodes.flatMap(node => runs.get(node.node_id) ?? []);
  const paused = latest.filter(run => waiting.has(run.status));
  const running = latest.filter(run => run.status === "running");
  const completed = latest.filter(run => run.status === "completed");
  const current = paused[0] ?? running[0] ?? latest.find(run => run.status === "failed")
    ?? latest.find(run => run.status === "ready") ?? latest.find(run => run.status === "blocked")
    ?? completed.at(-1);
  return { current, paused: paused.length, running: running.length, completed: completed.length };
}
