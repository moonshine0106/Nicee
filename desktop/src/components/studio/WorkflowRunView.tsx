import { useEffect, useMemo, useState } from "react";
import { BranchUp, FolderOpen, Layers, Layout, Nodes, Play, ShieldCheck, StopCircle } from "reicon-react";
import type {
  BridgeErrorPayload,
  MissionDetailDto,
  MissionEventDto,
  MissionRecoveryRequest,
  MissionSummaryDto,
  ModelCatalogEntry,
  WorkflowCandidateDto,
  WorkflowNodeRunDto,
  WorkflowRunDetailDto,
} from "../../shared/types";
import { getTerminalWorkflowNodes, validateWorkflowGraph } from "../../shared/workflowGraph";
import { RunDuration } from "./RunDuration";
import { RunSteps } from "./RunSteps";
import { runProgress } from "../../shared/runProgress";
import { isClosedRun } from "../../shared/taskBill";
import { isL2GatePauseNode, type AttentionTarget } from "../../state/missionAttention";
import { TerminalOutputs, useNodeOutputs } from "./WorkflowOutput";
import { useReviewer } from "./CandidateReview";
import { useWorkflowActions } from "./useWorkflowActions";
import { ModelSpeechFeed } from "./ModelSpeechFeed";
import { matchesCandidate, useCandidateDiff } from "./CandidateDiff";
import { VariantComparison, comparisonVersions } from "./VariantComparison";
import { useWebScreenshot } from "./WebScreenshot";
import { ModelActivity } from "./ModelActivity";
import { WebResult } from "./WebResult";
import { AcceptanceChecklist } from "./AcceptanceEvidence";
import { DeliverySummary } from "./DeliverySummary";
import { deliveryResult, reviewMatchesRevision } from "../../shared/delivery";
import { TaskBill } from "./TaskBill";
import { IterationPanel } from "./IterationPanel";
import { VersionTimeline } from "./VersionTimeline";
import { useRunIteration } from "./useRunIteration";
import { NiceIcon } from "../ui/NiceIcon";
import { runNodeStatusLabel, runStatusDotClass } from "../../shared/runStatus";
import { WorkflowCanvas } from "./WorkflowCanvas";
import { RunNodeInspector } from "./RunNodeInspector";
import { CandidatePanel } from "./CandidatePanel";

