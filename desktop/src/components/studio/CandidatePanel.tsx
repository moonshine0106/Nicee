import { Sliders, TerminalSquare } from "reicon-react";
import type { WorkflowCandidateDto, WorkflowNodeDto, WorkflowNodeRunDto } from "../../shared/types";
import { CandidateReview, type useReviewer } from "./CandidateReview";
import { GateCommandEditor } from "./GateCommandEditor";
import { CandidateDiff, type useCandidateDiff } from "./CandidateDiff";
import { StudioNotice } from "../ui/StudioNotice";
import type { useWebScreenshot } from "./WebScreenshot";
import { WebResult } from "./WebResult";
import { AcceptanceChecklist, WebInteractionEvidence } from "./AcceptanceEvidence";
import { reviewMatchesRevision } from "../../shared/delivery";
import { canContinue } from "../../shared/iteration";
import { NiceIcon } from "../ui/NiceIcon";
import { runNodeVerdictLabel } from "../../shared/runStatus";
import { GateFailureNotice, ProtectedPathAuthBar, type RunPanelProps } from "./RunControls";

function candidateStatusLabel(status: string) {
  const labels: Record<string, string> = {
    active: "已保存候选", ready_to_merge: "就绪可合并", merged: "已合并", superseded: "已被替换", cleaned: "已清理/拒绝",
  };
  return Object.hasOwn(labels, status) ? labels[status] : status;
}

interface CandidatePanelProps extends RunPanelProps {
  nodeById: Map<string, WorkflowNodeDto>;
  selectedCandidate: WorkflowCandidateDto | null;
  historicalVariant: WorkflowCandidateDto | null;
  latestNodeRuns: WorkflowNodeRunDto[];
  reviewer: ReturnType<typeof useReviewer>;
  diff: ReturnType<typeof useCandidateDiff>;
  screenshot: ReturnType<typeof useWebScreenshot>;
  hasInflightMerge: boolean;
  recoverButton: React.ReactNode;
  isRunning: boolean;
  iterationBusy: boolean;
  onContinue?: (candidate: WorkflowCandidateDto) => void;
  repairFor: (candidate: WorkflowCandidateDto) => ((requirement: string) => void) | undefined;
  gateCommands: string[][];
  setGateCommands: (commands: string[][]) => void;
}

