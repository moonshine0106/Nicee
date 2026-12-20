import type { MissionEventDto, WorkflowNodeRunDto } from "./types";

export type Activity = NonNullable<MissionEventDto["model_activity"]>;

export function canRestartModel(code?: string | null) {
  return ["MODEL_IDLE_TIMEOUT", "MODEL_HARD_TIMEOUT", "MODEL_TRANSPORT_INTERRUPTED"].includes(code ?? "");
}

const failure = { idle_timeout: "等待输出超时", hard_timeout: "已到本轮时限", transport_interrupted: "模型连接中断" };

export function activityText(item: Activity, sinceEvent: number) {
  if (item.action) {
    const cause = item.failure ? failure[item.failure] : "模型调用未完成";
    const action = item.action === "retry" ? "已安排重试" :
      item.action === "preserve" ? "已保留工作区，请核对修改后再继续" :
      item.reason === "automatic_recovery_exhausted" ? "已停止自动重试，请检查后继续" : "已暂停，请检查额度或授权";
    return cause + " · " + action;
  }
  const elapsed = Math.floor((item.elapsed_s ?? 0) + sinceEvent);
  const idle = Math.floor((item.idle_s ?? 0) + sinceEvent);
  const duration = elapsed < 60 ? elapsed + " 秒" : Math.floor(elapsed / 60) + " 分 " + elapsed % 60 + " 秒";
  const status = item.phase === "waiting_for_approval" ? "等待授权" :
    item.phase === "waiting_for_model" ? "等待模型回应" :
    idle >= 15 ? "距上次活动 " + idle + " 秒" :
    item.phase === "extended" ? "有新进展，已延长等待" : "已收到模型活动";
  return status + " · 已用 " + duration;
}

export function latestActivities(mission: string, events: MissionEventDto[],
  nodes: ReadonlyMap<string, Pick<WorkflowNodeRunDto, "attempt_no" | "status">>, running: boolean) {
  const rows = new Map<string, { item: Activity; ts: string }>();
  for (const event of events) {
    const item = event.model_activity;
    if (!item || event.mission_handle !== mission) continue;
    const node = nodes.get(item.node_id);
    if (!node || item.attempt_no !== node.attempt_no) continue;
    if (item.action ? !["running", "ready", "awaiting_human", "paused_unknown", "pending", "paused", "paused_for_human"].includes(node.status)
      : !running || node.status !== "running") continue;
    rows.set(item.node_id, { item, ts: event.ts });
  }
  return Array.from(rows.values());
}
