import { useMemo } from "react";
import { Play } from "reicon-react";
import type { GateFailureDto, WorkflowNodeDto, WorkflowNodeRunDto } from "../../shared/types";
import { isL2GatePauseNode, isL2ReviewBlock } from "../../state/missionAttention";
import { NodeOutput, type useNodeOutputs } from "./WorkflowOutput";
import { NodeRecovery } from "./NodeRecovery";
import { canRestartModel } from "../../shared/modelActivity";
import { NiceIcon } from "../ui/NiceIcon";
import { NODE_KIND_ICON, NODE_KIND_LABEL } from "./nodeKinds";
import { runNodeStatusLabel, runNodeVerdictLabel, runStatusDotClass } from "../../shared/runStatus";
import { GateFailureNotice, ProtectedPathAuthBar, type RunPanelProps } from "./RunControls";

interface RunNodeInspectorProps extends RunPanelProps {
  selectedSpec: WorkflowNodeDto | null;
  selectedRun: WorkflowNodeRunDto | null;
  nodeRunById: Map<string, WorkflowNodeRunDto>;
  outputs: ReturnType<typeof useNodeOutputs>;
  inspectNode: (id: string) => void;
}

export function RunNodeInspector({
  baseId, activeMission, workflowRun, actions, awaitingHumanNodes, selectCandidate, gateRetry,
  selectedSpec, selectedRun, nodeRunById, outputs, inspectNode,
}: RunNodeInspectorProps) {
  const { effectiveBusy, checkpointComment, setCheckpointComment, handleConfirmCheckpoint,
    handleRecoverWriteNode, handleResolveConflict, handleResumeQuotaNode } = actions;
  const graph = workflowRun.snapshot;
  const nodeCandidate = workflowRun.candidates?.find(c => c.candidate_id === selectedRun?.candidate_id);
  const nodeGateCode = selectedRun?.error_code;
  const isNodeGateBlock = isL2GatePauseNode(selectedRun);
  const nodeGateFailure: GateFailureDto | null = !isNodeGateBlock || nodeCandidate?.gates_passed ? null
    : nodeCandidate?.gate_failure ?? (
      (nodeGateCode === "QUALITY_GATE_INFRA_FAILURE" ||
        nodeGateCode === "QUALITY_GATE_CODE_FAILURE" ||
        nodeGateCode === "AUTO_GATE_ENV_UNSUPPORTED" ||
        nodeGateCode === "AUTO_GATE_NO_TESTS_FOUND")
      ? { error_code: nodeGateCode, category: "", reason: String(selectedRun?.output_json?.l2_failure_reason ?? ""),
          summary: String(selectedRun?.output_json?.l2_failure_summary || selectedRun?.error_message || "") }
      : null);
  const declaredUpstreamNodes = useMemo(() => graph.edges
    .filter(e => e.target_node_id === selectedSpec?.node_id)
    .map(e => graph.nodes.find(n => n.node_id === e.source_node_id))
    .filter((n): n is WorkflowNodeDto => Boolean(n)), [graph, selectedSpec]);
  const candidateReview = selectedSpec?.kind === "review" && selectedSpec.review_target === "candidate_diff";
  const retryL2Review = candidateReview && isL2ReviewBlock(selectedRun?.error_code);
  const retryTimedOutReview = selectedSpec?.kind === "review" && selectedRun?.error_code === "REVIEW_TIMEOUT";
  const restartModel = canRestartModel(selectedRun?.error_code);
  const retryEvidence = candidateReview && selectedRun?.error_code === "REVIEW_UNVERIFIED";
  const microCheckpoint = workflowRun.iteration?.route === "micro" && selectedSpec?.kind === "execute"
    && selectedSpec.pause_after_complete && !selectedRun?.error_code;
  const blockedReview = !retryEvidence && !retryTimedOutReview && !retryL2Review && selectedRun?.review_verdict !== "approved" &&
    (candidateReview || ["REVIEW_REASON_CONFLICT", "REVIEW_UNVERIFIED"].includes(selectedRun?.error_code ?? "") ||
      (selectedSpec?.review_target === "plan" && graph.nodes.some(n => n.execution_mode === "modify_code")));

  const endCheckpoint = selectedSpec && selectedRun && (
    <button type="button" className="btn-secondary is-danger-text" disabled={effectiveBusy}
      onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}>
      <span>结束并保留版本</span>
    </button>
  );

  return (
    <aside className="wf-run-inspector" data-kind={selectedSpec?.kind} aria-label="节点运行详情">
      {selectedSpec && selectedRun ? (
        <div className="wf-run-inspector-grid">
          <div className="wf-run-inspector-meta">
            <div className="wf-run-inspector-head">
              <div className="wf-inspector-kind">
                <span className="wf-node-kind-icon">
                  <NiceIcon icon={NODE_KIND_ICON[selectedSpec.kind]} />
                </span>
                <h3>{selectedSpec.title}</h3>
              </div>
              <span className="wf-run-state-inline tabular-nums">
                <span className={runStatusDotClass(selectedRun.status)} aria-hidden="true" />
                <span>{runNodeStatusLabel(selectedRun.status)}</span>
              </span>
            </div>

            <div className="wf-run-node-sub tabular-nums">
              <span className="text-muted">{NODE_KIND_LABEL[selectedSpec.kind]}</span>
              {selectedRun.attempt_no > 1 && (
                <span className="wf-node-badge-defer">第 {selectedRun.attempt_no} 轮</span>
              )}
              <span className="mono">
                {[selectedRun.provider, selectedRun.native_model || selectedSpec.model.native_model].filter(Boolean).join(" / ")}
              </span>
              <span className="text-muted">{selectedRun.reasoning_level}</span>
            </div>

            {selectedRun.status === "running" && selectedRun.conflict_info?.review_timeout_retry === true && (
              <p role="status" className="text-muted">上次审阅超时，正在重新审阅同一版代码…</p>
            )}
            {nodeCandidate && (
              <div className="run-delivery">
                <button type="button" className="btn-inline-link" onClick={() => selectCandidate(nodeCandidate.candidate_id)}>
                  查看成果 · {nodeCandidate.files_changed.length} 个变更文件
                </button>
                <span className={nodeCandidate.gates_passed ? "text-ok" : nodeCandidate.gate_failure ? "text-err" : "text-muted"}>
                  {nodeCandidate.gates_passed ? "门禁已通过" : nodeCandidate.gate_failure ? "门禁未通过" : "门禁待验证"}
                </span>
              </div>
            )}
            {selectedRun.status === "awaiting_human" && selectedRun.error_code === "PROVIDER_QUOTA_EXHAUSTED" && (
              <div className="wf-checkpoint-box" role="region" aria-label="配额或预算暂停恢复">
                <span className="wf-field-label">配额 / 预算暂停（需重新核验后继续）</span>
                <p className="wf-run-error-text">
                  {selectedRun.error_message || "该节点因 Provider 配额不足、限流冷却或任务预算限制而暂停。"}
                </p>
                {activeMission.budget_summary && (
                  <p className="text-muted tabular-nums">
                    已用调用：{activeMission.budget_summary.effective_used_calls} 次（已结算{" "}
                    {activeMission.budget_summary.settled_calls} / 已退还{" "}
                    {activeMission.budget_summary.refunded_calls}）
                  </p>
                )}
                <div className="wf-checkpoint-actions">
                  <button type="button" className="btn-primary-pill" disabled={effectiveBusy}
                    onClick={() => void handleResumeQuotaNode(selectedSpec.node_id, selectedRun.attempt_no, false)}>
                    <NiceIcon icon={Play} />
                    <span>重新核验配额并恢复</span>
                  </button>
                  <button type="button" className="btn-secondary" disabled={effectiveBusy}
                    onClick={() => void handleResumeQuotaNode(selectedSpec.node_id, selectedRun.attempt_no, true)}>
                    <span>清除冷却并重试</span>
                  </button>
                  {endCheckpoint}
                </div>
              </div>
            )}

            {selectedRun.status === "awaiting_human" && !isNodeGateBlock && selectedRun.error_code !== "PROVIDER_QUOTA_EXHAUSTED" && (
              <div className="wf-checkpoint-box" role="region" aria-label="人工确认检查点">
                <span className="wf-field-label">{restartModel ? "模型调用已暂停" : retryTimedOutReview ? "审阅已暂停" : "等待人工确认"}</span>
                <p className="wf-run-error-text">
                  {microCheckpoint ? "微调和测试已完成。可以先检查本版，也可以继续独立审阅。审阅通过后仍需确认合并。"
                    : selectedRun.error_message || "请审阅节点输出和暂停原因，再选择处理方式。"}
                </p>
                {!retryTimedOutReview && !restartModel && <textarea
                  className="nice-textarea"
                  rows={2}
                  maxLength={2000}
                  placeholder="可选：补充审阅备注或打回修改要求"
                  value={checkpointComment}
                  onChange={(e) => setCheckpointComment(e.target.value)}
                />}
                {retryL2Review && <p>请在「候选与合并」运行门禁。通过后若仍暂停，可在这里重新启动审阅。</p>}
                {retryEvidence && <p>可让审阅模型重新核对当前版本，复用已通过的测试。确认需要改代码时，再填写修改要求并点「再修一次」。</p>}
                {blockedReview && candidateReview && <p>候选审阅尚未通过。请在「候选与合并」中检查门禁和正式审阅结果，不能手动确认完成。</p>}
                {blockedReview && !candidateReview && <p>审阅尚未通过，请核对阻断项和未验证项。</p>}
                <div className="wf-checkpoint-actions">
                  {!blockedReview && (
                    <button type="button" className="btn-primary-pill" disabled={effectiveBusy || (retryL2Review && !workflowRun.gate_commands?.length)}
                      onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "continue")}>
                      <NiceIcon icon={Play} />
                      <span>{restartModel ? "重新运行此节点" : microCheckpoint ? "继续独立审阅 · 预计 1 次" : retryEvidence ? "重新审阅并补证" : retryTimedOutReview ? "继续审阅" : retryL2Review ? "重新核验并启动审阅" : graph.edges.some((e) => e.source_node_id === selectedSpec.node_id) ? "确认并继续下游" : "确认完成"}</span>
                    </button>
                  )}
                  {!retryTimedOutReview && selectedSpec.kind === "review" &&
                    (selectedSpec.rework_target_node_id ||
                      (selectedSpec.review_target === "candidate_diff" && Boolean(selectedRun.candidate_id))) && (
                    <button type="button" className="btn-secondary" disabled={effectiveBusy}
                      onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "rework")}>
                      <span>再修一次</span>
                    </button>
                  )}
                  {endCheckpoint}
                </div>
              </div>
            )}

            {awaitingHumanNodes.length > 0 && selectedRun.status !== "awaiting_human" && (
              <div className="warning-banner" role="status">
                节点「{awaitingHumanNodes[0].title}」正在等待人工确认。
                <button type="button" className="btn-inline-link"
                  onClick={() => inspectNode(awaitingHumanNodes[0].node_id)}>
                  立即查看并确认
                </button>
              </div>
            )}

            {selectedRun.review_verdict && (
              <div className="wf-run-verdict-row">
                <span className="wf-field-label">审阅结论</span>
                <span className={`wf-verdict-text is-${selectedRun.review_verdict}`}>
                  {runNodeVerdictLabel(selectedRun.review_verdict)}
                </span>
              </div>
            )}

            {nodeGateFailure && <GateFailureNotice failure={nodeGateFailure}
              retry={gateRetry(nodeCandidate)} />}
            {isNodeGateBlock && nodeCandidate?.gates_passed && <div className="wf-run-block">
              <span role="status">当前候选已通过门禁。</span>
              {selectedRun.status === "awaiting_human" && selectedSpec.kind === "execute" && nodeGateCode !== "QUALITY_GATE_FAILED" &&
                selectedRun.candidate_head_sha === nodeCandidate.candidate_head_sha && nodeCandidate.status === "active" && (
                <button type="button" className="btn-secondary" disabled={effectiveBusy}
                  onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "continue")}>
                  继续流程
                </button>
              )}
            </div>}
            {isNodeGateBlock && selectedRun.status === "awaiting_human" && !nodeCandidate?.gates_passed &&
              (nodeGateCode === "L2_SELF_HEAL_EXHAUSTED" || nodeGateCode === "QUALITY_GATE_CODE_FAILURE") && (
                <button type="button" className="btn-secondary" disabled={effectiveBusy}
                  onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "rework")}>再修一次</button>
              )}
            {isNodeGateBlock && selectedRun.status === "awaiting_human" && (
              <button type="button" className="btn-secondary is-danger-text" disabled={effectiveBusy}
                onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}>结束并保留版本</button>
            )}
            {selectedRun.error_message && !retryTimedOutReview && !retryEvidence && !nodeGateFailure && !(isNodeGateBlock && nodeCandidate?.gates_passed) && (
              <div className="wf-run-error-block" role="status">
                <span className="wf-field-label">
                  错误信息{selectedRun.error_code ? ` (${selectedRun.error_code})` : ""}
                </span>
                <p className="wf-run-error-text">{selectedRun.error_message}</p>
              </div>
            )}

            {(selectedRun.worktree_path || selectedRun.candidate_id) && (
              <details className="run-sources">
                <summary className="wf-field-label">分支与提交信息</summary>
                <div className="wf-run-node-sub tabular-nums">
                  {selectedRun.candidate_branch && <span className="mono">{selectedRun.candidate_branch}</span>}
                  {selectedRun.target_base_commit_sha && (
                    <span className="mono text-muted">目标基线 {selectedRun.target_base_commit_sha.slice(0, 8)}</span>
                  )}
                  {selectedRun.worktree_start_commit_sha && (
                    <span className="mono text-muted">起点 {selectedRun.worktree_start_commit_sha.slice(0, 8)}</span>
                  )}
                  {selectedRun.candidate_head_sha && (
                    <span className="mono text-muted">提交 {selectedRun.candidate_head_sha.slice(0, 8)}</span>
                  )}
                </div>
                {selectedRun.candidate_id && (
                  <button type="button" className="btn-inline-link" onClick={() => selectCandidate(selectedRun.candidate_id!)}>
                    查看候选详情 →
                  </button>
                )}
              </details>
            )}

            {selectedRun.status === "awaiting_approval" && selectedRun.candidate_id && nodeCandidate && (
              <ProtectedPathAuthBar candidate={nodeCandidate} actions={actions} inNode />
            )}

            <NodeRecovery run={selectedRun} busy={effectiveBusy} onConflict={handleResolveConflict} onRecover={handleRecoverWriteNode} />

            <details className="run-sources">
              <summary className="wf-field-label">
                上游输入来源 ({selectedRun.input_sources.length}
                {declaredUpstreamNodes.length > 0 ? ` / ${declaredUpstreamNodes.length}` : ""})
              </summary>
              {selectedRun.input_sources.length === 0 ? (
                declaredUpstreamNodes.length === 0 ? (
                  <p className="text-muted">无上游节点，从任务目标起点运行</p>
                ) : (
                  <>
                    <p className="text-muted">
                      {selectedRun.status === "blocked"
                        ? `已配置 ${declaredUpstreamNodes.length} 个上游依赖，因上游未产出而未收到输入：`
                        : `已配置 ${declaredUpstreamNodes.length} 个上游依赖，尚未收到上游输出：`}
                    </p>
                    <ul className="wf-source-list">
                      {declaredUpstreamNodes.map((upNode) => {
                        const upRun = nodeRunById.get(upNode.node_id);
                        const upStatus = upRun?.status ?? "pending";
                        return (
                          <li className="wf-source-item" key={upNode.node_id}>
                            <div className="wf-source-head">
                              <button type="button" className="btn-inline-link"
                                onClick={() => inspectNode(upNode.node_id)}>
                                {upNode.title}
                              </button>
                              <span className="wf-run-state-inline tabular-nums">
                                <span className={runStatusDotClass(upStatus)} aria-hidden="true" />
                                <span>{runNodeStatusLabel(upStatus)}</span>
                              </span>
                            </div>
                            {upRun?.error_message && (
                              <p className="wf-run-error-text">{upRun.error_message}</p>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  </>
                )
              ) : (
                <ul className="wf-source-list">
                  {selectedRun.input_sources.map((src) => {
                    const verdict = runNodeVerdictLabel(src.review_verdict);
                    return (
                      <li className="wf-source-item" key={src.source_node_id}>
                        <div className="wf-source-head">
                          <span className="wf-source-title">{src.title}</span>
                          {verdict && <span className="text-muted">{verdict}</span>}
                        </div>
                        {src.summary && <p className="wf-source-summary">{src.summary}</p>}
                      </li>
                    );
                  })}
                </ul>
              )}
            </details>
          </div>

          <NodeOutput id={baseId + "-output"} run={selectedRun} review={candidateReview} outputs={outputs} />
        </div>
      ) : (
        <p className="text-muted">{selectedSpec ? selectedSpec.title + " · 尚未开始" : "暂无节点"}</p>
      )}
    </aside>
  );
}