export function CandidatePanel({
  baseId, activeMission, workflowRun, actions, nodeById, awaitingHumanNodes, selectCandidate, gateRetry,
  selectedCandidate, historicalVariant, latestNodeRuns, reviewer, diff, screenshot, hasInflightMerge,
  recoverButton, isRunning, iterationBusy, onContinue, repairFor, gateCommands, setGateCommands,
}: CandidatePanelProps) {
  const { localBusy, effectiveBusy, handleConfirmCheckpoint, handleSaveAndRunGates,
    handleRebaseCandidate, handleConfirmCandidateMerge, reviewCandidate } = actions;
  const { diffByCandidateId, loadCandidateDiff } = diff;
  const competition = workflowRun.snapshot.delivery_mode === "competition";
  const candidates = workflowRun.candidates ?? [];
  const canEditCandidate = selectedCandidate?.status === "active" || selectedCandidate?.status === "ready_to_merge";
  const latestReview = selectedCandidate?.reviews.at(-1);
  const issues = latestReview?.blocking_issues ?? [];
  const pausedReviews = awaitingHumanNodes.filter(n =>
    n.kind === "review" && nodeById.get(n.node_id)?.review_target === "candidate_diff" &&
    n.mission_id === selectedCandidate?.mission_id && n.candidate_id === selectedCandidate?.candidate_id &&
    (!n.candidate_head_sha || n.candidate_head_sha === selectedCandidate?.candidate_head_sha),
  );
  const pausedDiffReview = selectedCandidate && pausedReviews.length === 1 && pausedReviews[0].error_code !== "REVIEW_TIMEOUT"
    && canEditCandidate && reviewMatchesRevision(selectedCandidate, workflowRun)
    ? pausedReviews[0] : null;

  return (
    <section id={baseId + "-candidate-panel"} className="wf-candidates-panel" aria-label="候选与合并管理">
      {hasInflightMerge && (
        <div className="wf-run-block wf-action-bar" role="status">
          <span className="wf-field-label">
            检测到未结的合并授权（executing_git / ref_landed）：合并过程可能曾被中断，请先对账确认目标分支落地状态后再操作。
          </span>
          <div className="wf-action-buttons">{recoverButton}</div>
        </div>
      )}
      {candidates.length === 0 ? (
        <StudioNotice kind="empty" title="暂无候选提交">
          “修改代码”节点提交后，可以在这里核对文件变更、门禁结果和审阅意见。
        </StudioNotice>
      ) : (
        <>
          {competition && !selectedCandidate && <p>请在上方对比两个版本，选择要检查的方案。确认前不会合并。</p>}
          {selectedCandidate && (
            <div className="wf-candidate-detail" key={selectedCandidate.candidate_id}>
              <div className="wf-candidate-detail-head">
                <div className="wf-inspector-kind">
                  <NiceIcon icon={TerminalSquare} />
                  {candidates.length === 1 ? (
                    <h3>{nodeById.get(selectedCandidate.node_id)?.title || selectedCandidate.node_id}</h3>
                  ) : (
                    <select className="nice-select" aria-label="切换候选版本" value={selectedCandidate.candidate_id}
                      onChange={e => selectCandidate(e.target.value)}>
                      {candidates.map(c => (
                        <option key={c.candidate_id} value={c.candidate_id}>
                          {nodeById.get(c.node_id)?.title || c.node_id} · v{c.version_no} · {candidateStatusLabel(c.status)}
                        </option>
                      ))}
                    </select>
                  )}
                  {candidates.length === 1 && <span className="text-muted">{candidateStatusLabel(selectedCandidate.status)}</span>}
                  {selectedCandidate.is_high_risk && <span className="text-warn">高风险</span>}
                </div>
                {onContinue && canContinue(selectedCandidate) && <button type="button" className="btn-secondary"
                  disabled={iterationBusy} onClick={() => onContinue(selectedCandidate)}>基于此版继续修改</button>}
                {canEditCandidate && selectedCandidate.ready_to_merge && (
                  <button
                    type="button"
                    className="btn-primary"
                    disabled={effectiveBusy || hasInflightMerge || isRunning}
                    onClick={() => void handleConfirmCandidateMerge(selectedCandidate)}
                  >
                    {localBusy === `merge_${selectedCandidate.candidate_id}` ? "正在处理合并…"
                      : competition ? selectedCandidate.node_id === "variant_a" ? "确认合并方案 A" : "确认合并方案 B" : "确认合并"}
                  </button>
                )}
              </div>

              <AcceptanceChecklist candidate={selectedCandidate} onRepair={repairFor(selectedCandidate)} />
              {selectedCandidate.web && (!competition || historicalVariant ? <WebResult
                key={`${selectedCandidate.candidate_id}:${selectedCandidate.candidate_head_sha}`}
                candidate={selectedCandidate} shot={screenshot} mission={activeMission.summary.mission_handle} busy={effectiveBusy} />
                : <WebInteractionEvidence candidate={selectedCandidate} />)}

              <div className="wf-candidate-results">
                <span className={selectedCandidate.gates_passed ? "text-ok" : "text-muted"}>
                  {workflowRun.gate_source === "auto" ? "自动测试" : "测试"}
                  {selectedCandidate.gates_passed ? "已通过" : selectedCandidate.gate_failure ? "未通过"
                    : nodeById.get(selectedCandidate.node_id)?.gate_policy === "defer" ? "已暂缓" : "待验证"}
                </span>
                {latestReview?.verdict === "approved" && (
                  <span className={latestReview.status === "valid" ? "text-ok" : "text-muted"}>
                    {latestReview.status === "valid" ? "审阅已通过" : "审阅已失效"} · {latestReview.reviewer_model}
                  </span>
                )}
                {!latestReview && canEditCandidate && (
                  <span className="text-muted">{
                    latestNodeRuns.some(n => n.kind === "review" && n.candidate_id === selectedCandidate.candidate_id && n.status === "running")
                      ? "审阅中…" : "待审阅"
                  }</span>
                )}
              </div>
              {canEditCandidate && selectedCandidate.protected_paths_touched.length > 0 && !selectedCandidate.protected_authorized && (
                <ProtectedPathAuthBar candidate={selectedCandidate} actions={actions} />
              )}
              {selectedCandidate.gate_failure && !selectedCandidate.gates_passed &&
                <GateFailureNotice failure={selectedCandidate.gate_failure}
                  retry={gateRetry(selectedCandidate)} />}
              {selectedCandidate.gate_failure &&
                (selectedCandidate.gate_failure.error_code === "AUTO_GATE_ENV_UNSUPPORTED" ||
                  selectedCandidate.gate_failure.error_code === "AUTO_GATE_NO_TESTS_FOUND") && (
                <p className="wf-field-hint mono">
                  候选目录已保留：{selectedCandidate.worktree_path}（分支：{selectedCandidate.branch_name}）
                </p>
              )}
              {canEditCandidate && (selectedCandidate.same_provider_review || selectedCandidate.diff_truncated) && (
                <div className="provider-warning" role="note">
                  {selectedCandidate.same_provider_review && <strong>单 Provider 同源审阅。 </strong>}
                  {selectedCandidate.diff_truncated && <strong>只审阅了部分 diff。 </strong>}
                  仅可人工确认合并。请先展开「代码变更」查看完整差异。
                </div>
              )}
              {latestReview?.unverified?.length ? <p>未验证 {latestReview.unverified.join("、")}</p> : null}
              {latestReview?.resolved_ids?.length ? <p>已解决 {latestReview.resolved_ids.join("、")}</p> : null}
              {latestReview && latestReview.verdict !== "approved" && (
                <div className="wf-review-feedback" role="status">
                  <strong>{runNodeVerdictLabel(latestReview.verdict)} · {latestReview.reviewer_model}</strong>
                  {issues.length > 0 ? (
                    <ul className="wf-review-issues-list">
                      {issues.map((issue, idx) => <li key={idx}>{issue}</li>)}
                    </ul>
                  ) : latestReview.verdict_summary && (
                    <details>
                      <summary>查看审阅摘要</summary>
                      <p>{latestReview.verdict_summary}</p>
                    </details>
                  )}
                  {pausedDiffReview && !hasInflightMerge && (
                    <div className="wf-action-buttons">
                      <button type="button" className="btn-primary" disabled={effectiveBusy}
                        onClick={() => void handleConfirmCheckpoint(
                          pausedDiffReview.node_id, pausedDiffReview.attempt_no, "rework",
                          issues.length ? issues.join("\n") : (latestReview.verdict_summary ?? ""),
                        )}>
                        再修一次
                      </button>
                    </div>
                  )}
                </div>
              )}

              <details className="wf-candidate-more wf-code-details">
                <summary>代码变更 · {selectedCandidate.files_changed.length} 个文件</summary>
                <div className="wf-run-node-sub mono tabular-nums">
                  <span>{selectedCandidate.branch_name}</span>
                  <span>基线 {selectedCandidate.target_base_commit_sha.slice(0, 10)}</span>
                  <span>提交 {selectedCandidate.candidate_head_sha.slice(0, 10)}</span>
                  <span>来源 {selectedCandidate.contributing_providers.join(", ") || "无"}</span>
                </div>
                <CandidateDiff
                  key={selectedCandidate.candidate_id}
                  candidate={selectedCandidate}
                  state={diffByCandidateId[selectedCandidate.candidate_id]}
                  onLoad={append => void loadCandidateDiff(selectedCandidate, append)}
                />
              </details>

              {canEditCandidate && (
                <details className="wf-candidate-more wf-test-details">
                  <summary>测试命令</summary>
                  <div className="wf-run-block">
                    {selectedCandidate.auto_gate_detection?.status === "ready" && (
                      <p className="wf-field-hint">{selectedCandidate.auto_gate_detection.detail}</p>
                    )}
                    <GateCommandEditor
                      baseId={`${baseId}-candidate`}
                      commands={gateCommands}
                      onChange={setGateCommands}
                      disabled={effectiveBusy}
                      toolbar={<span className="wf-field-hint">每格一个参数，保留空格和空参数。</span>}
                    />
                    <button type="button" className="btn-secondary" disabled={effectiveBusy}
                      onClick={() => void handleSaveAndRunGates(selectedCandidate.candidate_id, true)}>
                      <NiceIcon icon={Sliders} />
                      <span>{localBusy === `gates_${selectedCandidate.candidate_id}` ? "测试中…" : "保存并运行测试"}</span>
                    </button>
                  </div>
                </details>
              )}
              {canEditCandidate && (
                <CandidateReview candidate={selectedCandidate} reviewer={reviewer}
                  open={!isRunning && !pausedDiffReview && selectedCandidate.gates_passed && !selectedCandidate.ready_to_merge}
                  busy={effectiveBusy} pending={localBusy} onReview={reviewCandidate} onRebase={handleRebaseCandidate} />
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}
