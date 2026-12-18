import type { MissionSummaryDto } from "./types";

export const historyFilters = { all: "全部", live: "进行中", attention: "待处理", done: "已完成", stopped: "失败或停止" };
export type HistoryFilter = keyof typeof historyFilters;

const labels: Record<string, string> = {
  queued: "排队中", completed: "已完成", running: "运行中", paused_for_human: "待处理", failed: "失败",
  awaiting_approval: "待授权", cancelled: "已停止", blocked: "已阻塞", pending: "等待中", passed: "已通过",
  aborted: "已中止", ready_to_merge: "待合并", ready_for_merge: "待合并", paused: "已暂停", merged: "已合并",
};

function category(status: string): HistoryFilter {
  if (["queued", "pending", "running"].includes(status)) return "live";
  if (["completed", "passed", "merged"].includes(status)) return "done";
  if (["failed", "aborted", "cancelled", "blocked"].includes(status)) return "stopped";
  if (["paused_for_human", "paused", "awaiting_approval", "ready_for_merge", "ready_to_merge"].includes(status)) return "attention";
  return "all";
}

function dayNumber(d: Date) {
  // Compare local calendar dates, including days with a daylight-saving transition.
  return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86400000;
}

const time = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const date = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit" });

export function historyRows(missions: MissionSummaryDto[], pinned: Set<string>, query: string,
  filter: HistoryFilter, attention: Set<string>, today = new Date()) {
  const words = query.trim().toLowerCase().split(/\s+/);
  const day = dayNumber(today);
  return missions.flatMap(mission => {
    const status = mission.status.toLowerCase();
    const group = category(status);
    const needsAction = group === "attention" || attention.has(mission.mission_handle);
    if (filter !== "all" && (filter === "attention" ? !needsAction : filter !== group)) return [];
    const goal = mission.goal.trim() || mission.mission_id;
    const search = [goal, mission.target_branch, mission.mission_id].join(" ").toLowerCase();
    if (!words.every(word => search.includes(word))) return [];
    const updated = new Date(mission.updated_at);
    const valid = Number.isFinite(updated.valueOf());
    const age = day - dayNumber(updated);
    const pin = pinned.has(mission.mission_id);
    const section = pin ? "已置顶" : !valid ? "时间未知" : age <= 0 ? "今天"
      : age === 1 ? "昨天" : age < 7 ? "过去 7 天" : "更早";
    const stamp = !valid ? "" : age === 0 ? time.format(updated) : updated.getFullYear() === today.getFullYear()
      ? date.format(updated) : updated.toLocaleDateString("zh-CN");
    const base = labels[status] ?? mission.status;
    const label = needsAction && group !== "attention" ? base + " · 待处理" : base;
    const tone = needsAction ? "warn" : status === "running" ? "accent" : group === "done" ? "ok"
      : group === "stopped" && status !== "cancelled" ? "err" : "idle";
    return [{ mission, pin, section, goal, label, stamp, tone, updated: valid ? updated.valueOf() : -Infinity }];
  }).sort((a, b) => Number(b.pin) - Number(a.pin) || b.updated - a.updated);
}
