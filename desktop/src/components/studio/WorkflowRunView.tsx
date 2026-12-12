import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BranchUp, Clock, Layers, Layout, Play, ShieldCheck, Sliders, StopCircle, TerminalSquare } from "reicon-react";
import type {
  BridgeErrorPayload,
  GateFailureDto,
  MissionDetailDto,
  MissionEventDto,
  MissionRecoveryRequest,
  ModelCatalogEntry,
  WorkflowCandidateDto,
  WorkflowCheckpointAction,
  WorkflowNodeRunDto,
  WorkflowRunDetailDto,
} from "../../shared/types";
import { getTerminalWorkflowNodes, validateWorkflowGraph } from "../../shared/workflowGraph";
import { isClosedRun } from "../../shared/taskBill";
import { isL2GatePauseNode, isL2ReviewBlock, type AttentionTarget } from "../../state/missionAttention";
import { nodeOutputKey, readNodeOutput } from "../../state/nodeOutput";
import { GateCommandEditor } from "./GateCommandEditor";
import { ModelSpeechFeed } from "./ModelSpeechFeed";
import { CandidateDiff, matchesCandidate, type DiffState } from "./CandidateDiff";
import { StudioNotice } from "../ui/StudioNotice";
import { TaskBill } from "./TaskBill";
import { NiceIcon } from "../ui/NiceIcon";
import {
  NODE_KIND_ICON,
  NODE_KIND_LABEL,
  runNodeStatusLabel,
  runNodeVerdictLabel,
  WorkflowCanvas,
} from "./WorkflowCanvas";

interface WorkflowRunViewProps {
  attentionTarget?: AttentionTarget | null;
  onLocalBusyChange?: (busy: boolean) => void;
  baseId: string;
  activeMission: MissionDetailDto;
  workflowRun: WorkflowRunDetailDto;
  catalog?: ModelCatalogEntry[];
  liveEvents: MissionEventDto[];
  isBusy: boolean;
  onRecoverMission: (req: MissionRecoveryRequest) => Promise<void>;
  onWorkflowDetailUpdated?: (detail: MissionDetailDto) => void;
  onWorkflowActionError?: (error: BridgeErrorPayload | null) => void;
}

function runStatusDotClass(status: string): string {
  switch (status) {
    case "running":
      return "status-dot is-accent";
    case "completed":
    case "merged":
    case "ready_to_merge":
      return "status-dot is-ok";
    case "failed":
    case "paused_conflict":
      return "status-dot is-err";
    case "blocked":
    case "ready":
    case "awaiting_approval":
    case "awaiting_human":
    case "paused_unknown":
    case "paused_for_human":
      return "status-dot is-warn";
    default:
      return "status-dot is-idle";
  }
}

function overallRunLabel(status: string): string {
  switch (status) {
    case "running":
      return "运行中";
    case "paused_for_human":
      return "需人工介入";
    case "completed":
      return "已完成";
    case "failed":
      return "已失败";
    case "cancelled":
      return "已停止";
    default:
      return status;
  }
}

function candidateStatusLabel(status: string): string {
  switch (status) {
    case "active":
      return "已保存候选";
    case "ready_to_merge":
      return "就绪可合并";
    case "merged":
      return "已合并";
    case "superseded":
      return "已被 Rebase 取代";
    case "cleaned":
      return "已清理/拒绝";
    default:
      return status;
  }
}

function reviewMatchesCandidate(candidate: WorkflowCandidateDto, run: WorkflowRunDetailDto): boolean {
  const review = candidate.reviews.at(-1);
  return !!review && review.status === "valid" && !review.invalidation_reason &&
    (candidate.status === "active" || candidate.status === "ready_to_merge") &&
    candidate.mission_id === run.mission_id &&
    (review.mission_id === undefined || review.mission_id === candidate.mission_id) &&
    (review.candidate_id === undefined || review.candidate_id === candidate.candidate_id) &&
    (review.gate_commands_sha256 === undefined || review.gate_commands_sha256 === run.gate_commands_sha256) &&
    review.candidate_head_sha === candidate.candidate_head_sha &&
    review.target_base_commit_sha === candidate.target_base_commit_sha &&
    review.target_head_sha_at_review === candidate.target_base_commit_sha &&
    review.diff_sha256 === candidate.diff_sha256;
}

function gateFailureTitle(code: GateFailureDto["error_code"]): string {
  switch (code) {
    case "QUALITY_GATE_INFRA_FAILURE":
      return "门禁环境未就绪";
    case "AUTO_GATE_ENV_UNSUPPORTED":
      return "运行环境不支持自动验证（候选已保留）";
    case "AUTO_GATE_NO_TESTS_FOUND":
      return "未发现自动化测试（候选已保留）";
    default:
      return "测试未通过";
  }
}

function GateFailureNotice({ failure, retry }: { failure: GateFailureDto; retry?: () => void }) {
  return <div className="wf-run-error-block" role="status">
    <strong className="wf-field-label">{gateFailureTitle(failure.error_code)}</strong>
    <p className="wf-run-error-text">{failure.reason === "unverified_firewall_disabled" ? "当前网络的防火墙未启用，无法验证严格断网环境。" : failure.summary || failure.reason}</p>
    {retry && <button type="button" className="btn-secondary" onClick={retry}>重跑门禁</button>}
  </div>;
}

