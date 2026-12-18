import type { WorkflowCandidateDto, WorkflowRunDetailDto } from "./types";

// Inspecting another revision must never change the recorded delivery.
export function deliveryResult(run: WorkflowRunDetailDto, inflight: boolean) {
  const candidates = (run.candidates ?? []).filter(c => c.mission_id === run.mission_id);
  const merged = candidates.filter(c => c.status === "merged");
  const available = candidates.filter(c => c.status === "active" || c.status === "ready_to_merge");
  const competition = run.snapshot.delivery_mode === "competition";
  const branch = run.target_branch || "目标分支";
  if (inflight) return { state: "pending", title: "合并结果待核对", note: "请先对账，确认目标分支的实际状态。" };
  if (merged.length > 1) {
    return { state: "merged", title: merged.length + " 个版本已合并到 " + branch,
      note: "可在候选与合并中切换版本，逐一查看文件变更。" };
  }
  if (merged.length) {
    const candidate = merged[0];
    const receipt = candidate.merge_authorizations.findLast(a =>
      a.candidate_id === candidate.candidate_id && a.status === "merged" &&
      a.reviewed_candidate_sha === candidate.candidate_head_sha);
    const name = competition && candidate.node_id === "variant_a" ? "方案 A "
      : competition && candidate.node_id === "variant_b" ? "方案 B " : "";
    const sync = receipt?.worktree_sync_status;
    const warning = sync === "needs_human_sync" ? "工作目录需要手动同步，请先核对本地改动。"
      : sync === "skipped_target_advanced" ? "目标分支已有新提交，本次跳过了工作目录同步。"
      : sync === "pending" ? "工作目录同步状态待确认。" : "";
    return { state: "merged", title: name + "已合并到 " + branch, candidate, warning,
      commit: receipt?.merged_commit_sha, synced: sync === "synced" };
  }
  if (competition) {
    return { state: "choice", title: available.length ? "双方案对比" : "暂无可选方案",
      note: available.length ? "选择方案后可检查改动。确认合并后，Nice 才会更新目标分支。" : "没有生成可供选择的候选版本。" };
  }
  if (available.length) {
    const candidate = available.at(-1)!;
    const ready = candidate.ready_to_merge && run.snapshot.delivery_mode !== "candidate";
    return { state: ready ? "ready" : "saved", candidate,
      title: ready ? "等待确认合并到 " + branch : "候选版本已保存",
      note: ready ? "请先核对文件改动，再确认合并。" : "尚未合并到 " + branch + "。" };
  }
  if (candidates.length) return { state: "archived", title: "没有可交付的候选版本", note: "历史版本可在候选与合并中查看。" };
  return { state: "output", title: "任务结果" };
}

export function reviewMatchesRevision(candidate: WorkflowCandidateDto, run: WorkflowRunDetailDto): boolean {
  const review = candidate.reviews.at(-1);
  return !!review && review.status === "valid" && !review.invalidation_reason &&
    candidate.mission_id === run.mission_id &&
    (review.mission_id === undefined || review.mission_id === candidate.mission_id) &&
    (review.candidate_id === undefined || review.candidate_id === candidate.candidate_id) &&
    (review.gate_commands_sha256 === undefined || review.gate_commands_sha256 === run.gate_commands_sha256) &&
    review.candidate_head_sha === candidate.candidate_head_sha &&
    review.target_base_commit_sha === candidate.target_base_commit_sha &&
    review.target_head_sha_at_review === candidate.target_base_commit_sha &&
    review.diff_sha256 === candidate.diff_sha256;
}

export function deliveryReview(candidate: WorkflowCandidateDto, run: WorkflowRunDetailDto) {
  if (!candidate.reviews.length) return "暂无审阅记录";
  if (!reviewMatchesRevision(candidate, run)) return "审阅已失效";
  return candidate.reviews.at(-1)?.verdict === "approved" ? "审阅通过" : "审阅未通过";
}
