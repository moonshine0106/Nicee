import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BranchUp, FolderOpen, Layers, Layout, Nodes, Play, ShieldCheck, Sliders, StopCircle, TerminalSquare } from "reicon-react";
import type {
  BridgeErrorPayload,
  GateFailureDto,
  MissionDetailDto,
  MissionEventDto,
  MissionRecoveryRequest,
  MissionSummaryDto,
  IterationChoice,
  ModelCatalogEntry,
  WorkflowCandidateDto,
  WorkflowNodeRunDto,
  WorkflowRunDetailDto,
} from "../../shared/types";
import { getTerminalWorkflowNodes, validateWorkflowGraph } from "../../shared/workflowGraph";
import { gateFailureTitle } from "./gateFailureTitle";
import { RunDuration } from "./RunDuration";
import { RunSteps } from "./RunSteps";
import { runProgress } from "../../shared/runProgress";
import { isClosedRun } from "../../shared/taskBill";
import { isL2GatePauseNode, isL2ReviewBlock, type AttentionTarget } from "../../state/missionAttention";
import { nodeOutputKey, readNodeOutput } from "../../state/nodeOutput";
import { useWorkflowActions } from "./useWorkflowActions";
import { GateCommandEditor } from "./GateCommandEditor";
import { ModelSpeechFeed } from "./ModelSpeechFeed";
import { CandidateDiff, matchesCandidate, type DiffState } from "./CandidateDiff";
import { StudioNotice } from "../ui/StudioNotice";
import { VariantComparison, comparisonVersions } from "./VariantComparison";
import { useWebScreenshot } from "./WebScreenshot";
import { ModelActivity } from "./ModelActivity";
import { canRestartModel } from "../../shared/modelActivity";
import { WebResult } from "./WebResult";
import { AcceptanceChecklist, WebInteractionEvidence } from "./AcceptanceEvidence";
import { DeliverySummary } from "./DeliverySummary";
import { deliveryResult, reviewMatchesRevision } from "../../shared/delivery";
import { TaskBill } from "./TaskBill";
import { IterationPanel } from "./IterationPanel";
import { VersionTimeline } from "./VersionTimeline";
import { canContinue } from "../../shared/iteration";
import { canContinueComparedVersion } from "../../shared/versionComparison";
import { NiceIcon } from "../ui/NiceIcon";
import {
  NODE_KIND_ICON,
  NODE_KIND_LABEL,
  runNodeStatusLabel,
  runNodeVerdictLabel,
  WorkflowCanvas,
} from "./WorkflowCanvas";

interface WorkflowRunViewProps {
  recent: MissionSummaryDto[];
  onSelectMission: (handle: string) => void;
  attentionTarget?: AttentionTarget | null;
  onSuggestion?: (goal: string) => void;
  onLocalBusyChange?: (busy: boolean) => void;
  baseId: string;
  activeMission: MissionDetailDto;
  workflowRun: WorkflowRunDetailDto;
  catalog?: ModelCatalogEntry[];
  liveEvents: MissionEventDto[];
  isBusy: boolean;
  onRecoverMission: (req: MissionRecoveryRequest) => Promise<void>;
  onWorkflowDetailUpdated?: (detail: MissionDetailDto, continueFromView?: string) => void;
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
    case "queued":
      return "排队中";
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
      return "已被替换";
    case "cleaned":
      return "已清理/拒绝";
    default:
      return status;
  }
}

function GateFailureNotice({ failure, retry }: { failure: GateFailureDto; retry?: () => void }) {
  return <div className="wf-run-error-block" role="status">
    <strong className="wf-field-label">{gateFailureTitle(failure.error_code)}</strong>
    <p className="wf-run-error-text">{failure.reason === "unverified_firewall_disabled" ? "当前网络的防火墙未启用，无法验证严格断网环境。" : failure.summary || failure.reason}</p>
    {retry && <button type="button" className="btn-secondary" onClick={retry}>重跑门禁</button>}
  </div>;
}

