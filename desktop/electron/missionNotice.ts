import type { MissionDetailDto } from "../src/shared/types";

export function missionNotice(detail: MissionDetailDto) {
  const { summary, workflow_run: run, pending_approval: approval } = detail;
  if (!run) return null;
  if (approval) return { key: "approval:" + approval.approval_id, title: "需要你确认操作" };
  if (run.status === "queued") {
    return ["failed", "cancelled", "missing"].includes(run.dependency?.status ?? "")
      ? { key: "blocked:" + run.dependency?.mission_id, title: "前置任务未完成，请决定是否继续" } : null;
  }
  if (run.status === "failed") return { key: "failed", title: "任务失败，请查看原因" };
  if (run.status === "paused_for_human") {
    if (["WORKER_SHUTDOWN_PAUSED", "WORKSPACE_SWITCHED", "WORKER_EXIT"].includes(summary.pause_reason ?? "")) return null;
    return { key: "paused:" + summary.pause_reason, title: "任务已暂停，需要你处理" };
  }
  if (run.status !== "completed") return null;
  const candidate = run.candidates?.find(c => c.ready_to_merge);
  if (candidate) return { key: "confirm:" + candidate.candidate_id, title: "审阅已通过，请确认合并" };
  return { key: "completed", title: "任务已完成" };
}