function RunDuration({ start, end }: { start: string; end?: string }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (end !== undefined) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [end]);
  const seconds = Math.floor(((end === undefined ? now : Date.parse(end)) - Date.parse(start)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  const time = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  return <span className="run-duration" title="自创建起的耗时，含等待时间">
    <NiceIcon icon={Clock} />{time.map(n => String(n).padStart(2, "0")).join(":")}
  </span>;
}

export function WorkflowRunView({
  attentionTarget,
  onLocalBusyChange,
  baseId,
  activeMission,
  workflowRun,
  catalog = [],
  liveEvents,
  isBusy,
  onRecoverMission,
  onWorkflowDetailUpdated,
  onWorkflowActionError,
}: WorkflowRunViewProps) {
  const graph = workflowRun.snapshot;
  const validation = useMemo(() => validateWorkflowGraph(graph), [graph]);
  const terminalNodes = useMemo(() => getTerminalWorkflowNodes(graph), [graph]);

  const nodeById = useMemo(
    () => new Map(graph.nodes.map((node) => [node.node_id, node])),
    [graph.nodes],
  );

  const nodeRunById = useMemo(() => {
    const map = new Map<string, WorkflowNodeRunDto>();
    for (const nr of workflowRun.nodes) {
      const previous = map.get(nr.node_id);
      if (!previous || nr.attempt_no > previous.attempt_no) map.set(nr.node_id, nr);
    }
    return map;
  }, [workflowRun.nodes]);

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [inspectorView, setInspectorView] = useState<"node" | "candidates" | "terminals" | "events">("node");
  const [fullOutputsByKey, setFullOutputsByKey] = useState<
    Record<string, { text: string; loading: boolean; error?: string }>
  >({});
  const gateBusy = useRef(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [localBusy, setLocalBusy] = useState<string | null>(null);
  const [selectedCandidateId, setSelectedCandidateId] = useState<string | null>(null);
  const [diffByCandidateId, setDiffByCandidateId] = useState<
    Record<string, DiffState>
  >({});
  const [gateCommands, setGateCommands] = useState<string[][]>(() => (workflowRun.gate_commands ?? []).map(g => g.argv));
  const [reviewerModelChoice, setReviewerModelChoice] = useState<string>("");
  const [checkpointComment, setCheckpointComment] = useState<string>("");

  const candidates = workflowRun.candidates ?? [];
  const selectedCandidate: WorkflowCandidateDto | null = useMemo(
    () => candidates.find((c) => c.candidate_id === selectedCandidateId) ?? candidates[0] ?? null,
    [candidates, selectedCandidateId],
  );
  const hasInflightMerge = useMemo(
    () =>
      candidates.some(
        (c) =>
          Boolean(c.has_inflight_merge) ||
          c.merge_authorizations.some((a) => a.status === "executing_git" || a.status === "ref_landed"),
      ),
    [candidates],
  );

  useEffect(() => {
    if (candidates.length > 0 && !candidates.some((c) => c.candidate_id === selectedCandidateId)) {
      setSelectedCandidateId(candidates[0].candidate_id);
    }
  }, [candidates, selectedCandidateId]);

  useEffect(() => {
    setGateCommands((workflowRun.gate_commands ?? []).map(g => g.argv));
  }, [workflowRun.mission_id, workflowRun.gate_commands]);

  const effectiveBusy = isBusy || localBusy !== null;

  const applyActionResult = useCallback(
    (res: { ok: boolean; cancelled?: boolean; mission?: MissionDetailDto; error?: BridgeErrorPayload }) => {
      if (res.cancelled) {
        onWorkflowActionError?.(res.error ?? null);
        return;
      }
      if (!res.ok) {
        onWorkflowActionError?.(res.error ?? { code: "INVALID_ARGS", message: "操作失败" });
        return;
      }
      if (res.mission) {
        onWorkflowDetailUpdated?.(res.mission);
      } else {
        onWorkflowActionError?.(null);
      }
    },
    [onWorkflowActionError, onWorkflowDetailUpdated],
  );

  const loadCandidateDiff = useCallback(
    async (candidate: WorkflowCandidateDto, append: boolean) => {
      const id = candidate.candidate_id;
      const existing = diffByCandidateId[id];
      if (existing?.loading) return;
      let offset = 0;
      if (append) {
        if (!existing?.page || !matchesCandidate(existing.page, candidate) ||
            !existing.page.has_more || existing.page.next_offset == null) return;
        offset = existing.page.next_offset;
      }
      const update = (value: DiffState) => setDiffByCandidateId(cur => ({ ...cur, [id]: value }));
      const prefix = append ? existing.text : "";
      update({ page: append ? existing.page : undefined, text: prefix, loading: true });
      try {
        const res = await window.niceDesktop.getWorkflowCandidateDiff({
          mission_handle: activeMission.summary.mission_handle,
          candidate_id: id,
          offset_chars: offset,
          limit_chars: 60_000,
        });
        const page = res.page;
        // The worker counts Unicode code points, while JS string.length counts UTF-16 units.
        const end = offset + Array.from(page?.diff_chunk ?? "").length;
        if (!res.ok || !page || !matchesCandidate(page, candidate) || page.offset_chars !== offset ||
          (page.has_more ? page.next_offset !== end || end <= offset || end >= page.total_chars :
            page.next_offset != null || end !== page.total_chars) ||
          (append && page.total_chars !== existing.page?.total_chars)) {
          update({ text: "", loading: false, error: res.error?.message ?? "Diff 已变化或不可用，请重新加载。" });
          return;
        }
        update({ page, text: prefix + page.diff_chunk, loading: false });
      } catch {
        update({ text: "", loading: false, error: "读取失败，请检查工作区连接后重试。" });
      }
    },
    [activeMission.summary.mission_handle, diffByCandidateId],
  );

  const handleAuthorizeProtectedPaths = useCallback(
    async (cand: WorkflowCandidateDto, approved: boolean) => {
      if (typeof window.niceDesktop?.authorizeWorkflowCandidateProtectedPaths !== "function") return;
      setLocalBusy(`auth_${cand.candidate_id}`);
      try {
        const res = await window.niceDesktop.authorizeWorkflowCandidateProtectedPaths({
          mission_handle: activeMission.summary.mission_handle,
          mission_id: activeMission.summary.mission_id,
          candidate_id: cand.candidate_id,
          owner_generation: activeMission.summary.owner_generation,
          approved,
          expected_candidate_head_sha: cand.candidate_head_sha,
          expected_target_base_sha: cand.target_base_commit_sha,
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary, applyActionResult],
  );

  const handleSaveAndRunGates = useCallback(
    async (candidateId: string, saveFirst: boolean) => {
      if (gateBusy.current || effectiveBusy) return;
      gateBusy.current = true;
      setLocalBusy(`gates_${candidateId}`);
      try {
        if (saveFirst && typeof window.niceDesktop?.configureWorkflowGates === "function") {
          const cfgRes = await window.niceDesktop.configureWorkflowGates({
            mission_handle: activeMission.summary.mission_handle,
            gate_commands: gateCommands,
          });
          if (!mounted.current) return;
          if (!cfgRes.ok) {
            applyActionResult(cfgRes);
            return;
          }
          if (cfgRes.mission) onWorkflowDetailUpdated?.(cfgRes.mission);
        }
        if (typeof window.niceDesktop?.runWorkflowCandidateGates === "function") {
          const runRes = await window.niceDesktop.runWorkflowCandidateGates({
            mission_handle: activeMission.summary.mission_handle,
            candidate_id: candidateId,
          });
          if (mounted.current) applyActionResult(runRes);
        }
      } catch (error) {
        if (mounted.current) onWorkflowActionError?.({ code: "WORKER_UNAVAILABLE", message: String(error) });
      } finally {
        gateBusy.current = false;
        if (mounted.current) setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, applyActionResult, effectiveBusy, gateCommands, onWorkflowDetailUpdated, onWorkflowActionError],
  );

  const pickPreferredReviewer = useCallback(
    (cand: WorkflowCandidateDto | null): ModelCatalogEntry | undefined => {
      if (!cand) return undefined;
      const eligible = cand.eligible_reviewer_providers;
      const eligibleCatalog = catalog.filter((m) => m.available && eligible.includes(m.provider));
      if (eligibleCatalog.length === 0) return undefined;
      const diffReviewNode = graph.nodes.find((n) => n.kind === "review" && n.review_target === "candidate_diff");
      if (diffReviewNode) {
        const nodeMatch = eligibleCatalog.find(
          (m) => m.provider === diffReviewNode.model.provider && m.native_model === diffReviewNode.model.native_model,
        );
        if (nodeMatch) return nodeMatch;
      }
      const contrib = new Set(cand.contributing_providers);
      return (
        eligibleCatalog.find((m) => m.provider === "codex" && !contrib.has(m.provider)) ??
        eligibleCatalog.find((m) => m.provider === "codex") ??
        eligibleCatalog.find((m) => !contrib.has(m.provider)) ??
        eligibleCatalog[0]
      );
    },
    [catalog, graph.nodes],
  );

  useEffect(() => {
    if (!selectedCandidate) return;
    const eligible = selectedCandidate.eligible_reviewer_providers;
    const eligibleCatalog = catalog.filter((m) => m.available && eligible.includes(m.provider));
    const currentValid = eligibleCatalog.some((m) => `${m.provider}:${m.native_model}` === reviewerModelChoice);
    if (!currentValid) {
      const preferred = pickPreferredReviewer(selectedCandidate);
      if (preferred) {
        setReviewerModelChoice(`${preferred.provider}:${preferred.native_model}`);
      }
    }
  }, [catalog, pickPreferredReviewer, reviewerModelChoice, selectedCandidate]);

  const handleRunIndependentReview = useCallback(
    async (cand: WorkflowCandidateDto) => {
      if (typeof window.niceDesktop?.runWorkflowCandidateReview !== "function") return;
      const eligible = cand.eligible_reviewer_providers;
      const eligibleCatalog = catalog.filter((m) => m.available && eligible.includes(m.provider));
      const chosen =
        eligibleCatalog.find((m) => `${m.provider}:${m.native_model}` === reviewerModelChoice) ??
        pickPreferredReviewer(cand) ??
        eligibleCatalog[0];
      if (!chosen) {
        onWorkflowActionError?.({
          code: "INDEPENDENT_REVIEWER_UNAVAILABLE",
          message: "未探测到可用审阅模型，请重新扫描 CLI。",
        });
        return;
      }
      setLocalBusy(`rev_${cand.candidate_id}`);
      try {
        const res = await window.niceDesktop.runWorkflowCandidateReview({
          mission_handle: activeMission.summary.mission_handle,
          candidate_id: cand.candidate_id,
          reviewer_provider: chosen.provider,
          reviewer_model: chosen.native_model,
          reasoning_level: chosen.supported_reasoning_levels[0] ?? "high",
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, applyActionResult, catalog, onWorkflowActionError, pickPreferredReviewer, reviewerModelChoice],
  );

  const handleRebaseCandidate = useCallback(
    async (candidateId: string) => {
      if (typeof window.niceDesktop?.rebaseWorkflowCandidate !== "function") return;
      setLocalBusy(`rebase_${candidateId}`);
      try {
        const res = await window.niceDesktop.rebaseWorkflowCandidate({
          mission_handle: activeMission.summary.mission_handle,
          candidate_id: candidateId,
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, applyActionResult],
  );

  const handleConfirmCandidateMerge = useCallback(
    async (cand: WorkflowCandidateDto) => {
      if (!cand.pending_merge_confirmation || typeof window.niceDesktop?.confirmWorkflowCandidateMerge !== "function") {
        return;
      }
      setLocalBusy(`merge_${cand.candidate_id}`);
      try {
        const s = cand.pending_merge_confirmation;
        const res = await window.niceDesktop.confirmWorkflowCandidateMerge({
          mission_handle: activeMission.summary.mission_handle,
          mission_id: s.mission_id,
          candidate_id: s.candidate_id,
          owner_generation: s.owner_generation,
          receipt_id: s.receipt_id,
          binding_snapshot_sha256: s.binding_snapshot_sha256,
          target_base_commit_sha: s.target_base_commit_sha,
          candidate_ref: s.candidate_ref,
          reviewed_candidate_sha: s.reviewed_candidate_sha,
          target_ref: s.target_ref,
          old_target_sha: s.old_target_sha,
          diff_sha256: s.diff_sha256,
          gate_receipt_ids_sha256: s.gate_receipt_ids_sha256,
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, applyActionResult],
  );

  const handleRecoverWriteNode = useCallback(
    async (
      nodeRun: WorkflowNodeRunDto,
      action: "adopt_committed_candidate" | "commit_and_continue" | "retry_clean" | "abort",
    ) => {
      if (typeof window.niceDesktop?.recoverWorkflowWriteNode !== "function") return;
      setLocalBusy(`rec_node_${nodeRun.node_id}`);
      try {
        const res = await window.niceDesktop.recoverWorkflowWriteNode({
          mission_handle: activeMission.summary.mission_handle,
          mission_id: activeMission.summary.mission_id,
          owner_generation: activeMission.summary.owner_generation,
          node_id: nodeRun.node_id,
          attempt_no: nodeRun.attempt_no,
          action,
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary, applyActionResult],
  );

  const handleResolveConflict = useCallback(
    async (nodeId: string, action: "pick_candidate" | "abort_node", candidateId?: string) => {
      if (typeof window.niceDesktop?.resolveWorkflowConflict !== "function") return;
      setLocalBusy(`conf_${nodeId}`);
      try {
        const res = await window.niceDesktop.resolveWorkflowConflict({
          mission_handle: activeMission.summary.mission_handle,
          node_id: nodeId,
          action,
          ...(candidateId ? { candidate_id: candidateId } : {}),
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, applyActionResult],
  );

  const handleResumeQuotaNode = useCallback(
    async (nodeId: string, attemptNo: number, clearCooldown: boolean) => {
      if (typeof window.niceDesktop?.resumeWorkflowQuotaNode !== "function") return;
      setLocalBusy(`quota_${nodeId}`);
      try {
        const res = await window.niceDesktop.resumeWorkflowQuotaNode({
          mission_handle: activeMission.summary.mission_handle,
          node_id: nodeId,
          attempt_no: attemptNo,
          owner_generation: activeMission.summary.owner_generation,
          clear_cooldown: clearCooldown,
        });
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [activeMission.summary.mission_handle, activeMission.summary.owner_generation, applyActionResult],
  );

  // Follow the active node until the user selects a specific one.
  const latestNodeRuns = useMemo(() => Array.from(nodeRunById.values()), [nodeRunById]);
  const currentNode = latestNodeRuns.find(n => ["awaiting_human", "awaiting_approval", "paused_conflict", "paused_unknown"].includes(n.status))
    ?? latestNodeRuns.find(n => n.status === "running")
    ?? latestNodeRuns.find(n => n.status === "failed")
    ?? latestNodeRuns.findLast(n => n.status === "completed");

  useEffect(() => {
    if (!attentionTarget) return;
    if (attentionTarget.kind === "candidate") {
      setSelectedCandidateId(attentionTarget.id);
      setInspectorView("candidates");
    } else {
      if (attentionTarget.kind === "node") setSelectedNodeId(attentionTarget.id);
      setInspectorView("node");
    }
  }, [attentionTarget]);

  useEffect(() => {
    onLocalBusyChange?.(localBusy !== null);
  }, [localBusy, onLocalBusyChange]);
  useEffect(() => () => onLocalBusyChange?.(false), [onLocalBusyChange]);

  const selectedSpec =
    graph.nodes.find((n) => n.node_id === (selectedNodeId ?? currentNode?.node_id)) ?? graph.nodes[0] ?? null;
  const selectedRun = selectedSpec ? nodeRunById.get(selectedSpec.node_id) ?? null : null;

  const nodeCandidate = candidates.find(c => c.candidate_id === selectedRun?.candidate_id);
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
  const canRetryGates = (c?: WorkflowCandidateDto) => Boolean(c && c.gates_configured &&
    ["active", "ready_to_merge"].includes(c.status) && !hasInflightMerge);

  const incomingEdges = useMemo(
    () => (selectedSpec ? graph.edges.filter((e) => e.target_node_id === selectedSpec.node_id) : []),
    [graph.edges, selectedSpec],
  );
  const declaredUpstreamNodes = useMemo(
    () =>
      incomingEdges
        .map((e) => graph.nodes.find((n) => n.node_id === e.source_node_id))
        .filter((n): n is NonNullable<typeof n> => Boolean(n)),
    [incomingEdges, graph.nodes],
  );

  const pendingOutputs = useRef(new Set<string>());
  const loadFullNodeOutput = useCallback(
    async (run: WorkflowNodeRunDto) => {
      const key = nodeOutputKey(run);
      if (pendingOutputs.current.has(key)) return;
      pendingOutputs.current.add(key);
      setFullOutputsByKey(cur => ({ ...cur, [key]: { text: "", loading: true } }));
      try {
        const getPage = window.niceDesktop?.getWorkflowNodeOutput;
        if (!getPage) throw new Error("当前环境不支持按节点拉取完整输出。");
        const text = await readNodeOutput(getPage, activeMission.summary.mission_handle, run);
        if (mounted.current) setFullOutputsByKey(cur => ({ ...cur, [key]: { text, loading: false } }));
      } catch (cause) {
        const error = cause instanceof Error ? cause.message : "加载完整输出失败";
        if (mounted.current) setFullOutputsByKey(cur => ({ ...cur, [key]: { text: "", loading: false, error } }));
      } finally {
        pendingOutputs.current.delete(key);
      }
    },
    [activeMission.summary.mission_handle],
  );

  const selectedLoaded = selectedRun?.output_truncated ? fullOutputsByKey[nodeOutputKey(selectedRun)] : undefined;
  useEffect(() => {
    if (!selectedRun?.output_truncated || selectedLoaded) return;
    if (["running", "pending", "ready"].includes(selectedRun.status)) return;
    void loadFullNodeOutput(selectedRun);
  }, [selectedRun, selectedLoaded, loadFullNodeOutput]);

  const displayedOutputText = selectedLoaded?.text ? selectedLoaded.text : (selectedRun?.output_text ?? "");

  const candidateReview = selectedSpec?.kind === "review" && selectedSpec.review_target === "candidate_diff";
  const retryL2Review = candidateReview && isL2ReviewBlock(selectedRun?.error_code);
  const blockedReview = candidateReview && !retryL2Review && selectedRun?.review_verdict !== "approved";
  const awaitingL2Decision = latestNodeRuns.some(n => n.status === "awaiting_human" && isL2GatePauseNode(n));
  const awaitingHumanNodes = useMemo(
    () => latestNodeRuns.filter((n) => n.status === "awaiting_human"),
    [latestNodeRuns],
  );
  const completedCount = latestNodeRuns.filter((n) => n.status === "completed").length;
  const isRunning = workflowRun.status === "running" || activeMission.summary.status === "running";
  const hasMultiTerminal = terminalNodes.length > 1;

  const handleConfirmCheckpoint = useCallback(
    async (nodeId: string, attemptNo: number, action: WorkflowCheckpointAction, commentOverride?: string) => {
      if (typeof window.niceDesktop?.confirmWorkflowCheckpoint !== "function") return;
      setLocalBusy(`checkpoint_${nodeId}_${action}`);
      try {
        const effComment = (commentOverride ?? checkpointComment).trim();
        const res = await window.niceDesktop.confirmWorkflowCheckpoint({
          mission_handle: activeMission.summary.mission_handle,
          node_id: nodeId,
          attempt_no: attemptNo,
          owner_generation: activeMission.summary.owner_generation,
          action,
          ...(effComment ? { comment: effComment } : {}),
        });
        if (res.ok) {
          setCheckpointComment("");
        }
        applyActionResult(res);
      } finally {
        setLocalBusy(null);
      }
    },
    [
      activeMission.summary.mission_handle,
      activeMission.summary.owner_generation,
      applyActionResult,
      checkpointComment,
    ],
  );

  const handleAbort = () => {
    void onRecoverMission({
      mission_handle: activeMission.summary.mission_handle,
      owner_generation: activeMission.summary.owner_generation,
      action: "abort",
    });
  };

  return (
    <section className="wf-run-section" aria-label="工作流实时运行状态">
      <header className="run-heading">
        <h1 title={activeMission.summary.goal}>{activeMission.summary.goal}</h1>
        <div className="run-context">
          <span><NiceIcon icon={BranchUp} />{activeMission.summary.target_branch}</span>
          <RunDuration start={workflowRun.created_at} end={isClosedRun(workflowRun.status) ? workflowRun.updated_at : undefined} />
          <details>
            <summary>任务信息</summary>
            <div>任务 ID <code>{workflowRun.mission_id}</code> · 并发上限 {workflowRun.max_concurrency}</div>
          </details>
        </div>
      </header>
      <div className="wf-run-header">
        <div className="wf-run-meta tabular-nums">
          <span className={runStatusDotClass(workflowRun.status)} aria-hidden="true" />
          <span className="wf-run-status-label">{overallRunLabel(workflowRun.status)}</span>
          <progress aria-label="完成节点" max={Math.max(1, graph.nodes.length)} value={completedCount} />
          <span className="text-muted">
            {completedCount}/{graph.nodes.length} 节点
          </span>
          {selectedNodeId && currentNode && (
            <button type="button" className="btn-inline-link" onClick={() => {
              setSelectedNodeId(null);
              setInspectorView("node");
            }}>跟随当前节点</button>
          )}
        </div>

        <div className="wf-run-actions">
          <div
            className="wf-run-view-tabs"
            role="tablist"
            aria-label="运行详情视图"
            {...({ focusgroup: "tablist nomemory" } as Record<string, string>)}
          >
            <button
              type="button"
              role="tab"
              id={`${baseId}-wf-tab-node`}
              aria-selected={inspectorView === "node"}
              className="wf-run-tab"
              onClick={() => setInspectorView("node")}
              {...(inspectorView === "node" ? ({ focusgroupstart: "" } as Record<string, string>) : {})}
            >
              运行概览
            </button>
            <button
              type="button"
              role="tab"
              id={`${baseId}-wf-tab-candidates`}
              aria-selected={inspectorView === "candidates"}
              className="wf-run-tab tabular-nums"
              onClick={() => setInspectorView("candidates")}
              {...(inspectorView === "candidates" ? ({ focusgroupstart: "" } as Record<string, string>) : {})}
            >
              <NiceIcon icon={ShieldCheck} />
              <span>候选与合并 ({candidates.length})</span>
            </button>
            {hasMultiTerminal && (
              <button
                type="button"
                role="tab"
                id={`${baseId}-wf-tab-terminals`}
                aria-selected={inspectorView === "terminals"}
                className="wf-run-tab"
                onClick={() => setInspectorView("terminals")}
                {...(inspectorView === "terminals" ? ({ focusgroupstart: "" } as Record<string, string>) : {})}
              >
                <NiceIcon icon={Layout} />
                <span>末端输出并列 ({terminalNodes.length})</span>
              </button>
            )}
            <button
              type="button"
              role="tab"
              id={`${baseId}-wf-tab-events`}
              aria-selected={inspectorView === "events"}
              className="wf-run-tab"
              onClick={() => setInspectorView("events")}
              {...(inspectorView === "events" ? ({ focusgroupstart: "" } as Record<string, string>) : {})}
            >
              <NiceIcon icon={Layers} />
              <span>模型发言</span>
            </button>
          </div>

          {isRunning && (
            <button
              type="button"
              className="btn-secondary is-danger-text"
              disabled={effectiveBusy}
              onClick={handleAbort}
            >
              <NiceIcon icon={StopCircle} />
              <span>停止运行</span>
            </button>
          )}
          {((workflowRun.status === "paused_for_human" && !awaitingL2Decision) || hasInflightMerge) && (
            <button
              type="button"
              className="btn-primary"
              disabled={effectiveBusy}
              onClick={() =>
                void onRecoverMission({
                  mission_handle: activeMission.summary.mission_handle,
                  owner_generation: activeMission.summary.owner_generation,
                  action:
                    activeMission.summary.pause_reason === "OWNER_TREE_EXIT_UNPROVEN"
                      ? "force_takeover"
                      : "resume",
                })
              }
            >
              <NiceIcon icon={Play} />
              <span>
                {activeMission.summary.pause_reason === "OWNER_TREE_EXIT_UNPROVEN"
                  ? hasInflightMerge
                    ? "强接管对账"
                    : "强接管恢复"
                  : hasInflightMerge
                    ? "对账未结合并"
                    : "继续运行"}
              </span>
            </button>
          )}
        </div>
      </div>

      {isClosedRun(workflowRun.status) && <TaskBill mission={activeMission} run={workflowRun} />}

      <div className="wf-run-split" data-view={inspectorView}>
        <div className="wf-run-canvas-wrap" hidden={inspectorView === "candidates"}>
          <WorkflowCanvas
            graph={graph}
            validation={validation}
            selectedNodeId={selectedSpec?.node_id ?? null}
            readOnly
            nodeRunById={nodeRunById}
            onSelectNode={(nid) => {
              if (nid) {
                setSelectedNodeId(nid);
                setInspectorView("node");
              }
            }}
          />
        </div>

        {(inspectorView === "node" || inspectorView === "events") && (
          <div className="run-activity">
            <h2>协作动态</h2>
            <ModelSpeechFeed
              key={`${activeMission.summary.mission_handle}:${activeMission.summary.owner_generation}`}
              mission={activeMission.summary.mission_handle}
              revision={`${workflowRun.updated_at}:${liveEvents.findLast(ev => ev.kind === "stream_delta")?.seq ?? ""}`}
              nodes={workflowRun.nodes}
            />
          </div>
        )}
        {inspectorView === "node" && (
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
                      {selectedRun.provider} / {selectedRun.native_model}
                    </span>
                    <span className="text-muted">{selectedRun.reasoning_level}</span>
                  </div>

                  {nodeCandidate && (
                    <div className="run-delivery">
                      <button type="button" className="btn-inline-link" onClick={() => {
                        setSelectedCandidateId(nodeCandidate.candidate_id);
                        setInspectorView("candidates");
                      }}>查看 {nodeCandidate.files_changed.length} 个变更文件</button>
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
                        <button
                          type="button"
                          className="btn-primary-pill"
                          disabled={effectiveBusy}
                          onClick={() => void handleResumeQuotaNode(selectedSpec.node_id, selectedRun.attempt_no, false)}
                        >
                          <NiceIcon icon={Play} />
                          <span>重新核验配额并恢复</span>
                        </button>
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={effectiveBusy}
                          onClick={() => void handleResumeQuotaNode(selectedSpec.node_id, selectedRun.attempt_no, true)}
                        >
                          <span>清除冷却并重试</span>
                        </button>
                        <button
                          type="button"
                          className="btn-secondary is-danger-text"
                          disabled={effectiveBusy}
                          onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}
                        >
                          <span>中止任务</span>
                        </button>
                      </div>
                    </div>
                  )}

                  {selectedRun.status === "awaiting_human" && !isNodeGateBlock && selectedRun.error_code !== "PROVIDER_QUOTA_EXHAUSTED" && (
                    <div className="wf-checkpoint-box" role="region" aria-label="人工确认检查点">
                      <span className="wf-field-label">等待人工确认</span>
                      <p className="wf-run-error-text">
                        {selectedRun.error_message || "请审阅节点输出和暂停原因，再选择处理方式。"}
                      </p>
                      <textarea
                        className="nice-textarea"
                        rows={2}
                        maxLength={2000}
                        placeholder="可选：补充审阅备注或打回修改要求"
                        value={checkpointComment}
                        onChange={(e) => setCheckpointComment(e.target.value)}
                      />
                      {retryL2Review && <p>请先在「候选与合并」配置并跑通质量门禁，再回来重新核验。此操作不会把任务直接标记为完成。</p>}
                      {blockedReview && <p>候选审阅尚未通过。请在「候选与合并」检查门禁和正式审阅结果，不能手动确认完成。</p>}
                      <div className="wf-checkpoint-actions">
                        {!blockedReview && (
                          <button
                            type="button"
                            className="btn-primary-pill"
                            disabled={effectiveBusy || (retryL2Review && !workflowRun.gate_commands?.length)}
                            onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "continue")}
                          >
                            <NiceIcon icon={Play} />
                            <span>{retryL2Review ? "重新核验并启动审阅" : graph.edges.some((e) => e.source_node_id === selectedSpec.node_id) ? "确认并继续下游" : "确认完成"}</span>
                          </button>
                        )}
                        {selectedSpec.kind === "review" &&
                          (selectedSpec.rework_target_node_id ||
                            (selectedSpec.review_target === "candidate_diff" && Boolean(selectedRun.candidate_id))) && (
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={effectiveBusy}
                            onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "rework")}
                          >
                            <span>打回重做一轮</span>
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn-secondary is-danger-text"
                          disabled={effectiveBusy}
                          onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}
                        >
                          <span>中止任务</span>
                        </button>
                      </div>
                    </div>
                  )}

                  {awaitingHumanNodes.length > 0 && selectedRun.status !== "awaiting_human" && (
                    <div className="warning-banner" role="status">
                      节点「{awaitingHumanNodes[0].title}」正在等待人工确认。
                      <button
                        type="button"
                        className="btn-inline-link"
                        onClick={() => setSelectedNodeId(awaitingHumanNodes[0].node_id)}
                      >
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
                    retry={nodeGateFailure.error_code === "QUALITY_GATE_INFRA_FAILURE" && canRetryGates(nodeCandidate) && !effectiveBusy
                      ? () => void handleSaveAndRunGates(nodeCandidate!.candidate_id, false) : undefined} />}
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
                  {isNodeGateBlock && selectedRun.status === "awaiting_human" && (
                    <button type="button" className="btn-secondary is-danger-text" disabled={effectiveBusy}
                      onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}>中止任务</button>
                  )}
                  {selectedRun.error_message && !nodeGateFailure && !(isNodeGateBlock && nodeCandidate?.gates_passed) && (
                    <div className="wf-run-error-block" role="status">
                      <span className="wf-field-label">
                        错误信息{selectedRun.error_code ? ` (${selectedRun.error_code})` : ""}
                      </span>
                      <p className="wf-run-error-text">{selectedRun.error_message}</p>
                    </div>
                  )}

                  {(selectedRun.worktree_path || selectedRun.candidate_id) && (
                    <div className="wf-run-block">
                      <span className="wf-field-label">隔离工作树与提交基线</span>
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
                        <button
                          type="button"
                          className="btn-inline-link"
                          onClick={() => {
                            setSelectedCandidateId(selectedRun.candidate_id!);
                            setInspectorView("candidates");
                          }}
                        >
                          在「候选与合并」中检查门禁、审阅与合并 →
                        </button>
                      )}
                    </div>
                  )}

                  {selectedRun.status === "awaiting_approval" && selectedRun.candidate_id && (
                    (() => {
                      const matched = candidates.find((c) => c.candidate_id === selectedRun.candidate_id);
                      if (!matched) return null;
                      return (
                        <div className="wf-run-block wf-action-bar">
                          <span className="wf-field-label">受保护路径修改授权</span>
                          <div className="wf-action-buttons">
                            <button
                              type="button"
                              className="btn-primary"
                              disabled={effectiveBusy}
                              onClick={() => void handleAuthorizeProtectedPaths(matched, true)}
                            >
                              原生弹窗授权继续
                            </button>
                            <button
                              type="button"
                              className="btn-secondary is-danger-text"
                              disabled={effectiveBusy}
                              onClick={() => void handleAuthorizeProtectedPaths(matched, false)}
                            >
                              拒绝修改
                            </button>
                          </div>
                        </div>
                      );
                    })()
                  )}

                  {selectedRun.status === "paused_conflict" && selectedRun.conflict_info && (
                    <div className="wf-run-block wf-action-bar">
                      <span className="wf-field-label">并行候选冲突处理（原候选均已保留）</span>
                      {Array.isArray(selectedRun.conflict_info.conflicted_files) && (
                        <p className="text-muted mono">
                          冲突文件：{(selectedRun.conflict_info.conflicted_files as string[]).join(", ")}
                        </p>
                      )}
                      <div className="wf-action-buttons">
                        {Array.isArray(selectedRun.conflict_info.candidates) &&
                          (selectedRun.conflict_info.candidates as Array<Record<string, unknown>>).map((c) => (
                            <button
                              key={String(c.candidate_id)}
                              type="button"
                              className="btn-secondary"
                              disabled={effectiveBusy}
                              onClick={() =>
                                void handleResolveConflict(
                                  selectedRun.node_id,
                                  "pick_candidate",
                                  String(c.candidate_id),
                                )
                              }
                            >
                              保留 {String(c.node_id)} ({String(c.candidate_head_sha ?? "").slice(0, 8)}) 继续
                            </button>
                          ))}
                        <button
                          type="button"
                          className="btn-secondary is-danger-text"
                          disabled={effectiveBusy}
                          onClick={() => void handleResolveConflict(selectedRun.node_id, "abort_node")}
                        >
                          中止该节点
                        </button>
                      </div>
                    </div>
                  )}

                  {selectedRun.status === "paused_unknown" && selectedRun.conflict_info && (
                    <div className="wf-run-block wf-action-bar">
                      <span className="wf-field-label">
                        中断写入恢复 ({String(selectedRun.conflict_info.probe_state ?? "unknown")})
                      </span>
                      <div className="wf-action-buttons">
                        {Array.isArray(selectedRun.conflict_info.available_actions) &&
                          (selectedRun.conflict_info.available_actions as string[]).map((act) => {
                            const labelMap: Record<string, string> = {
                              adopt_committed_candidate: "采纳已提交候选",
                              commit_and_continue: "补交脏修改并继续",
                              retry_clean: "清理并重跑",
                              abort: "中止节点",
                            };
                            return (
                              <button
                                key={act}
                                type="button"
                                className={act === "abort" ? "btn-secondary is-danger-text" : "btn-primary"}
                                disabled={effectiveBusy}
                                onClick={() =>
                                  void handleRecoverWriteNode(
                                    selectedRun,
                                    act as "adopt_committed_candidate" | "commit_and_continue" | "retry_clean" | "abort",
                                  )
                                }
                              >
                                {labelMap[act] ?? act}
                              </button>
                            );
                          })}
                      </div>
                    </div>
                  )}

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
                                    <button
                                      type="button"
                                      className="btn-inline-link"
                                      onClick={() => setSelectedNodeId(upNode.node_id)}
                                    >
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

                <div className="wf-run-block wf-run-inspector-output">
                  <div className="wf-source-head">
                    <span className="wf-field-label">输出结果</span>
                    {selectedRun.output_truncated && !selectedLoaded?.text && (
                      <button
                        type="button"
                        className="btn-inline-link"
                        disabled={selectedLoaded?.loading}
                        onClick={() => void loadFullNodeOutput(selectedRun)}
                      >
                        {selectedLoaded?.loading
                          ? "加载中…"
                          : `加载完整正文 (${selectedRun.output_char_count ?? "?"} 字)`}
                      </button>
                    )}
                  </div>
                  {selectedLoaded?.error && (
                    <p className="wf-run-error-text">{selectedLoaded.error}</p>
                  )}
                  {displayedOutputText ? (
                    <pre className="wf-run-output mono">{displayedOutputText}</pre>
                  ) : (
                    <p className="text-muted">
                      {selectedRun.status === "running"
                        ? "节点执行中…"
                        : selectedRun.status === "ready"
                          ? "排队等待调度槽位…"
                          : "暂无输出"}
                    </p>
                  )}
                </div>
              </div>
            ) : (
              <p className="text-muted">点击画布中的节点查看详情</p>
            )}
          </aside>
        )}
      </div>

      {/* Phase 3C: Candidates, Gates, Reviews, Diff & CAS Merge Panel */}
      {inspectorView === "candidates" && (
        <section className="wf-candidates-panel" aria-label="候选与合并管理">
          {hasInflightMerge && (
            <div className="wf-run-block wf-action-bar" role="status">
              <span className="wf-field-label">
                检测到未结的合并授权（executing_git / ref_landed）：合并过程可能曾被中断，请先对账确认目标分支落地状态后再操作。
              </span>
              <div className="wf-action-buttons">
                <button
                  type="button"
                  className="btn-primary"
                  disabled={effectiveBusy}
                  onClick={() =>
                    void onRecoverMission({
                      mission_handle: activeMission.summary.mission_handle,
                      owner_generation: activeMission.summary.owner_generation,
                      action:
                        activeMission.summary.pause_reason === "OWNER_TREE_EXIT_UNPROVEN"
                          ? "force_takeover"
                          : "resume",
                    })
                  }
                >
                  <NiceIcon icon={Play} />
                  <span>
                    {activeMission.summary.pause_reason === "OWNER_TREE_EXIT_UNPROVEN"
                      ? "强接管对账"
                      : "对账未结合并"}
                  </span>
                </button>
              </div>
            </div>
          )}
          {candidates.length === 0 ? (
            <StudioNotice kind="empty" title="暂无候选提交">
              “修改代码”节点提交后，可以在这里核对文件变更、门禁结果和审阅意见。
            </StudioNotice>
          ) : (
            <>
              <div className="wf-candidates-table-wrap">
                <table className="wf-candidates-table">
                  <thead>
                    <tr>
                      <th scope="col">来源节点</th>
                      <th scope="col">版本与提交</th>
                      <th scope="col">状态</th>
                      <th scope="col">改动文件</th>
                      <th scope="col">门禁</th>
                      <th scope="col">审阅</th>
                      <th scope="col">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {candidates.map((cand) => {
                      const isSel = selectedCandidate?.candidate_id === cand.candidate_id;
                      const latestRev = cand.reviews[cand.reviews.length - 1];
                      const candInflightMerge =
                        Boolean(cand.has_inflight_merge) ||
                        cand.merge_authorizations.some(
                          (a) => a.status === "executing_git" || a.status === "ref_landed",
                        );
                      return (
                        <tr
                          key={cand.candidate_id}
                          className={isSel ? "is-selected" : ""}
                          onClick={() => setSelectedCandidateId(cand.candidate_id)}
                        >
                          <td>
                            <button type="button" className="wf-source-title" aria-pressed={isSel} title={cand.node_id}>
                              {nodeById.get(cand.node_id)?.title || cand.node_id}
                            </button>
                          </td>
                          <td className="mono tabular-nums">
                            v{cand.version_no} · {cand.candidate_head_sha.slice(0, 8)}
                          </td>
                          <td>
                            <span className="wf-run-state-inline">
                              <span
                                className={runStatusDotClass(candInflightMerge ? "paused_for_human" : cand.status)}
                                aria-hidden="true"
                              />
                              <span>{candInflightMerge ? "待合并对账" : candidateStatusLabel(cand.status)}</span>
                            </span>
                          </td>
                          <td className="tabular-nums">
                            {cand.files_changed.length} 个文件
                            {cand.protected_paths_touched.length > 0 && (
                              <span className="text-warn"> · 受保护</span>
                            )}
                          </td>
                          <td className={cand.gates_passed ? "text-ok" : cand.gate_failure ? "text-err" : ""}>
                            {!cand.gates_configured
                              ? "未配置门禁"
                              : cand.gates_passed
                                ? "通过"
                                : cand.gate_failure ? gateFailureTitle(cand.gate_failure.error_code)
                                : cand.gates.length === 0 && nodeById.get(cand.node_id)?.gate_policy === "defer"
                                  ? "已暂缓（待下游校验）"
                                  : "待验证"}
                          </td>
                          <td>
                            {latestRev ? `${runNodeVerdictLabel(latestRev.verdict)} (${latestRev.reviewer_provider})` : "未审阅"}
                          </td>
                          <td>
                            <button
                              type="button"
                              className="btn-inline-link"
                              onClick={(e) => {
                                e.stopPropagation();
                                setSelectedCandidateId(cand.candidate_id);
                                void loadCandidateDiff(cand, false);
                              }}
                            >
                              检查
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              {selectedCandidate && (
                <div className="wf-candidate-detail">
                  <div className="wf-candidate-detail-head">
                    <div className="wf-inspector-kind">
                      <NiceIcon icon={TerminalSquare} />
                      <h3>
                        {nodeById.get(selectedCandidate.node_id)?.title || selectedCandidate.node_id} · v{selectedCandidate.version_no}
                      </h3>
                    </div>
                    <div className="wf-run-node-sub mono tabular-nums">
                      <span>{selectedCandidate.branch_name}</span>
                      <span>基线 {selectedCandidate.target_base_commit_sha.slice(0, 10)}</span>
                      <span>提交 {selectedCandidate.candidate_head_sha.slice(0, 10)}</span>
                    </div>
                  </div>

                  {selectedCandidate.protected_paths_touched.length > 0 && !selectedCandidate.protected_authorized && (
                    <div className="wf-action-bar">
                      <span className="wf-field-label">
                        触及受保护路径（{selectedCandidate.protected_paths_touched.join(", ")}）
                      </span>
                      <div className="wf-action-buttons">
                        <button
                          type="button"
                          className="btn-primary"
                          disabled={effectiveBusy}
                          onClick={() => void handleAuthorizeProtectedPaths(selectedCandidate, true)}
                        >
                          原生弹窗授权受保护路径
                        </button>
                        <button
                          type="button"
                          className="btn-secondary is-danger-text"
                          disabled={effectiveBusy}
                          onClick={() => void handleAuthorizeProtectedPaths(selectedCandidate, false)}
                        >
                          拒绝
                        </button>
                      </div>
                    </div>
                  )}

                  <CandidateDiff
                    key={selectedCandidate.candidate_id}
                    candidate={selectedCandidate}
                    state={diffByCandidateId[selectedCandidate.candidate_id]}
                    onLoad={append => void loadCandidateDiff(selectedCandidate, append)}
                  />

                  {/* Gate Configuration & L2 Execution */}
                  <div className="wf-run-block">
                    <div className="wf-source-head">
                      <span className="wf-field-label">
                        L2 质量门禁 (
                        {!selectedCandidate.gates_configured
                          ? workflowRun.gate_source === "auto"
                            ? "未完成自动验证（候选已保留，不可合并）"
                            : "未配置门禁 (GATES_NOT_CONFIGURED)"
                          : selectedCandidate.gates_passed
                            ? workflowRun.gate_source === "auto"
                              ? "已通过（Nice 自动探测并验证）"
                              : "已通过"
                            : selectedCandidate.gates.length === 0 &&
                                nodeById.get(selectedCandidate.node_id)?.gate_policy === "defer"
                              ? "已暂缓（待下游整合节点校验；合并前仍需通过）"
                              : "待通过"}
                        )
                      </span>
                      <div className="wf-action-buttons">
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={effectiveBusy}
                          onClick={() => void handleSaveAndRunGates(selectedCandidate.candidate_id, true)}
                        >
                          <NiceIcon icon={Sliders} />
                          <span>{localBusy === `gates_${selectedCandidate.candidate_id}` ? "门禁运行中…" : "保存门禁并运行"}</span>
                        </button>
                      </div>
                    </div>
                    {selectedCandidate.auto_gate_detection?.status === "ready" && selectedCandidate.gates_configured && (
                      <p className="wf-field-hint">
                        {selectedCandidate.auto_gate_detection.detail}
                      </p>
                    )}
                    {selectedCandidate.gate_failure && !selectedCandidate.gates_passed &&
                      <GateFailureNotice failure={selectedCandidate.gate_failure}
                        retry={selectedCandidate.gate_failure.error_code === "QUALITY_GATE_INFRA_FAILURE" && canRetryGates(selectedCandidate) && !effectiveBusy
                          ? () => void handleSaveAndRunGates(selectedCandidate.candidate_id, false) : undefined} />}
                    {selectedCandidate.gate_failure &&
                      (selectedCandidate.gate_failure.error_code === "AUTO_GATE_ENV_UNSUPPORTED" ||
                        selectedCandidate.gate_failure.error_code === "AUTO_GATE_NO_TESTS_FOUND") && (
                      <p className="wf-field-hint mono">
                        候选目录已保留：{selectedCandidate.worktree_path}（分支：{selectedCandidate.branch_name}）
                      </p>
                    )}
                    <GateCommandEditor
                      baseId={`${baseId}-candidate`}
                      commands={gateCommands}
                      onChange={setGateCommands}
                      disabled={effectiveBusy}
                      toolbar={<span className="wf-field-hint">每格一个参数，保留空格和空参数。</span>}
                    />
                  </div>

                  {/* Independent L3 Review & CAS Merge */}
                  <div className="wf-run-block">
                    <div className="wf-source-head">
                      <span className="wf-field-label">L3 审阅与双 SHA 合并</span>
                      <span className="text-muted">
                        贡献来源：{selectedCandidate.contributing_providers.join(", ") || "无"}
                        {selectedCandidate.is_high_risk ? " · 高风险" : ""}
                      </span>
                    </div>

                    {(selectedCandidate.same_provider_review || selectedCandidate.diff_truncated) && (
                      <div className="provider-warning" role="note">
                        {selectedCandidate.same_provider_review && <strong>单 Provider 同源审阅。 </strong>}
                        {selectedCandidate.diff_truncated && <strong>只审阅了部分 diff。 </strong>}
                        仅可人工确认合并。请先查看上方可分页的完整 Diff。
                      </div>
                    )}
                    {selectedCandidate.eligible_reviewer_providers.length === 0 && (
                      <p className="wf-run-error-text">
                        暂无可选审阅模型。候选已保留，可在 CLI 状态中重新扫描。
                      </p>
                    )}
                      <div className="wf-action-buttons">
                        <select
                          aria-label="选择审阅模型"
                          className="nice-select wf-review-select"
                          value={reviewerModelChoice}
                          onChange={(e) => setReviewerModelChoice(e.target.value)}
                        >
                          {catalog
                            .filter((m) => m.available && selectedCandidate.eligible_reviewer_providers.includes(m.provider))
                            .map((m) => {
                              const k = `${m.provider}:${m.native_model}`;
                              return (
                                <option key={k} value={k}>
                                  {m.provider} / {m.native_model}
                                </option>
                              );
                            })}
                        </select>
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={effectiveBusy || !selectedCandidate.gates_passed || !catalog.some(m => m.available && selectedCandidate.eligible_reviewer_providers.includes(m.provider))}
                          onClick={() => void handleRunIndependentReview(selectedCandidate)}
                        >
                          {localBusy === `rev_${selectedCandidate.candidate_id}` ? "审阅中…" : "执行审阅"}
                        </button>
                        <button
                          type="button"
                          className="btn-secondary"
                          disabled={
                            effectiveBusy ||
                            (selectedCandidate.status !== "active" && selectedCandidate.status !== "ready_to_merge")
                          }
                          onClick={() => void handleRebaseCandidate(selectedCandidate.candidate_id)}
                        >
                          {localBusy === `rebase_${selectedCandidate.candidate_id}` ? "正在 Rebase…" : "显式 Rebase"}
                        </button>
                        <button
                          type="button"
                          className="btn-primary"
                          disabled={effectiveBusy || !selectedCandidate.ready_to_merge || hasInflightMerge}
                          onClick={() => void handleConfirmCandidateMerge(selectedCandidate)}
                        >
                          {localBusy === `merge_${selectedCandidate.candidate_id}` ? "正在处理合并…" : "批准并原子合并"}
                        </button>
                      </div>
                    {hasInflightMerge && (
                      <p className="wf-run-error-text">
                        当前任务存在未结的合并授权（executing_git / ref_landed），已禁止并发合并其他候选，请先执行「对账未结合并」。
                      </p>
                    )}
                    {selectedCandidate.reviews.length > 0 && (() => {
                      const latestRev = selectedCandidate.reviews[selectedCandidate.reviews.length - 1];
                      const issues = latestRev.blocking_issues ?? [];
                      if (latestRev.verdict === "approved") {
                        return (
                          <p className="wf-field-hint">
                            最新审阅已通过（{latestRev.reviewer_provider} / {latestRev.reviewer_model}）
                            {selectedCandidate.ready_to_merge ? "，现在可以点击「批准并原子合并」。" : "。"}
                          </p>
                        );
                      }
                      const matches = latestNodeRuns.filter(
                        (nr) =>
                          nr.kind === "review" &&
                          nr.status === "awaiting_human" &&
                          nodeById.get(nr.node_id)?.review_target === "candidate_diff" &&
                          nr.mission_id === selectedCandidate.mission_id &&
                          nr.candidate_id === selectedCandidate.candidate_id &&
                          (!nr.candidate_head_sha || nr.candidate_head_sha === selectedCandidate.candidate_head_sha),
                      );
                      const pausedDiffReview = matches.length === 1 && reviewMatchesCandidate(selectedCandidate, workflowRun)
                        ? matches[0] : null;
                      return (
                        <div className="wf-run-error-block" role="status">
                          <strong className="wf-field-label">
                            最新审阅未通过（{latestRev.verdict} · {latestRev.reviewer_provider} / {latestRev.reviewer_model}）
                          </strong>
                          {issues.length > 0 ? (
                            <ul className="wf-review-issues-list">
                              {issues.map((issue, idx) => (
                                <li key={`rev-issue-${idx}`}>{issue}</li>
                              ))}
                            </ul>
                          ) : (
                            <p className="wf-run-error-text">
                              {latestRev.verdict_summary || "审阅未批准合并，请检查审阅详情。"}
                            </p>
                          )}
                          {pausedDiffReview && !hasInflightMerge && (
                            <div className="wf-action-buttons">
                              <button
                                type="button"
                                className="btn-primary"
                                disabled={effectiveBusy}
                                onClick={() =>
                                  void handleConfirmCheckpoint(
                                    pausedDiffReview.node_id,
                                    pausedDiffReview.attempt_no,
                                    "rework",
                                    issues.length > 0 ? issues.join("\n") : (latestRev.verdict_summary ?? ""),
                                  )
                                }
                              >
                                按审阅意见打回修改
                              </button>
                            </div>
                          )}
                        </div>
                      );
                    })()}
                  </div>


                </div>
              )}
            </>
          )}
        </section>
      )}

      {/* Side-by-Side Multi-Terminal Output View */}
      {inspectorView === "terminals" && hasMultiTerminal && (
        <div className="wf-terminals-grid" aria-label="末端输出并列视图">
          {terminalNodes.map((node) => {
            const nr = nodeRunById.get(node.node_id);
            const verdict = runNodeVerdictLabel(nr?.review_verdict);
            const tLoaded = nr?.output_truncated ? fullOutputsByKey[nodeOutputKey(nr)] : undefined;
            const tOutput = tLoaded?.text ? tLoaded.text : nr?.output_text;
            return (
              <article className="wf-terminal-col" key={node.node_id}>
                <div className="wf-terminal-col-head">
                  <div className="wf-inspector-kind">
                    <span className={runStatusDotClass(nr?.status ?? "pending")} aria-hidden="true" />
                    <h3>{node.title}</h3>
                  </div>
                  <span className="text-muted">
                    {runNodeStatusLabel(nr?.status ?? "pending")}
                    {verdict ? ` · ${verdict}` : ""}
                  </span>
                </div>
                <div className="wf-run-node-sub tabular-nums">
                  <span className="mono">{node.model.native_model}</span>
                  <span className="text-muted">{node.model.reasoning_level}</span>
                  {nr?.output_truncated && !tLoaded?.text && (
                    <button
                      type="button"
                      className="btn-inline-link"
                      disabled={tLoaded?.loading}
                      onClick={() => void loadFullNodeOutput(nr)}
                    >
                      {tLoaded?.loading
                        ? "加载中…"
                        : `加载完整正文 (${nr.output_char_count ?? "?"} 字)`}
                    </button>
                  )}
                </div>
                {tLoaded?.error && <p className="wf-run-error-text">{tLoaded.error}</p>}
                {nr?.error_message && (
                  <p className="wf-run-error-text">{nr.error_message}</p>
                )}
                <pre className="wf-run-output mono">
                  {tOutput || (nr?.status === "running" ? "节点执行中…" : "暂无输出")}
                </pre>
              </article>
            );
          })}
        </div>
      )}

    </section>
  );
}
