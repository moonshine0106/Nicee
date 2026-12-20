import { useEffect, useRef, useState } from "react";
import type {
  BridgeErrorPayload, MissionActionResult, MissionDetailDto, MissionSummaryDto, ModelCatalogEntry,
  RecoverWorkflowWriteNodeAction, WorkflowCandidateDto, WorkflowCheckpointAction, WorkflowNodeRunDto,
} from "../../shared/types";

type ActionResult = MissionActionResult & { cancelled?: boolean };

export function useWorkflowActions(
  summary: MissionSummaryDto, busy: boolean, gateCommands: string[][],
  onDetail?: (detail: MissionDetailDto) => void, onError?: (error: BridgeErrorPayload | null) => void,
) {
  const { mission_handle, mission_id, owner_generation } = summary;
  const [localBusy, setLocalBusy] = useState<string | null>(null);
  const [checkpointComment, setCheckpointComment] = useState("");
  const effectiveBusy = busy || localBusy !== null;
  const pending = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  async function run(key: string, request: () => Promise<ActionResult>) {
    // Two clicks can arrive before React disables the controls.
    if (effectiveBusy || pending.current) return false;
    pending.current = true;
    setLocalBusy(key);
    try {
      const result = await request();
      if (!mounted.current) return false;
      if (result.cancelled) onError?.(result.error ?? null);
      else if (!result.ok) onError?.(result.error ?? { code: "INVALID_ARGS", message: "操作失败" });
      else if (result.mission) onDetail?.(result.mission);
      else onError?.(null);
      return result.ok && !result.cancelled;
    } catch (error) {
      if (mounted.current) onError?.({ code: "WORKER_UNAVAILABLE", message: String(error) });
      return false;
    } finally {
      pending.current = false;
      if (mounted.current) setLocalBusy(null);
    }
  }

  function handleSaveAndRunGates(candidate_id: string, save: boolean) {
    return run(`gates_${candidate_id}`, async () => {
      if (save) {
        const saved = await window.niceDesktop.configureWorkflowGates({ mission_handle, gate_commands: gateCommands });
        if (!mounted.current || !saved.ok) return saved;
        if (saved.mission) onDetail?.(saved.mission);
      }
      return window.niceDesktop.runWorkflowCandidateGates({ mission_handle, candidate_id });
    });
  }

  async function handleConfirmCheckpoint(
    node_id: string, attempt_no: number, action: WorkflowCheckpointAction, commentOverride?: string,
  ) {
    const comment = (commentOverride ?? checkpointComment).trim();
    const ok = await run(`checkpoint_${node_id}_${action}`, () => window.niceDesktop.confirmWorkflowCheckpoint({
      mission_handle, node_id, attempt_no, owner_generation, action, ...(comment ? { comment } : {}),
    }));
    if (ok) setCheckpointComment("");
  }

  function reviewCandidate(candidate: WorkflowCandidateDto, model?: ModelCatalogEntry) {
    if (!model) {
      onError?.({ code: "INDEPENDENT_REVIEWER_UNAVAILABLE", message: "未探测到可用审阅模型，请重新扫描 CLI。" });
      return;
    }
    return run(`rev_${candidate.candidate_id}`, () => window.niceDesktop.runWorkflowCandidateReview({
      mission_handle, candidate_id: candidate.candidate_id, reviewer_provider: model.provider,
      reviewer_model: model.native_model, reasoning_level: model.supported_reasoning_levels[0] ?? "high",
    }));
  }

  function handleConfirmCandidateMerge(candidate: WorkflowCandidateDto) {
    const s = candidate.pending_merge_confirmation;
    if (!s) return;
    return run(`merge_${candidate.candidate_id}`, () => window.niceDesktop.confirmWorkflowCandidateMerge({
      mission_handle, mission_id: s.mission_id, candidate_id: s.candidate_id, owner_generation: s.owner_generation,
      receipt_id: s.receipt_id, binding_snapshot_sha256: s.binding_snapshot_sha256,
      target_base_commit_sha: s.target_base_commit_sha, candidate_ref: s.candidate_ref,
      reviewed_candidate_sha: s.reviewed_candidate_sha, target_ref: s.target_ref,
      old_target_sha: s.old_target_sha, diff_sha256: s.diff_sha256, gate_receipt_ids_sha256: s.gate_receipt_ids_sha256,
    }));
  }

  function handleAuthorizeProtectedPaths(candidate: WorkflowCandidateDto, approved: boolean) {
    return run(`auth_${candidate.candidate_id}`, () => window.niceDesktop.authorizeWorkflowCandidateProtectedPaths({
      mission_handle, mission_id, owner_generation, candidate_id: candidate.candidate_id, approved,
      expected_candidate_head_sha: candidate.candidate_head_sha, expected_target_base_sha: candidate.target_base_commit_sha,
    }));
  }

  function handleRecoverWriteNode(node: WorkflowNodeRunDto, action: RecoverWorkflowWriteNodeAction) {
    return run(`rec_node_${node.node_id}`, () => window.niceDesktop.recoverWorkflowWriteNode({
      mission_handle, mission_id, owner_generation, node_id: node.node_id, attempt_no: node.attempt_no, action,
    }));
  }

  function handleResolveConflict(node_id: string, action: "pick_candidate" | "abort_node", candidate_id?: string) {
    return run(`conf_${node_id}`, () => window.niceDesktop.resolveWorkflowConflict({
      mission_handle, node_id, action, ...(candidate_id ? { candidate_id } : {}),
    }));
  }

  function handleResumeQuotaNode(node_id: string, attempt_no: number, clear_cooldown: boolean) {
    return run(`quota_${node_id}`, () => window.niceDesktop.resumeWorkflowQuotaNode({
      mission_handle, node_id, attempt_no, owner_generation, clear_cooldown,
    }));
  }

  return {
    localBusy, effectiveBusy, checkpointComment, setCheckpointComment, handleConfirmCheckpoint,
    handleAuthorizeProtectedPaths, handleSaveAndRunGates, handleRebaseCandidate: (candidate_id: string) =>
      run(`rebase_${candidate_id}`, () => window.niceDesktop.rebaseWorkflowCandidate({ mission_handle, candidate_id })),
    handleConfirmCandidateMerge, handleRecoverWriteNode, handleResolveConflict, handleResumeQuotaNode, reviewCandidate,
  };
}