export function WorkflowRunView({
  recent = [],
  onSelectMission,
  attentionTarget,
  onSuggestion,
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
  const competition = graph.delivery_mode === "competition";
  const [wish, setWish] = useState("");
  const [origin, setOrigin] = useState<WorkflowCandidateDto | null>(null);
  const [externalOrigin, setExternalOrigin] = useState<{ summary: MissionSummaryDto; run: WorkflowRunDetailDto } | null>(null);
  const [target, setTarget] = useState("");
  const [sendingWish, setSendingWish] = useState(false);
  const [wishError, setWishError] = useState("");
  const submitting = useRef(false);
  const targets = workflowRun.change_targets ?? [];
  const completed = workflowRun.status === "completed";
  const selectedTarget = targets.includes(target) ? target : targets[0];
  const wishInput = useRef<HTMLInputElement>(null);
  async function submitWish(iteration?: IterationChoice) {
    if (!wish.trim() || submitting.current) return;
    submitting.current = true;
    setSendingWish(true);
    setWishError("");
    try {
      const sourceSummary = iteration && externalOrigin ? externalOrigin.summary : activeMission.summary;
      const { mission_handle, owner_generation } = sourceSummary;
      const res = await window.niceDesktop.submitWish(mission_handle, owner_generation, wish.trim(),
        iteration ? null : selectedTarget, iteration);
      if (!res.ok || !res.mission) {
        setWishError(res.error?.message || "提交失败，请刷新后重试。");
        return;
      }
      setWish("");
      const continuedFromHistory = sourceSummary !== activeMission.summary &&
        res.mission.workflow_run?.parent_mission_id === sourceSummary.mission_id;
      onWorkflowDetailUpdated?.(res.mission, continuedFromHistory ? activeMission.summary.mission_handle : undefined);
    } catch {
      setWishError("工作区连接中断，请刷新后核对任务。");
    } finally {
      submitting.current = false;
      setSendingWish(false);
    }
  }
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

  const [showMap, setShowMap] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [inspectorView, setInspectorView] = useState<"node" | "candidates" | "terminals" | "events">("node");
  const [fullOutputsByKey, setFullOutputsByKey] = useState<
    Record<string, { text: string; loading: boolean; error?: string }>
  >({});
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [selectedCandidateId, setSelectedCandidateId] = useState<string | null>(null);
  const [diffByCandidateId, setDiffByCandidateId] = useState<
    Record<string, DiffState>
  >({});
  const [gateCommands, setGateCommands] = useState<string[][]>(() => (workflowRun.gate_commands ?? []).map(g => g.argv));
  const [reviewerModelChoice, setReviewerModelChoice] = useState<string>("");
  const {
    localBusy, effectiveBusy, checkpointComment, setCheckpointComment, handleConfirmCheckpoint,
    handleAuthorizeProtectedPaths, handleSaveAndRunGates, handleRebaseCandidate, handleConfirmCandidateMerge,
    handleRecoverWriteNode, handleResolveConflict, handleResumeQuotaNode, reviewCandidate,
  } = useWorkflowActions(activeMission.summary, isBusy, gateCommands, onWorkflowDetailUpdated, onWorkflowActionError);

  const candidates = workflowRun.candidates ?? [];
  const selectedCandidate: WorkflowCandidateDto | null = useMemo(
    () => candidates.find((c) => c.candidate_id === selectedCandidateId)
      ?? (competition ? candidates.find(c => c.status === "merged")
        : candidates.findLast(c => ["active", "ready_to_merge", "merged"].includes(c.status)) ?? candidates.at(-1))
      ?? null,
    [candidates, selectedCandidateId, competition],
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

  const delivery = completed && inspectorView === "node" ? deliveryResult(workflowRun, hasInflightMerge) : null;
  const preview = delivery ? delivery.candidate : selectedCandidate;
  const variants = competition ? comparisonVersions(candidates) : null;
  const historicalVariant = variants && inspectorView === "candidates" && selectedCandidate &&
    selectedCandidate.candidate_id !== variants.a?.candidate_id && selectedCandidate.candidate_id !== variants.b?.candidate_id
    ? selectedCandidate : null;
  const historicalSide = historicalVariant?.node_id === "variant_a" ? "A" : historicalVariant?.node_id === "variant_b" ? "B" : undefined;
  const screenshot = useWebScreenshot(activeMission.summary.mission_handle, variants ? historicalVariant : preview, historicalSide);

  const canEditCandidate = selectedCandidate?.status === "active" || selectedCandidate?.status === "ready_to_merge";
  const latestReview = selectedCandidate?.reviews.at(-1);

  async function openWorkspace() {
    onWorkflowActionError?.(null);
    try {
      const result = await window.niceDesktop.openWorkspace(activeMission.summary.workspace_handle);
      if (result.ok) return;
      if (result.error) return onWorkflowActionError?.(result.error);
    } catch {
      // Report a disconnected desktop bridge through the same action notice.
    }
    onWorkflowActionError?.({ code: "OPEN_WORKSPACE_FAILED", message: "无法打开工作目录，请重试。" });
  }

  // Pushes replace arrays even when the configured command has not changed.
  const gateRevision = workflowRun.gate_commands_sha256 || JSON.stringify(workflowRun.gate_commands);
  useEffect(() => {
    setGateCommands((workflowRun.gate_commands ?? []).map(g => g.argv));
  }, [workflowRun.mission_id, gateRevision]);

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
        eligibleCatalog.find((m) => !contrib.has(m.provider)) ??
        eligibleCatalog.find((m) => m.provider === "codex") ??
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

  function handleRunIndependentReview(candidate: WorkflowCandidateDto) {
    const choice = catalog.find(m => m.available && candidate.eligible_reviewer_providers.includes(m.provider)
      && `${m.provider}:${m.native_model}` === reviewerModelChoice);
    return reviewCandidate(candidate, choice ?? pickPreferredReviewer(candidate));
  }

  // Follow the active node until the user selects a specific one.
  const latestNodeRuns = useMemo(() => Array.from(nodeRunById.values()), [nodeRunById]);
  const plannedAcceptance = candidates.length === 0 ? [...new Set(latestNodeRuns.flatMap(node => {
    const criteria = node.output_json?.acceptance_criteria;
    return node.kind === "plan" && node.status === "completed" && Array.isArray(criteria)
      ? criteria.filter((item): item is string => typeof item === "string" && !!item.trim()).map(item => item.trim())
      : [];
  }))] : [];
  const progress = useMemo(() => runProgress(graph.nodes, nodeRunById), [graph.nodes, nodeRunById]);
  const currentNode = progress.current;
  function inspectNode(id: string | null) {
    setSelectedNodeId(id);
    setInspectorView("node");
  }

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
    onLocalBusyChange?.(localBusy !== null || sendingWish);
  }, [localBusy, sendingWish, onLocalBusyChange]);
  useEffect(() => () => onLocalBusyChange?.(false), [onLocalBusyChange]);

  const selectedSpec =
    (selectedNodeId && nodeById.get(selectedNodeId)) || (currentNode && nodeById.get(currentNode.node_id)) || graph.nodes[0] || null;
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
  const retryTimedOutReview = selectedSpec?.kind === "review" && selectedRun?.error_code === "REVIEW_TIMEOUT";
  const restartModel = canRestartModel(selectedRun?.error_code);
  const retryEvidence = candidateReview && selectedRun?.error_code === "REVIEW_UNVERIFIED";
  const microCheckpoint = workflowRun.iteration?.route === "micro" && selectedSpec?.kind === "execute"
    && selectedSpec.pause_after_complete && !selectedRun?.error_code;
  const blockedReview = !retryEvidence && !retryTimedOutReview && !retryL2Review && selectedRun?.review_verdict !== "approved" &&
    (candidateReview || ["REVIEW_REASON_CONFLICT", "REVIEW_UNVERIFIED"].includes(selectedRun?.error_code ?? "") ||
      (selectedSpec?.review_target === "plan" && graph.nodes.some(n => n.execution_mode === "modify_code")));
  const awaitingL2Decision = latestNodeRuns.some(n => n.status === "awaiting_human" && isL2GatePauseNode(n));
  const awaitingHumanNodes = useMemo(
    () => latestNodeRuns.filter((n) => n.status === "awaiting_human"),
    [latestNodeRuns],
  );
  const timedOutReview = awaitingHumanNodes.find(n => n.kind === "review" && n.error_code === "REVIEW_TIMEOUT");
  const missingEvidence = awaitingHumanNodes.some(n =>
    nodeById.get(n.node_id)?.review_target === "candidate_diff" && n.error_code === "REVIEW_UNVERIFIED");
  const issues = latestReview?.blocking_issues ?? [];
  const pausedReviews = awaitingHumanNodes.filter(n =>
    n.kind === "review" && nodeById.get(n.node_id)?.review_target === "candidate_diff" &&
    n.mission_id === selectedCandidate?.mission_id && n.candidate_id === selectedCandidate?.candidate_id &&
    (!n.candidate_head_sha || n.candidate_head_sha === selectedCandidate?.candidate_head_sha),
  );
  const pausedDiffReview = selectedCandidate && pausedReviews.length === 1 && pausedReviews[0].error_code !== "REVIEW_TIMEOUT"
    && canEditCandidate && reviewMatchesRevision(selectedCandidate, workflowRun)
    ? pausedReviews[0] : null;
  const completedCount = progress.completed;
  function repairFor(candidate: WorkflowCandidateDto) {
    if (effectiveBusy || hasInflightMerge || workflowRun.status !== "paused_for_human" ||
        !canRetryGates(candidate)) return;
    const matches = awaitingHumanNodes.filter(n =>
      n.mission_id === candidate.mission_id && n.candidate_id === candidate.candidate_id &&
      n.candidate_head_sha === candidate.candidate_head_sha &&
      (n.kind === "execute" && n.node_id === candidate.node_id && n.attempt_no === candidate.attempt_no &&
        !candidate.gates_passed && ["L2_SELF_HEAL_EXHAUSTED", "QUALITY_GATE_CODE_FAILURE"].includes(n.error_code ?? "") ||
        n.kind === "review" && nodeById.get(n.node_id)?.review_target === "candidate_diff" &&
        n.error_code !== "REVIEW_TIMEOUT" && candidate.reviews.at(-1)?.verdict !== "approved" &&
        reviewMatchesRevision(candidate, workflowRun)));
    if (matches.length !== 1) return;
    const [node] = matches;
    return (requirement: string) => void handleConfirmCheckpoint(node.node_id, node.attempt_no, "rework",
      "请优先修复这项验收失败，并复查其他要求。验收项为 " + requirement);
  }
  const isRunning = workflowRun.status === "running" || activeMission.summary.status === "running";
  const book = workflowRun.rework;
  const activeFix = book?.entries.find(entry => latestNodeRuns.some(n => n.id === entry.id && n.status === "running"));
  const suggestions = [...new Set([
    ...latestNodeRuns.flatMap(n => n.kind === "review" && Array.isArray(n.output_json.suggestions)
      ? n.output_json.suggestions.filter((value): value is string => typeof value === "string") : []),
    ...(latestReview?.suggestions ?? []),
  ])];
  const hasMultiTerminal = terminalNodes.length > 1;

  async function advanceQueue() {
    setSendingWish(true);
    try {
      const reply = await window.niceDesktop.advanceQueue(activeMission.summary.mission_handle);
      if (reply.ok && reply.mission) onWorkflowDetailUpdated?.(reply.mission);
      else setWishError(reply.error?.message ?? "队列状态有变化，请刷新任务。");
    } catch { setWishError("无法连接队列，请刷新任务。"); }
    finally { setSendingWish(false); }
  }

  const dependency = workflowRun.dependency;
  const inputs = workflowRun.inputs;
  const handleAbort = () => {
    void onRecoverMission({
      mission_handle: activeMission.summary.mission_handle,
      owner_generation: activeMission.summary.owner_generation,
      action: "abort",
    });
  };

  function showChanges(candidate: WorkflowCandidateDto) {
    setSelectedCandidateId(candidate.candidate_id);
    setInspectorView("candidates");
    const cached = diffByCandidateId[candidate.candidate_id]?.page;
    if (!cached || !matchesCandidate(cached, candidate)) void loadCandidateDiff(candidate, false);
    requestAnimationFrame(() => {
      const details = document.getElementById(baseId + "-candidate-panel")?.querySelector<HTMLDetailsElement>(".wf-code-details");
      if (!details) return;
      details.open = true;
      details.querySelector("summary")?.focus({ preventScroll: true });
      details.scrollIntoView({ block: "nearest" });
    });
  }

  const allowIteration = (completed || workflowRun.status === "paused_for_human") && !hasInflightMerge;
  const iterationBusy = effectiveBusy || sendingWish;
  function focusIteration(candidate: WorkflowCandidateDto | null) {
    setOrigin(candidate);
    setWishError("");
    requestAnimationFrame(() => {
      wishInput.current?.focus({ preventScroll: true });
      wishInput.current?.closest("form")?.scrollIntoView({ block: "center" });
    });
  }
  function chooseSource(candidate: WorkflowCandidateDto | null) {
    setExternalOrigin(null);
    focusIteration(candidate);
  }
  function startCompared(candidate: WorkflowCandidateDto, summary: MissionSummaryDto, run: WorkflowRunDetailDto) {
    if (iterationBusy || !canContinueComparedVersion(run, candidate)) return;
    setExternalOrigin(summary.mission_id === activeMission.summary.mission_id ? null : { summary, run });
    focusIteration(candidate);
  }
  function inspectVersion(candidate: WorkflowCandidateDto) {
    setSelectedCandidateId(candidate.candidate_id);
    setInspectorView("candidates");
    requestAnimationFrame(() => document.getElementById(baseId + "-candidate-panel")?.scrollIntoView({ block: "start" }));
  }
  const wishForm = (workflowRun.status === "running" && selectedTarget && !externalOrigin) && (
    <form className="wish-form" onSubmit={event => { event.preventDefault(); void submitWish(); }}>
      <div className="wish-line">
        {targets.length > 1 && <select aria-label="处理节点" className="nice-select"
          value={selectedTarget} onChange={e => setTarget(e.target.value)} disabled={sendingWish}>
          {targets.map(id => <option value={id} key={id}>{nodeById.get(id)?.title ?? id}</option>)}
        </select>}
        <input className="nice-input" ref={wishInput} aria-label="修改要求" value={wish} maxLength={2000}
          placeholder="补充一条要求，在下次交接时处理"
          disabled={sendingWish} onChange={e => setWish(e.target.value)} />
        <button type="submit" className="btn-primary" disabled={effectiveBusy || sendingWish || !wish.trim()}>
          追加要求
        </button>
      </div>
      <span className="text-muted">由「{nodeById.get(selectedTarget)?.title ?? selectedTarget}」处理，沿用剩余预算，单独记录新增要求。</span>
      {wishError && <p className="text-err" role="alert">{wishError}</p>}
    </form>
  );

  return (
    <section className="wf-run-section" aria-label="工作流实时运行状态">
      <header className="run-heading">
        <h1 title={activeMission.summary.goal}>{activeMission.summary.goal}</h1>
        <div className="run-context">
          <span><NiceIcon icon={BranchUp} />{activeMission.summary.target_branch}</span>
          <RunDuration start={workflowRun.created_at} end={isClosedRun(workflowRun.status) ? workflowRun.updated_at : undefined} />
          {inspectorView === "node" && <button className="btn-inline-link run-map-toggle" type="button"
            aria-pressed={showMap} onClick={() => setShowMap(value => !value)}>
            <NiceIcon icon={showMap ? Layout : Nodes} />{showMap ? "节点列表" : "流程图"}
          </button>}
          <details>
            <summary>任务信息</summary>
            <div>任务 ID <code>{workflowRun.mission_id}</code> · 并发上限 {workflowRun.max_concurrency}</div>
          </details>
        </div>
      </header>
      {dependency && <section className="run-bill" role="status">
        <strong>排队中 · 前置任务「{dependency.title}」</strong>
        <p>{dependency.status === "awaiting_merge" ? "等待确认合并。"
          : ["failed", "cancelled", "missing"].includes(dependency.status)
            ? "前置任务未交付。可以从目标分支当前版本继续，或移出队列。"
            : "前置任务完成后，将从目标分支最新提交开始。"}</p>
        {["failed", "cancelled", "missing"].includes(dependency.status) &&
          <button type="button" disabled={sendingWish || effectiveBusy} className="btn-primary"
            onClick={() => void advanceQueue()}>从当前版本继续</button>}
        <button type="button" className="btn-secondary" disabled={sendingWish || effectiveBusy}
          onClick={handleAbort}>移出队列</button>
        {wishError && <p className="text-err">{wishError}</p>}
      </section>}
      {inputs && <section className="run-bill">
        <strong>附件 · 由「{nodeById.get(inputs.reader)?.title ?? inputs.reader}」读取</strong>
        <p>{inputs.files.map(file => file.name).join("、")}</p>
        {inputs.error && <p role="alert" className="text-err">{inputs.error}</p>}
        {inputs.summary && <details><summary>附件摘要</summary><p>{inputs.summary}</p></details>}
      </section>}
      <div className="wf-run-header">
        <div className="wf-run-meta tabular-nums">
          <span className={runStatusDotClass(workflowRun.status)} aria-hidden="true" />
          <span className="wf-run-status-label">{completed ? "流程完成" : overallRunLabel(workflowRun.status)}</span>
          <progress aria-label="完成节点" max={Math.max(1, graph.nodes.length)} value={completedCount} />
          <span className="text-muted">
            {completedCount}/{graph.nodes.length} 节点
          </span>
          {isRunning && progress.running > 1 && <span className="run-parallel">{progress.running} 个并行</span>}
          {!isClosedRun(workflowRun.status) && currentNode &&
            (selectedNodeId || (progress.paused > 0 && inspectorView !== "node")) && (
            <button type="button" className="btn-inline-link run-follow" onClick={() => inspectNode(null)}>
              {progress.paused && (currentNode.node_id !== selectedSpec?.node_id || inspectorView !== "node")
                ? "查看待处理节点" : "跟随当前节点"}
            </button>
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
              {completed ? "交付概览" : "运行概览"}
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

          {(!delivery || competition || !delivery.candidate) && !selectedCandidate?.web && candidates.some(c => c.status === "merged") && (
            <button type="button" className="btn-primary" onClick={() => void openWorkspace()}>
              <NiceIcon icon={FolderOpen} />
              <span>打开工作目录</span>
            </button>
          )}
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
          {timedOutReview && !hasInflightMerge && (inspectorView !== "node" || selectedRun !== timedOutReview) && (
            <button type="button" className="btn-primary" disabled={effectiveBusy}
              onClick={() => void handleConfirmCheckpoint(timedOutReview.node_id, timedOutReview.attempt_no, "continue")}>
              <NiceIcon icon={Play} />
              <span>继续审阅</span>
            </button>
          )}
          {((workflowRun.status === "paused_for_human" && !awaitingL2Decision && !timedOutReview && !missingEvidence) || hasInflightMerge) && (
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

      <ModelActivity mission={activeMission.summary.mission_handle} events={liveEvents}
        nodes={nodeRunById} running={isRunning} />
      <div className={delivery ? "delivery-sheet" : "delivery-inline"}
        hidden={completed && inspectorView !== "node" && inspectorView !== "candidates"}>
        {delivery && <DeliverySummary run={workflowRun} result={delivery} busy={effectiveBusy}
          onDiff={showChanges} onFolder={() => void openWorkspace()}
          outputs={terminalNodes.flatMap(node => {
            const result = nodeRunById.get(node.node_id);
            return result?.status === "completed" ? [result] : [];
          })}
          onCompare={() => setInspectorView("terminals")}
          onOutput={node => {
            inspectNode(node.node_id);
            requestAnimationFrame(() => document.getElementById(baseId + "-output")?.scrollIntoView({ block: "start" }));
          }} />}
        {variants && (candidates.length > 0 || !isRunning) && <VariantComparison versions={variants} mission={activeMission.summary.mission_handle}
          busy={effectiveBusy} selectedId={selectedCandidate?.candidate_id ?? null} showEvidence={inspectorView === "node"}
          repairFor={repairFor} onContinue={allowIteration ? chooseSource : undefined} onSelect={id => {
            setSelectedCandidateId(id);
            setInspectorView("candidates");
            requestAnimationFrame(() => document.getElementById(baseId + "-candidate-panel")?.scrollIntoView({ block: "nearest" }));
          }} />}
        {!competition && inspectorView !== "candidates" && preview?.web && <WebResult
          key={`${preview.candidate_id}:${preview.candidate_head_sha}`}
          candidate={preview} mission={activeMission.summary.mission_handle} shot={screenshot}
          confirm={(preview.status === "active" || preview.status === "ready_to_merge") &&
            graph.delivery_mode !== "candidate" && preview.ready_to_merge && !hasInflightMerge && !isRunning
            ? () => void handleConfirmCandidateMerge(preview) : undefined}
          busy={effectiveBusy} />}
        {inspectorView === "node" && !competition && preview && <AcceptanceChecklist candidate={preview} onRepair={repairFor(preview)} />}
        {candidates.length === 0 && <AcceptanceChecklist planned={plannedAcceptance} />}
      </div>
      {externalOrigin && <div className="version-continue-context">
        <span>续改来源 · {externalOrigin.summary.goal}</span>
        <button type="button" className="btn-inline-link" disabled={iterationBusy}
          onClick={() => chooseSource(null)}>取消从历史任务续改</button>
      </div>}
      {(externalOrigin || (allowIteration && (completed || origin))) && <IterationPanel
        key={JSON.stringify([externalOrigin?.summary.mission_handle, origin?.candidate_id, origin?.candidate_head_sha])}
        summary={externalOrigin?.summary ?? activeMission.summary} run={externalOrigin?.run ?? workflowRun} source={origin}
        onSource={candidate => externalOrigin && candidate ? focusIteration(candidate) : chooseSource(candidate)}
        wish={wish} setWish={text => { setWish(text); setWishError(""); }} inputRef={wishInput}
        submit={choice => void submitWish(choice)} busy={iterationBusy} error={wishError} />}
      <VersionTimeline current={activeMission.summary} recent={recent} run={workflowRun} busy={iterationBusy}
        inspect={inspectVersion} select={onSelectMission} start={allowIteration ? chooseSource : undefined}
        startCompared={startCompared} />
      {!!workflowRun.requirements?.length && <div className="run-bill">
        <strong>新增要求 · {workflowRun.requirements.length} 条</strong>
        {workflowRun.requirements.map(item => {
          const row = workflowRun.nodes.find(n => n.node_id === item.node_id && n.attempt_no === item.attempt_no);
          return <p key={item.seq}>{nodeById.get(item.node_id)?.title} · 第 {item.attempt_no} 次执行 · {
            row?.started_at ? runNodeStatusLabel(row.status) : "等待交接"}　{item.request}</p>;
        })}
      </div>}
      {workflowRun.nodes.map(row => {
        const sub = row.conflict_info?.review_substitute as { from: string; reason: string } | undefined;
        return sub && <p key={row.id} className="text-muted">{row.title} · {sub.from}
          {sub.reason === "REPEATED_TIMEOUT" ? " 连续超时" : " 额度不足"}，由 {row.native_model} 替补审阅同一版本</p>;
      })}
      {book && activeFix && <p role="status" className="text-muted">
        {activeFix.evidence_head ? "正在对同一版本补充验收证据，代码保持不变" :
          activeFix.kind === "bootstrap" ? "正在补充测试" : activeFix.kind === "manual" ? "正在按要求再修一次" :
          `正在修复${activeFix.kind === "test" ? "测试失败" : activeFix.reason.slice(0, 64)} · 已自动返工 ${book.total}/${book.limits.total} 次`}
      </p>}
      {isClosedRun(workflowRun.status) && <TaskBill mission={activeMission} run={workflowRun} />}
      {suggestions.length > 0 && <details className="run-bill">
        <summary>可选建议 · {suggestions.length} 项</summary>
        {suggestions.map(text => <p key={text}>{text} {onSuggestion && isClosedRun(workflowRun.status) &&
          <button type="button" className="btn-inline-link" disabled={effectiveBusy}
            onClick={() => {
              if (completed) { setWish(text); wishInput.current?.focus(); }
              else onSuggestion(activeMission.summary.goal + "\n追加要求：" + text);
            }}>{completed ? "填入修改要求" : "用此建议新建任务"}</button>}</p>)}
      </details>}

      {delivery && <h2 className="delivery-history">运行记录</h2>}
      <div className="wf-run-split" data-view={inspectorView}>
        {inspectorView === "node" && (showMap ? (
          <div className="wf-run-canvas-wrap">
            <WorkflowCanvas graph={graph} validation={validation} selectedNodeId={selectedSpec?.node_id ?? null}
              readOnly nodeRunById={nodeRunById} onSelectNode={id => { if (id) inspectNode(id); }} />
          </div>
        ) : (
          <RunSteps nodes={graph.nodes} runs={nodeRunById} live={!isClosedRun(workflowRun.status)} selected={selectedSpec?.node_id} onSelect={inspectNode} />
        ))}

        {(inspectorView === "node" || inspectorView === "events") && (
          <div className="run-activity">
            <ModelSpeechFeed
              selected={inspectorView === "node" ? selectedSpec?.node_id : undefined}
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
                      {[selectedRun.provider, selectedRun.native_model || selectedSpec.model.native_model].filter(Boolean).join(" / ")}
                    </span>
                    <span className="text-muted">{selectedRun.reasoning_level}</span>
                  </div>

                  {selectedRun.status === "running" && selectedRun.conflict_info?.review_timeout_retry === true && (
                    <p role="status" className="text-muted">上次审阅超时，正在重新审阅同一版代码…</p>
                  )}
                  {nodeCandidate && (
                    <div className="run-delivery">
                      <button type="button" className="btn-inline-link" onClick={() => {
                        setSelectedCandidateId(nodeCandidate.candidate_id);
                        setInspectorView("candidates");
                      }}>查看成果 · {nodeCandidate.files_changed.length} 个变更文件</button>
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
                          <span>结束并保留版本</span>
                        </button>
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
                          <button
                            type="button"
                            className="btn-primary-pill"
                            disabled={effectiveBusy || (retryL2Review && !workflowRun.gate_commands?.length)}
                            onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "continue")}
                          >
                            <NiceIcon icon={Play} />
                            <span>{restartModel ? "重新运行此节点" : microCheckpoint ? "继续独立审阅 · 预计 1 次" : retryEvidence ? "重新审阅并补证" : retryTimedOutReview ? "继续审阅" : retryL2Review ? "重新核验并启动审阅" : graph.edges.some((e) => e.source_node_id === selectedSpec.node_id) ? "确认并继续下游" : "确认完成"}</span>
                          </button>
                        )}
                        {!retryTimedOutReview && selectedSpec.kind === "review" &&
                          (selectedSpec.rework_target_node_id ||
                            (selectedSpec.review_target === "candidate_diff" && Boolean(selectedRun.candidate_id))) && (
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={effectiveBusy}
                            onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "rework")}
                          >
                            <span>再修一次</span>
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn-secondary is-danger-text"
                          disabled={effectiveBusy}
                          onClick={() => void handleConfirmCheckpoint(selectedSpec.node_id, selectedRun.attempt_no, "abort")}
                        >
                          <span>结束并保留版本</span>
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
                        <button
                          type="button"
                          className="btn-inline-link"
                          onClick={() => {
                            setSelectedCandidateId(selectedRun.candidate_id!);
                            setInspectorView("candidates");
                          }}
                        >
                          查看候选详情 →
                        </button>
                      )}
                    </details>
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

                <div className="wf-run-block wf-run-inspector-output" id={baseId + "-output"}>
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
                    candidateReview ? (
                      <details className="run-sources" key={selectedRun.id}>
                        <summary>审阅原文</summary>
                        <pre className="wf-run-output mono">{displayedOutputText}</pre>
                      </details>
                    ) : <pre className="wf-run-output mono">{displayedOutputText}</pre>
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
              <p className="text-muted">{selectedSpec ? selectedSpec.title + " · 尚未开始" : "暂无节点"}</p>
            )}
          </aside>
        )}
      </div>

      {!completed && wishForm}
      {!isClosedRun(workflowRun.status) && book && <TaskBill mission={activeMission} run={workflowRun} />}

      {/* Phase 3C: Candidates, Gates, Reviews, Diff & CAS Merge Panel */}
      {inspectorView === "candidates" && (
        <section id={baseId + "-candidate-panel"} className="wf-candidates-panel" aria-label="候选与合并管理">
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
                          onChange={e => setSelectedCandidateId(e.target.value)}>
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
                    {allowIteration && canContinue(selectedCandidate) && <button type="button" className="btn-secondary"
                      disabled={iterationBusy} onClick={() => chooseSource(selectedCandidate)}>基于此版继续修改</button>}
                    {canEditCandidate && selectedCandidate.ready_to_merge && (
                      <button
                        type="button"
                        className="btn-primary"
                        disabled={effectiveBusy || !selectedCandidate.ready_to_merge || hasInflightMerge || isRunning}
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
                    <details className="wf-candidate-more wf-review-details"
                      open={!isRunning && !pausedDiffReview && selectedCandidate.gates_passed && !selectedCandidate.ready_to_merge}>
                      <summary>手动审阅与变基</summary>
                      {selectedCandidate.eligible_reviewer_providers.length === 0 && (
                        <p className="wf-field-hint">暂无可选审阅模型，可在「模型与供应商」中重新扫描。</p>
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
                          {localBusy === `rebase_${selectedCandidate.candidate_id}` ? "正在 Rebase…" : "更新基线 (Rebase)"}
                        </button>
                      </div>
                    </details>
                  )}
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