const runLabels: Record<WorkflowRunDetailDto["status"], string> = {
  queued: "排队中", running: "运行中", paused_for_human: "需人工介入", completed: "流程完成", failed: "已失败", cancelled: "已停止",
};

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
  const { mission_handle, owner_generation, pause_reason } = activeMission.summary;
  const graph = workflowRun.snapshot;
  const competition = graph.delivery_mode === "competition";
  const completed = workflowRun.status === "completed";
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
  const [selectedCandidateId, setSelectedCandidateId] = useState<string | null>(null);
  const readGateCommands = () => (workflowRun.gate_commands ?? []).map(g => g.argv);
  const [gateCommands, setGateCommands] = useState(readGateCommands);
  const diff = useCandidateDiff(mission_handle);
  const { diffByCandidateId, loadCandidateDiff } = diff;
  const actions = useWorkflowActions(activeMission.summary, isBusy, gateCommands, onWorkflowDetailUpdated, onWorkflowActionError);
  const { localBusy, effectiveBusy, handleConfirmCheckpoint, handleConfirmCandidateMerge } = actions;

  const candidates = workflowRun.candidates ?? [];
  const selectedCandidate: WorkflowCandidateDto | null = useMemo(
    () => candidates.find((c) => c.candidate_id === selectedCandidateId)
      ?? (competition ? candidates.find(c => c.status === "merged")
        : candidates.findLast(c => ["active", "ready_to_merge", "merged"].includes(c.status)) ?? candidates.at(-1))
      ?? null,
    [candidates, selectedCandidateId, competition],
  );
  const hasInflightMerge = useMemo(() => candidates.some(c =>
    c.has_inflight_merge || c.merge_authorizations.some(a => a.status === "executing_git" || a.status === "ref_landed")
  ), [candidates]);
  const iteration = useRunIteration(activeMission.summary, workflowRun, effectiveBusy, hasInflightMerge, onWorkflowDetailUpdated);
  const { sending: sendingWish, busy: iterationBusy, selectedTarget, targets } = iteration;
  const delivery = completed && inspectorView === "node" ? deliveryResult(workflowRun, hasInflightMerge) : null;
  const preview = delivery ? delivery.candidate : selectedCandidate;
  const variants = competition ? comparisonVersions(candidates) : null;
  const historicalVariant = variants && inspectorView === "candidates" && selectedCandidate &&
    selectedCandidate.candidate_id !== variants.a?.candidate_id && selectedCandidate.candidate_id !== variants.b?.candidate_id
    ? selectedCandidate : null;
  const historicalSide = historicalVariant?.node_id === "variant_a" ? "A" : historicalVariant?.node_id === "variant_b" ? "B" : undefined;
  const screenshot = useWebScreenshot(mission_handle, variants ? historicalVariant : preview, historicalSide);

  const reviewer = useReviewer(selectedCandidate, catalog, graph.nodes);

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
    setGateCommands(readGateCommands());
  }, [workflowRun.mission_id, gateRevision]);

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
  function selectCandidate(id: string, scroll?: ScrollLogicalPosition) {
    setSelectedCandidateId(id);
    setInspectorView("candidates");
    if (scroll) requestAnimationFrame(() => document.getElementById(baseId + "-candidate-panel")?.scrollIntoView({ block: scroll }));
  }

  useEffect(() => {
    if (!attentionTarget) return;
    if (attentionTarget.kind === "candidate") {
      selectCandidate(attentionTarget.id);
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

  const canRetryGates = (c: WorkflowCandidateDto) => Boolean(c.gates_configured &&
    ["active", "ready_to_merge"].includes(c.status) && !hasInflightMerge);

  const outputs = useNodeOutputs(mission_handle, selectedRun);

  const awaitingHumanNodes = useMemo(
    () => latestNodeRuns.filter((n) => n.status === "awaiting_human"),
    [latestNodeRuns],
  );
  const awaitingL2Decision = awaitingHumanNodes.some(isL2GatePauseNode);
  const timedOutReview = awaitingHumanNodes.find(n => n.kind === "review" && n.error_code === "REVIEW_TIMEOUT");
  const missingEvidence = awaitingHumanNodes.some(n =>
    nodeById.get(n.node_id)?.review_target === "candidate_diff" && n.error_code === "REVIEW_UNVERIFIED");

  const completedCount = progress.completed;
  function repairFor(candidate: WorkflowCandidateDto) {
    if (effectiveBusy || workflowRun.status !== "paused_for_human" || !canRetryGates(candidate)) return;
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
    ...(selectedCandidate?.reviews.at(-1)?.suggestions ?? []),
  ])];
  const hasMultiTerminal = terminalNodes.length > 1;

  const dependency = workflowRun.dependency;
  const inputs = workflowRun.inputs;
  const recover = (action: MissionRecoveryRequest["action"]) => void onRecoverMission({ mission_handle, owner_generation, action });
  const takeover = pause_reason === "OWNER_TREE_EXIT_UNPROVEN";
  const recoverButton = (
    <button type="button" className="btn-primary" disabled={effectiveBusy} onClick={() => recover(takeover ? "force_takeover" : "resume")}>
      <NiceIcon icon={Play} />
      <span>{takeover
        ? hasInflightMerge ? "强接管对账" : "强接管恢复"
        : hasInflightMerge ? "对账未结合并" : "继续运行"}</span>
    </button>
  );
  function gateRetry(candidate?: WorkflowCandidateDto) {
    if (!candidate || !canRetryGates(candidate) || effectiveBusy) return;
    return () => void actions.handleSaveAndRunGates(candidate.candidate_id, false);
  }
  const panelProps = { baseId, activeMission, workflowRun, actions, awaitingHumanNodes, selectCandidate, gateRetry };
  const tabs = [
    { id: "node", label: completed ? "交付概览" : "运行概览" },
    { id: "candidates", label: "候选与合并 (" + candidates.length + ")", icon: ShieldCheck },
    { id: "terminals", label: "末端输出并列 (" + terminalNodes.length + ")", icon: Layout },
    { id: "events", label: "模型发言", icon: Layers },
  ] as const;

  function showChanges(candidate: WorkflowCandidateDto) {
    selectCandidate(candidate.candidate_id);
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

  function inspectVersion(candidate: WorkflowCandidateDto) {
    selectCandidate(candidate.candidate_id, "start");
  }
  const wishForm = (workflowRun.status === "running" && selectedTarget && !iteration.history) && (
    <form className="wish-form" onSubmit={event => { event.preventDefault(); void iteration.submit(); }}>
      <div className="wish-line">
        {targets.length > 1 && <select aria-label="处理节点" className="nice-select"
          value={selectedTarget} onChange={e => iteration.setTarget(e.target.value)} disabled={sendingWish}>
          {targets.map(id => <option value={id} key={id}>{nodeById.get(id)?.title ?? id}</option>)}
        </select>}
        <input className="nice-input" ref={iteration.inputRef} aria-label="修改要求" value={iteration.wish} maxLength={2000}
          placeholder="补充一条要求，在下次交接时处理"
          disabled={sendingWish} onChange={e => iteration.setWish(e.target.value)} />
        <button type="submit" className="btn-primary" disabled={iterationBusy || !iteration.wish.trim()}>
          追加要求
        </button>
      </div>
      <span className="text-muted">由「{nodeById.get(selectedTarget)?.title ?? selectedTarget}」处理，沿用剩余预算，单独记录新增要求。</span>
      {iteration.error && <p className="text-err" role="alert">{iteration.error}</p>}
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
          <button type="button" disabled={iterationBusy} className="btn-primary"
            onClick={() => void iteration.advanceQueue()}>从当前版本继续</button>}
        <button type="button" className="btn-secondary" disabled={iterationBusy}
          onClick={() => recover("abort")}>移出队列</button>
        {iteration.error && <p className="text-err">{iteration.error}</p>}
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
          <span className="wf-run-status-label">{runLabels[workflowRun.status] ?? workflowRun.status}</span>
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
            {tabs.map(tab => {
              if (tab.id === "terminals" && !hasMultiTerminal) return null;
              const selected = inspectorView === tab.id;
              return <button type="button" role="tab" key={tab.id} id={baseId + "-wf-tab-" + tab.id}
                aria-selected={selected} className={tab.id === "candidates" ? "wf-run-tab tabular-nums" : "wf-run-tab"}
                onClick={() => setInspectorView(tab.id)}
                {...(selected ? ({ focusgroupstart: "" } as Record<string, string>) : {})}>
                {"icon" in tab ? <><NiceIcon icon={tab.icon} /><span>{tab.label}</span></> : tab.label}
              </button>;
            })}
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
              onClick={() => recover("abort")}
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
          {(hasInflightMerge || (workflowRun.status === "paused_for_human" && !awaitingL2Decision && !timedOutReview && !missingEvidence)) && recoverButton}
        </div>
      </div>

      <ModelActivity mission={mission_handle} events={liveEvents}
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
        {variants && (candidates.length > 0 || !isRunning) && <VariantComparison versions={variants} mission={mission_handle}
          busy={effectiveBusy} selectedId={selectedCandidate?.candidate_id ?? null} showEvidence={inspectorView === "node"}
          repairFor={repairFor} onContinue={iteration.start} onSelect={id => selectCandidate(id, "nearest")} />}
        {!competition && inspectorView !== "candidates" && preview?.web && <WebResult
          key={`${preview.candidate_id}:${preview.candidate_head_sha}`}
          candidate={preview} mission={mission_handle} shot={screenshot}
          confirm={(preview.status === "active" || preview.status === "ready_to_merge") &&
            graph.delivery_mode !== "candidate" && preview.ready_to_merge && !hasInflightMerge && !isRunning
            ? () => void handleConfirmCandidateMerge(preview) : undefined}
          busy={effectiveBusy} />}
        {inspectorView === "node" && !competition && preview && <AcceptanceChecklist candidate={preview} onRepair={repairFor(preview)} />}
        {candidates.length === 0 && <AcceptanceChecklist planned={plannedAcceptance} />}
      </div>
      {iteration.history && <div className="version-continue-context">
        <span>续改来源 · {iteration.history.summary.goal}</span>
        <button type="button" className="btn-inline-link" disabled={iterationBusy}
          onClick={iteration.cancelHistory}>取消从历史任务续改</button>
      </div>}
      {iteration.panel && <IterationPanel key={iteration.panelKey} {...iteration.panel} />}
      <VersionTimeline current={activeMission.summary} recent={recent} run={workflowRun} busy={iterationBusy}
        inspect={inspectVersion} select={onSelectMission} start={iteration.start}
        startCompared={iteration.startCompared} />
      {!!workflowRun.requirements?.length && <div className="run-bill">
        <strong>新增要求 · {workflowRun.requirements.length} 条</strong>
        {workflowRun.requirements.map(item => {
          const row = workflowRun.nodes.find(n => n.node_id === item.node_id && n.attempt_no === item.attempt_no);
          return <p key={item.seq}>{nodeById.get(item.node_id)?.title} · 第 {item.attempt_no} 次执行 · {
            row?.started_at ? runNodeStatusLabel(row.status) : "等待交接"}　{item.request}</p>;
        })}
      </div>}
      {workflowRun.nodes.map(row => {
        const sub = row.conflict_info?.review_substitute;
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
          <button type="button" className="btn-inline-link" disabled={iterationBusy}
            onClick={() => {
              if (completed) { iteration.setWish(text); iteration.inputRef.current?.focus(); }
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
              key={`${mission_handle}:${owner_generation}`}
              workspace={activeMission.summary.workspace_handle} mission={mission_handle}
              generation={owner_generation} running={isRunning}
              revision={`${workflowRun.updated_at}:${liveEvents.findLast(ev => ev.kind === "stream_delta")?.seq ?? ""}`}
              nodes={workflowRun.nodes}
            />
          </div>
        )}
        {inspectorView === "node" && <RunNodeInspector {...panelProps} selectedSpec={selectedSpec}
          selectedRun={selectedRun} nodeRunById={nodeRunById} outputs={outputs} inspectNode={inspectNode} />}
      </div>

      {!completed && wishForm}
      {!isClosedRun(workflowRun.status) && book && <TaskBill mission={activeMission} run={workflowRun} />}

      {inspectorView === "candidates" && <CandidatePanel {...panelProps} selectedCandidate={selectedCandidate}
        nodeById={nodeById} latestNodeRuns={latestNodeRuns} historicalVariant={historicalVariant} reviewer={reviewer}
        diff={diff} screenshot={screenshot} hasInflightMerge={hasInflightMerge} recoverButton={recoverButton}
        isRunning={isRunning} iterationBusy={iterationBusy} onContinue={iteration.start}
        repairFor={repairFor} gateCommands={gateCommands} setGateCommands={setGateCommands} />}

      {inspectorView === "terminals" && hasMultiTerminal &&
        <TerminalOutputs nodes={terminalNodes} runs={nodeRunById} outputs={outputs} />}
    </section>
  );
}
