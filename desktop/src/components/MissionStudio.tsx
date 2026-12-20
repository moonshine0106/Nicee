import { useEffect, useId, useMemo, useRef, useState } from "react";
import type {
  BridgeErrorPayload,
  MissionDetailDto,
  MissionRecoveryRequest,
  StageId,
  StageModelSelection,
  WorkflowGraphDto,
  WishFile,
} from "../shared/types";
import { isStandardFourStageGraph, isWorkflowRunnable, validateWorkflowGraph } from "../shared/workflowGraph";
import { modelOptions, type MissionStudioState } from "../state/missionState";
import { collectMissionAttention, matchingAttentionDetail, resolveAttentionTarget, type AttentionItem, type AttentionTarget } from "../state/missionAttention";
import { StudioNotice } from "./ui/StudioNotice";
import { AttentionInbox } from "./studio/AttentionInbox";
import { StudioSidebar } from "./studio/StudioSidebar";
import { ModelCenter } from "./studio/ModelCenter";
import { StudioComposer } from "./studio/StudioComposer";
import { WorkflowEditor } from "./studio/WorkflowEditor";
import { WorkflowRunView } from "./studio/WorkflowRunView";

interface MissionStudioProps {
  studio: MissionStudioState;
  modelPage: StageId | "providers" | null;
  setModelPage: (page: StageId | "providers" | null) => void;
  onRefreshModels: () => void;
  draftOpen: boolean;
  setDraftOpen: (open: boolean) => void;
  onCheckModels: () => void;
  onBindWorkspace: (mode?: "open" | "create") => Promise<void>;
  onSelectPreset: (presetId: string) => void;
  onSavePreset: (name: string) => Promise<boolean>;
  onSaveWorkflowPreset: (payload: {
    preset_id?: string;
    name: string;
    stage_models: Record<StageId, StageModelSelection>;
    workflow: WorkflowGraphDto;
  }) => Promise<boolean>;
  onDeletePreset: (presetId: string) => Promise<void>;
  onApplySuggestedModels: () => void;
  onStageModelChange: (stageId: StageId, selection: StageModelSelection) => void;
  onGoalChange: (goal: string) => void;
  onPauseAfterPlanChange: (checked: boolean) => void;
  onReviewModeChange: (mode: MissionStudioState["activeWorkflow"]["review_mode"]) => void;
  onGateKindChange: (kind: MissionStudioState["gateKind"]) => void;
  onStrictGatesChange: (strict: boolean) => void;
  onGateCommandsChange: (commands: string[][]) => void;
  onPreviewWorkflowRoute?: () => Promise<void>;
  onGenerateWorkflowDag?: () => Promise<void>;
  onFilesChange: (handle: string, files: WishFile[]) => void;
  onLaunchMission: () => Promise<void>;
  onSelectMission: (missionHandle: string) => Promise<void>;
  onRecoverMission: (req: MissionRecoveryRequest) => Promise<void>;
  onOpenPendingDialog: () => void;
  onWorkflowDetailUpdated?: (detail: MissionDetailDto, continueFromView?: string) => void;
  onWorkflowActionError?: (error: BridgeErrorPayload | null) => void;
}

