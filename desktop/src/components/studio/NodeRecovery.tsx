import type { RecoverWorkflowWriteNodeAction, WorkflowNodeRunDto } from "../../shared/types";
import type { useWorkflowActions } from "./useWorkflowActions";

type Actions = ReturnType<typeof useWorkflowActions>;
const labels: Record<RecoverWorkflowWriteNodeAction, string> = {
  adopt_committed_candidate: "采纳已提交候选", commit_and_continue: "补交脏修改并继续",
  retry_clean: "清理并重跑", abort: "中止节点",
};

export function NodeRecovery({ run, busy, onConflict, onRecover }: {
  run: WorkflowNodeRunDto;
  busy: boolean;
  onConflict: Actions["handleResolveConflict"];
  onRecover: Actions["handleRecoverWriteNode"];
}) {
  const info = run.conflict_info;
  if (!info) return null;
  if (run.status === "paused_conflict") return <div className="wf-run-block wf-action-bar">
    <span className="wf-field-label">并行候选冲突处理（原候选均已保留）</span>
    {Array.isArray(info.conflicted_files) && <p className="text-muted mono">冲突文件：{info.conflicted_files.join(", ")}</p>}
    <div className="wf-action-buttons">
      {Array.isArray(info.candidates) && info.candidates.map(c => c?.candidate_id &&
        <button key={c.candidate_id} type="button" className="btn-secondary" disabled={busy}
          onClick={() => void onConflict(run.node_id, "pick_candidate", c.candidate_id)}>
          保留 {String(c.node_id)} ({String(c.candidate_head_sha ?? "").slice(0, 8)}) 继续
        </button>)}
      <button type="button" className="btn-secondary is-danger-text" disabled={busy}
        onClick={() => void onConflict(run.node_id, "abort_node")}>中止该节点</button>
    </div>
  </div>;
  if (run.status !== "paused_unknown") return null;
  return <div className="wf-run-block wf-action-bar">
    <span className="wf-field-label">中断写入恢复 ({String(info.probe_state ?? "unknown")})</span>
    <div className="wf-action-buttons">
      {Array.isArray(info.available_actions) && info.available_actions.map(action => Object.hasOwn(labels, action) &&
        <button key={action} type="button" className={action === "abort" ? "btn-secondary is-danger-text" : "btn-primary"}
          disabled={busy} onClick={() => void onRecover(run, action)}>{labels[action]}</button>)}
    </div>
  </div>;
}
