const statusLabels = new Map([
  ["ready", "排队中"], ["running", "运行中"], ["awaiting_approval", "待授权"], ["awaiting_human", "待人工确认"],
  ["paused_conflict", "合并冲突"], ["paused_unknown", "待恢复"], ["completed", "已完成"],
  ["failed", "已失败"], ["blocked", "已阻塞"], ["cancelled", "已停止"],
]);

export function runNodeStatusLabel(status: string) {
  return statusLabels.get(status) ?? "待命";
}

export function runNodeVerdictLabel(verdict: string | null | undefined): string | null {
  if (!verdict) return null;
  if (verdict === "approved") return "审阅通过";
  if (verdict === "changes_requested") return "建议修改";
  if (verdict === "needs_human") return "需人工介入";
  return verdict;
}

export function runStatusDotClass(status: string): string {
  if (status === "running") return "status-dot is-accent";
  if (["completed", "merged", "ready_to_merge"].includes(status)) return "status-dot is-ok";
  if (status === "failed" || status === "paused_conflict") return "status-dot is-err";
  if (["blocked", "ready", "awaiting_approval", "awaiting_human", "paused_unknown", "paused_for_human"].includes(status)) {
    return "status-dot is-warn";
  }
  return "status-dot is-idle";
}