export function MissionStudio({
  studio,
  draftOpen,
  modelPage,
  setModelPage,
  onRefreshModels,
  setDraftOpen,
  onCheckModels,
  onBindWorkspace,
  onSelectPreset,
  onSavePreset,
  onSaveWorkflowPreset,
  onDeletePreset,
  onApplySuggestedModels,
  onStageModelChange,
  onGoalChange,
  onPauseAfterPlanChange,
  onReviewModeChange,
  onGateKindChange,
  onStrictGatesChange,
  onGateCommandsChange,
  onPreviewWorkflowRoute,
  onGenerateWorkflowDag,
  onLaunchMission,
  onFilesChange,
  onSelectMission,
  onRecoverMission,
  onOpenPendingDialog,
  onWorkflowDetailUpdated,
  onWorkflowActionError,
}: MissionStudioProps) {
  const baseId = useId();
  const [isEditingWorkflow, setIsEditingWorkflow] = useState(false);

  const catalog = useMemo(() => modelOptions(studio.workspace ?? studio.modelPreview ?? null),
    [studio.workspace, studio.modelPreview]);
  const openEditor = () => {
    onCheckModels();
    setIsEditingWorkflow(true);
  };

  const activePreset = studio.presets.find((p) => p.preset_id === studio.selectedPresetId) ?? null;
  const activeMission = studio.activeMissionDetail?.summary.mission_handle === studio.selectedMissionHandle
    ? studio.activeMissionDetail : null;
  const composing = draftOpen || (!activeMission && studio.busyAction !== "load_mission");
  const isBusy = studio.busyAction !== null;
  const controlsBusy = isBusy && studio.busyAction !== "generate_dag" && studio.busyAction !== "wait_for_models";
  const scroll = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scroll.current?.scrollTo(0, 0);
  }, [composing, activeMission?.summary.mission_handle]);

  const [localRunBusy, setLocalRunBusy] = useState(false);
  const [requested, setRequested] = useState<AttentionItem | null>(null);
  const [focus, setFocus] = useState<{ item: AttentionItem; target: AttentionTarget } | null>(null);
  const stage = useRef<HTMLDivElement>(null);
  const attention = useMemo(() => collectMissionAttention(studio), [
    studio.workspace, studio.missions, studio.activeMissionDetail, studio.selectedMissionHandle,
  ]);

  const attentionHandles = useMemo(() => new Set(attention.map(item => item.handle)), [attention]);

  function clearInboxNavigation() {
    setRequested(null);
    setFocus(null);
  }

  function openAttention(item: AttentionItem) {
    if (controlsBusy || localRunBusy || studio.workspace?.workspace_handle !== item.workspace) return;
    setDraftOpen(false);
    setRequested(item);
    setFocus(null);
    const summary = studio.missions.find(m => m.mission_handle === item.handle);
    if (summary && !matchingAttentionDetail(studio, summary)) void onSelectMission(item.handle);
  }

  useEffect(() => {
    if (!requested || controlsBusy || localRunBusy) return;
    setRequested(null);
    const target = resolveAttentionTarget(requested, studio, attention);
    if (!target) return;
    if (target.kind === "approval") {
      onOpenPendingDialog();
    } else {
      setFocus({ item: requested, target });
    }
  }, [requested, studio, attention, controlsBusy, localRunBusy, onOpenPendingDialog]);

  const currentTarget = focus && activeMission &&
    focus.item.handle === studio.selectedMissionHandle &&
    focus.item.handle === activeMission.summary.mission_handle &&
    focus.item.missionId === activeMission.summary.mission_id &&
    focus.item.workspace === studio.workspace?.workspace_handle &&
    focus.item.workspace === activeMission.summary.workspace_handle &&
    focus.item.generation === activeMission.summary.owner_generation ? focus.target : null;
  useEffect(() => {
    if (!currentTarget) return;
    const frame = requestAnimationFrame(() => {
      const region = stage.current;
      if (!region) return;
      const selector = currentTarget.kind === "candidate" ? (currentTarget.reconcile ?
        ".wf-candidates-panel" : ".wf-candidates-panel .wf-candidate-detail") :
        currentTarget.kind === "node" ? ".wf-run-inspector" : ".wf-run-header";
      const destination = region.querySelector<HTMLElement>(selector) ?? region;
      destination.tabIndex = -1;
      destination.focus({ preventScroll: true });
      destination.scrollIntoView({ block: "start" });
    });
    return () => cancelAnimationFrame(frame);
  }, [currentTarget]);

  const workflowValidation = useMemo(() => validateWorkflowGraph(studio.activeWorkflow), [studio.activeWorkflow]);
  const runnableStatus = useMemo(() => isWorkflowRunnable(studio.activeWorkflow), [studio.activeWorkflow]);
  const canLaunch =
    !isBusy &&
    studio.workspace !== null &&
    studio.goal.trim().length > 0 &&
    workflowValidation.runnable &&
    runnableStatus.runnable;

  const modelCenter = modelPage && (
    <ModelCenter key={studio.workspace?.workspace_handle ?? "preview"} studio={studio} catalog={catalog}
      initialPage={modelPage} onCheckModels={onCheckModels} onRefresh={onRefreshModels}
      onChangeStage={composing && !isEditingWorkflow && isStandardFourStageGraph(studio.activeWorkflow)
        ? onStageModelChange : undefined}
      onClose={() => setModelPage(null)} />
  );

  if (isEditingWorkflow) {
    return (
      <section className="studio-workspace is-editor" aria-label="协作工坊">
        {modelCenter}
        <WorkflowEditor
          activePreset={activePreset}
          initialGraph={studio.activeWorkflow}
          scanningModels={Boolean(studio.workspace?.discovery_pending || studio.modelPreview?.discovery_pending)}
          onCheckModels={onCheckModels}
          stageModels={studio.stageModels}
          catalog={catalog}
          isBusy={isBusy}
          errorBanner={studio.errorBanner}
          onSaveWorkflowPreset={onSaveWorkflowPreset}
          onClose={() => setIsEditingWorkflow(false)}
        />
      </section>
    );
  }

  return (
    <section className="studio-workspace" aria-label="协作工坊">
      {modelCenter}
      <StudioSidebar
        baseId={baseId}
        studio={studio}
        isBusy={isBusy || localRunBusy}
        composing={composing}
        onCompose={() => {
          clearInboxNavigation();
          setDraftOpen(true);
          requestAnimationFrame(() => document.getElementById(`${baseId}-goal`)?.focus());
        }}
        onBindWorkspace={(mode) => { clearInboxNavigation(); return onBindWorkspace(mode); }}
        onSelectPreset={onSelectPreset}
        onSavePreset={onSavePreset}
        onDeletePreset={onDeletePreset}
        onOpenWorkflowEditor={openEditor}
        onSelectMission={(handle) => {
          clearInboxNavigation();
          setDraftOpen(false);
          return onSelectMission(handle);
        }}
        attentionHandles={attentionHandles}
        attentionInbox={studio.workspace && <AttentionInbox items={attention} disabled={controlsBusy || localRunBusy} onOpen={openAttention} />}
      />

      <div ref={scroll} className={`studio-stage-scroll ${composing ? "is-home" : "is-running"}`}>
        <div className="studio-stage-inner">
          {composing ? (
            <StudioComposer
              onCheckModels={onCheckModels}
              onBindWorkspace={onBindWorkspace}
              baseId={baseId}
              studio={studio}
              catalog={catalog}
              isBusy={isBusy}
              canLaunch={canLaunch}
              phaseBRunnable={runnableStatus.runnable}
              phaseBReason={runnableStatus.reason}
              onApplySuggestedModels={onApplySuggestedModels}
              onConfigureModels={setModelPage}
              onOpenWorkflowEditor={openEditor}
              onGoalChange={onGoalChange}
              onPauseAfterPlanChange={onPauseAfterPlanChange}
              onReviewModeChange={onReviewModeChange}
              onGateKindChange={onGateKindChange}
              onStrictGatesChange={onStrictGatesChange}
              onGateCommandsChange={onGateCommandsChange}
              onPreviewWorkflowRoute={onPreviewWorkflowRoute}
              onGenerateWorkflowDag={onGenerateWorkflowDag}
              onFilesChange={onFilesChange}
              onLaunchMission={onLaunchMission}
            />
          ) : !activeMission ? (
            <StudioNotice kind="loading" title="正在加载任务详情…" />
          ) : (
            <div ref={stage} tabIndex={-1} role="region" aria-label="所选任务详情">
              {studio.errorBanner && (
                <div className="error-banner" role="alert">
                  <strong className="mono">{studio.errorBanner.code}</strong> {studio.errorBanner.message}
                </div>
              )}
              {activeMission.last_unanswered_approval && (
                <p role="note">
                  最近未获授权的操作：{activeMission.last_unanswered_approval.summary}。
                  {activeMission.last_unanswered_approval.status === "cancelled"
                    ? "审批请求已取消。"
                    : activeMission.last_unanswered_approval.status === "expired"
                      ? "审批已过期，未记录有效答复。"
                      : "审批等待超时，并非人工拒绝。"}
                </p>
              )}
              {activeMission.workflow_run ? (
                <WorkflowRunView
                  key={`${activeMission.summary.workspace_handle}:${activeMission.summary.mission_handle}:${activeMission.summary.owner_generation}`}
                  baseId={baseId}
                  activeMission={activeMission}
                  workflowRun={activeMission.workflow_run}
                  recent={studio.missions}
                  onSelectMission={handle => { clearInboxNavigation(); void onSelectMission(handle); }}
                  attentionTarget={currentTarget}
                  onLocalBusyChange={setLocalRunBusy}
                  onSuggestion={onGoalChange}
                  catalog={catalog}
                  liveEvents={studio.liveEvents}
                  isBusy={controlsBusy}
                  onRecoverMission={onRecoverMission}
                  onWorkflowDetailUpdated={onWorkflowDetailUpdated}
                  onWorkflowActionError={onWorkflowActionError}
                />
              ) : activeMission.summary.workflow_is_dag === false ? (
                <section className="studio-empty-stage" aria-label="旧版任务历史">
                  <h2>旧版四阶段任务</h2>
                  <p>{activeMission.summary.goal}</p>
                  <p className="text-muted">旧版任务保留历史。继续工作请新建工作流任务。</p>
                  {activeMission.summary.pause_reason && <p>{activeMission.summary.pause_reason}</p>}
                  {Boolean(activeMission.legacy_steps?.length) && (
                    <ol aria-label="四阶段执行记录">
                      {activeMission.legacy_steps?.map((step) => (
                        <li key={step.step_id}>阶段 {step.stage} · 第 {step.round_no} 轮 · {step.native_model} · {step.status}</li>
                      ))}
                    </ol>
                  )}
                  {activeMission.events.length > 0 && (
                    <ol>
                      {activeMission.events.map((event) => <li key={event.seq}>{event.summary || event.kind}</li>)}
                    </ol>
                  )}
                  {!["completed", "failed", "cancelled"].includes(activeMission.summary.status) && (
                    <button
                      type="button"
                      className="btn-secondary is-danger-text"
                      disabled={isBusy}
                      onClick={() => void onRecoverMission({
                        mission_handle: activeMission.summary.mission_handle,
                        owner_generation: activeMission.summary.owner_generation,
                        action: "abort",
                      })}
                    >
                      终止旧版任务
                    </button>
                  )}
                </section>
              ) : (
                <section className="studio-empty-stage" aria-label="任务状态">
                  <h2>{activeMission.summary.goal}</h2>
                  <p role="status">{activeMission.summary.pause_reason || "暂无工作流执行记录"}</p>
                </section>
              )}
            </div>
          )}
        </div>
      </div>

    </section>
  );
}
