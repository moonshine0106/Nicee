import type { GateFailureDto, MissionDetailDto, WorkflowCandidateDto, WorkflowNodeRunDto, WorkflowRunDetailDto } from "../../shared/types";
import { gateFailureTitle } from "./gateFailureTitle";
import type { useWorkflowActions } from "./useWorkflowActions";

export interface RunPanelProps {
  baseId: string;
  activeMission: MissionDetailDto;
  workflowRun: WorkflowRunDetailDto;
  actions: ReturnType<typeof useWorkflowActions>;
  awaitingHumanNodes: WorkflowNodeRunDto[];
  selectCandidate: (id: string) => void;
  gateRetry: (candidate?: WorkflowCandidateDto) => (() => void) | undefined;
}

export function ProtectedPathAuthBar({ candidate, actions, inNode = false }: {
  candidate: WorkflowCandidateDto;
  actions: RunPanelProps["actions"];
  inNode?: boolean;
}) {
  const { effectiveBusy, handleAuthorizeProtectedPaths } = actions;
  return <div className={inNode ? "wf-run-block wf-action-bar" : "wf-action-bar"}>
    <span className="wf-field-label">
      {inNode ? "受保护路径修改授权" : "触及受保护路径（" + candidate.protected_paths_touched.join(", ") + "）"}
    </span>
    <div className="wf-action-buttons">
      <button type="button" className="btn-primary" disabled={effectiveBusy}
        onClick={() => void handleAuthorizeProtectedPaths(candidate, true)}>
        {inNode ? "原生弹窗授权继续" : "原生弹窗授权受保护路径"}
      </button>
      <button type="button" className="btn-secondary is-danger-text" disabled={effectiveBusy}
        onClick={() => void handleAuthorizeProtectedPaths(candidate, false)}>
        {inNode ? "拒绝修改" : "拒绝"}
      </button>
    </div>
  </div>;
}

export function GateFailureNotice({ failure, retry }: { failure: GateFailureDto; retry?: () => void }) {
  return <div className="wf-run-error-block" role="status">
    <strong className="wf-field-label">{gateFailureTitle(failure.error_code)}</strong>
    <p className="wf-run-error-text">{failure.reason === "unverified_firewall_disabled" ? "当前网络的防火墙未启用，无法验证严格断网环境。" : failure.summary || failure.reason}</p>
    {failure.error_code === "QUALITY_GATE_INFRA_FAILURE" && retry && <button type="button" className="btn-secondary" onClick={retry}>重跑门禁</button>}
  </div>;
}
