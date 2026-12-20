import { approvalChangedDuringRead } from "./shared/types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ApprovalPromptDto,
  MissionRecoveryRequest,
  NiceDesktopApi,
  StageId,
  StageModelSelection,
  WorkflowGraphDto,
} from "./shared/types";
import {
  applySuggestedModels,
  applyGateCommandsChange,
  applyGoalChange,
  applyMissionDetail,
  applyMissionList,
  applyPauseAfterPlanChange,
  applyPresetSelected,
  applyPresetsLoaded,
  applyStageModelChange,
  applyWorkflowEvent,
  applyWorkspaceBound,
  createInitialMissionState,
  draftTestSettings,
  finishModelScan,
  type MissionStudioState,
} from "./state/missionState";
import { createModelRefresh } from "./state/modelRefresh";
import { runWorkflowRoute } from "./state/routeRequest";
import { deriveStageModelsFromWorkflow, isWorkflowRunnable } from "./shared/workflowGraph";
import { ApprovalDialog } from "./components/ApprovalDialog";
import { TopBar } from "./components/TopBar";
import { MissionStudio } from "./components/MissionStudio";

declare global {
  interface Window {
    niceDesktop: NiceDesktopApi;
  }
}

export function App() {
  const [studio, setStudio] = useState<MissionStudioState>(() => createInitialMissionState());
  const [modelPage, setModelPage] = useState<StageId | "providers" | null>(null);
  const [draftOpen, setDraftOpen] = useState(false);
  const studioRef = useRef<MissionStudioState>(studio);
  studioRef.current = studio;
  const routeRequestSeqRef = useRef(0);

  // Bootstrap Mission Studio presets + workflow push event stream.
  useEffect(() => {
    let disposed = false;
    if (typeof window.niceDesktop.listPresets === "function") {
      void window.niceDesktop.listPresets().then((presets) => {
        if (!disposed) {
          setStudio((cur) => applyPresetsLoaded(cur, presets));
        }
      });
    }
    const unsubWorkflow =
      typeof window.niceDesktop.onWorkflowEvent === "function"
        ? window.niceDesktop.onWorkflowEvent((ev) => {
            if (!disposed) {
              setStudio((cur) => applyWorkflowEvent(cur, ev));
            }
          })
        : () => {};
    return () => {
      disposed = true;
      unsubWorkflow();
    };
  }, []);

  const refresh = useMemo(() => createModelRefresh(window.niceDesktop, () => studioRef.current, setStudio), []);
  useEffect(() => {
    const onFocus = () => {
      const state = studioRef.current;
      if (state.workspace || state.modelPreview) void refresh.check();
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [refresh]);

  const scanModels = useCallback(async (workspace: NonNullable<MissionStudioState["workspace"]>, suggest: boolean) => {
    const res = await window.niceDesktop.discoverModels(workspace.workspace_handle).catch(() => null);
    if (res?.ok) refresh.markScanned(workspace.workspace_handle);
    setStudio(cur => finishModelScan(cur, workspace, suggest, res));
  }, [refresh]);

  const handleBindWorkspace = useCallback(async (mode: "open" | "create" = "open") => {
    const busyAction = mode === "create" ? "create_project" : "bind_workspace";
    setStudio((cur) => ({ ...cur, busyAction, errorBanner: null }));
    try {
      const outcome = await window.niceDesktop.selectWorkspaceDialog(mode);
      if (outcome.cancelled) {
        setStudio((cur) => ({ ...cur, busyAction: null }));
        return;
      }
      if (outcome.error || !outcome.workspace) {
        setStudio((cur) => ({
          ...cur,
          busyAction: null,
          errorBanner: outcome.error ?? { code: "WORKER_UNAVAILABLE", message: "无法绑定仓库" },
        }));
        return;
      }
      const ws = outcome.workspace;
      setDraftOpen(Boolean(studioRef.current.goal.trim()));
      setStudio((cur) => applyWorkspaceBound({ ...cur, busyAction: null }, ws));
      if (ws.discovery_pending) void scanModels(ws, !studioRef.current.workspace);
      const listRes = await window.niceDesktop.listMissions(ws.workspace_handle);
      if (listRes.ok) {
        const scopedMissions = listRes.missions.filter((m) => m.workspace_handle === ws.workspace_handle);
        setStudio((cur) => cur.workspace?.workspace_handle === ws.workspace_handle
          ? applyMissionList(cur, scopedMissions)
          : cur);
        if (scopedMissions.length > 0) {
          const before = studioRef.current.activeMissionDetail;
          const detailRes = await window.niceDesktop.getMissionDetail(scopedMissions[0].mission_handle);
          if (detailRes.ok && detailRes.mission) {
            setStudio((cur) => cur.workspace?.workspace_handle === ws.workspace_handle &&
              !approvalChangedDuringRead(before, cur.activeMissionDetail, detailRes.mission!)
              ? applyMissionDetail(cur, detailRes.mission!)
              : cur);
          }
        }
      }
    } catch (err) {
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: { code: "WORKER_UNAVAILABLE", message: String(err) },
      }));
    }
  }, [scanModels]);

  const handleRefreshModels = useCallback(async () => {
    const workspace = studioRef.current.workspace;
    if (!workspace) return refresh.rescanPreview();
    if (workspace.discovery_pending || studioRef.current.busyAction) return;
    const pending = { ...workspace, discovery_pending: true };
    setStudio(cur => cur.workspace === workspace ? { ...cur, workspace: pending } : cur);
    await scanModels(pending, false);
  }, [scanModels, refresh]);

  const handleSavePreset = useCallback(async (name: string) => {
    setStudio((cur) => ({ ...cur, busyAction: "save_preset", errorBanner: null }));
    const res = await window.niceDesktop
      .savePreset({
        name,
        stage_models: studioRef.current.stageModels,
        workflow_version: 2,
        workflow: studioRef.current.activeWorkflow,
      })
      .catch(() => null);
    const saved = res?.preset;
    if (!res?.ok || !saved) {
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res?.error ?? { code: "PRESET_SAVE_FAILED", message: "保存预设失败" },
      }));
      return false;
    }
    const presets = await window.niceDesktop.listPresets().catch(() => null);
    routeRequestSeqRef.current += 1;
    setStudio((cur) => {
      const otherPresets = (presets ?? cur.presets).filter((preset) => preset.preset_id !== saved.preset_id);
      return applyPresetsLoaded(
        { ...cur, selectedPresetId: saved.preset_id, busyAction: null, errorBanner: null },
        [...otherPresets, saved],
      );
    });
    return true;
  }, []);

  const handleSaveWorkflowPreset = useCallback(
    async (payload: {
      preset_id?: string;
      name: string;
      stage_models: Record<StageId, StageModelSelection>;
      workflow: WorkflowGraphDto;
    }) => {
      setStudio((cur) => ({ ...cur, busyAction: "save_preset", errorBanner: null }));
      const res = await window.niceDesktop
        .savePreset({
          preset_id: payload.preset_id,
          name: payload.name,
          stage_models: payload.stage_models,
          workflow_version: 2,
          workflow: payload.workflow,
        })
        .catch(() => null);
      const saved = res?.preset;
      if (!res?.ok || !saved) {
        setStudio((cur) => ({
          ...cur,
          busyAction: null,
          errorBanner: res?.error ?? { code: "PRESET_SAVE_FAILED", message: "保存工作流预设失败" },
        }));
        return false;
      }
      const presets = await window.niceDesktop.listPresets().catch(() => null);
      routeRequestSeqRef.current += 1;
      setStudio((cur) => {
        const otherPresets = (presets ?? cur.presets).filter((preset) => preset.preset_id !== saved.preset_id);
        return applyPresetsLoaded(
          { ...cur, selectedPresetId: saved.preset_id, busyAction: null, errorBanner: null },
          [...otherPresets, saved],
        );
      });
      return true;
    },
    [],
  );

  const handleDeletePreset = useCallback(async (presetId: string) => {
    setStudio((cur) => ({ ...cur, busyAction: "delete_preset", errorBanner: null }));
    const res = await window.niceDesktop.deletePreset(presetId);
    if (!res.ok) {
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res.error ?? { code: "INVALID_ARGS", message: "删除预设失败" },
      }));
      return;
    }
    const presets = await window.niceDesktop.listPresets();
    routeRequestSeqRef.current += 1;
    setStudio((cur) => ({
      ...applyPresetsLoaded({ ...cur, selectedPresetId: "default-three-model-loop" }, presets),
      busyAction: null,
    }));
  }, []);

  const handlePreviewWorkflowRoute = useCallback(
    () => runWorkflowRoute("preview_route", window.niceDesktop, studioRef.current, routeRequestSeqRef, setStudio),
    [],
  );
  const handleGenerateWorkflowDag = useCallback(
    () => runWorkflowRoute("generate_dag", window.niceDesktop, studioRef.current, routeRequestSeqRef, setStudio),
    [],
  );

  const handleLaunchMission = useCallback(async () => {
    const snap = studioRef.current;
    if (!snap.workspace || !snap.goal.trim()) return;
    if (snap.workspace.discovery_pending) {
      setStudio(cur => cur.workspace === snap.workspace ? {
        ...cur, busyAction: cur.busyAction === "wait_for_models" ? null : "wait_for_models", errorBanner: null,
      } : cur);
      return;
    }
    const phaseBCheck = isWorkflowRunnable(snap.activeWorkflow);
    if (!phaseBCheck.runnable) {
      setStudio((cur) => ({
        ...cur, busyAction: null,
        errorBanner: {
          code: "WORKFLOW_EXECUTION_UNSUPPORTED",
          message: phaseBCheck.reason ?? "当前工作流不可运行。",
        },
      }));
      return;
    }
    setStudio((cur) => ({ ...cur, busyAction: "launch_mission", errorBanner: null }));
    const launchStageModels = deriveStageModelsFromWorkflow(snap.activeWorkflow, snap.stageModels);
    const isRoutedOrGenerated = snap.workflowSource !== "manual";
    const useAutoTemplateRoute = !isRoutedOrGenerated && !snap.hasCustomWorkflowConfig;
    const res = await window.niceDesktop.launchMission({
      workspace_handle: snap.workspace.workspace_handle,
      goal: snap.goal,
      attachments: snap.attachments,
      stage_models: launchStageModels,
      review_mode: snap.activeWorkflow.review_mode ?? "standard",
      pause_after_plan_approved: snap.pauseAfterPlanApproved,
      ...draftTestSettings(snap.gateCommands, snap.gateKind),
      gate_mode: snap.gateMode,
      ...(useAutoTemplateRoute
        ? { auto_route_mode: "template" as const }
        : { workflow: snap.activeWorkflow }),
      ...(isRoutedOrGenerated
        ? {
            workflow_source: snap.workflowSource,
            enforce_generated_policy: true,
            ...(snap.declaredProtectedPaths.length > 0
              ? { declared_protected_paths: snap.declaredProtectedPaths }
              : {}),
          }
        : {}),
    });
    if (!res.ok) {
      if (res.error?.code === "COMPETITION_PREVIEW_REQUIRED") {
        await runWorkflowRoute("preview_route", window.niceDesktop, snap, routeRequestSeqRef, setStudio);
        return;
      }
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res.error ?? { code: "WORKER_UNAVAILABLE", message: "启动协作任务失败" },
      }));
      return;
    }
    setDraftOpen(false);
    setStudio((cur) => {
      const next = cur.goal === snap.goal ? applyGoalChange(cur, "") : cur;
      if (!res.mission) return { ...next, busyAction: null };
      return applyMissionDetail(
        { ...next, attachments: [], busyAction: null, selectedMissionHandle: res.mission.summary.mission_handle },
        res.mission,
      );
    });
  }, []);

  useEffect(() => {
    if (studio.busyAction === "wait_for_models" && studio.workspace?.discovery_pending === false) {
      void handleLaunchMission();
    }
  }, [studio.busyAction, studio.workspace, handleLaunchMission]);

  const handleSelectMission = useCallback(async (missionHandle: string) => {
    setStudio((cur) => ({ ...cur, selectedMissionHandle: missionHandle, pendingDialog: null, busyAction: "load_mission", errorBanner: null }));
    const before = studioRef.current.activeMissionDetail;
    const res = await window.niceDesktop.getMissionDetail(missionHandle);
    if (!res.ok || !res.mission) {
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res.error ?? { code: "UNKNOWN_HANDLE", message: "加载任务详情失败" },
      }));
      return;
    }
    setStudio((cur) => {
      const next = { ...cur, busyAction: null };
      return approvalChangedDuringRead(before, cur.activeMissionDetail, res.mission!) ? next : applyMissionDetail(next, res.mission!);
    });
  }, []);

  useEffect(() => window.niceDesktop.onNoticeOpen((workspace, handle) => {
    if (studioRef.current.workspace?.workspace_handle !== workspace) return;
    setDraftOpen(false);
    void handleSelectMission(handle);
  }), [handleSelectMission]);

  const handleRecoverMission = useCallback(async (req: MissionRecoveryRequest) => {
    setStudio((cur) => ({ ...cur, busyAction: `recover_${req.action}`, errorBanner: null }));
    const res = await window.niceDesktop.recoverMission(req);
    if (!res.ok) {
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res.error ?? { code: "INVALID_ARGS", message: "任务恢复操作失败" },
      }));
      return;
    }
    if (!res.mission) {
      setStudio((cur) => (cur.busyAction === `recover_${req.action}` ? { ...cur, busyAction: null } : cur));
      return;
    }
    setStudio((cur) => applyMissionDetail({ ...cur, busyAction: null }, res.mission!));
  }, []);

  const handleResolveApproval = useCallback(async (approval: ApprovalPromptDto, decision: "approve" | "deny") => {
    const action = `approval:${approval.approval_handle}`;
    setStudio((cur) => ({ ...cur, busyAction: action, errorBanner: null }));
    const res = await window.niceDesktop.resolveApproval({
      approval_handle: approval.approval_handle,
      mission_handle: approval.mission_handle,
      mission_id: approval.mission_id,
      owner_generation: approval.owner_generation,
      operation_summary_sha256: approval.operation_summary_sha256,
      decision,
    }).catch((err) => ({ ok: false, cancelled: false, error: { code: "WORKER_UNAVAILABLE", message: String(err) } }));
    setStudio((cur) => {
      if (cur.busyAction !== action) return cur;
      const next = { ...cur, busyAction: null };
      if (cur.pendingDialog?.approval.approval_handle !== approval.approval_handle) return next;
      if (!res.ok || res.cancelled) return { ...next, errorBanner: res.error ?? null };
      const detail = cur.activeMissionDetail;
      return { ...next, pendingDialog: null, activeMissionDetail:
        detail?.pending_approval?.approval_handle === approval.approval_handle
          ? { ...detail, pending_approval: null } : detail };
    });
  }, []);

  return (
    <div className="app-shell">
      <TopBar studio={studio} onOpenModels={() => setModelPage("providers")} onBindWorkspace={(mode) => void handleBindWorkspace(mode)} />

      <main className="workbench is-studio">
        <MissionStudio
          modelPage={modelPage}
          setModelPage={setModelPage}
          onRefreshModels={handleRefreshModels}
          draftOpen={draftOpen}
          setDraftOpen={setDraftOpen}
          onCheckModels={refresh.check}
          studio={studio}
          onBindWorkspace={handleBindWorkspace}
          onSelectPreset={(presetId) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyPresetSelected(cur, presetId));
          }}
          onSavePreset={handleSavePreset}
          onSaveWorkflowPreset={handleSaveWorkflowPreset}
          onDeletePreset={handleDeletePreset}
          onApplySuggestedModels={() => { routeRequestSeqRef.current++; setStudio(applySuggestedModels); }}
          onStageModelChange={(stageId: StageId, sel: StageModelSelection) =>
            setStudio((cur) => applyStageModelChange(cur, stageId, sel))
          }
          onGoalChange={(goal) => {
            routeRequestSeqRef.current += 1;
            setDraftOpen(true);
            setStudio((cur) => applyGoalChange(cur, goal));
          }}
          onPauseAfterPlanChange={(checked) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyPauseAfterPlanChange(cur, checked));
          }}
          onReviewModeChange={(review_mode) => setStudio(cur => ({
            ...cur, activeWorkflow: { ...cur.activeWorkflow, review_mode },
          }))}
          onGateKindChange={(gateKind) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyGateCommandsChange({ ...cur, gateKind }, cur.gateCommands));
          }}
          onStrictGatesChange={(strict) => setStudio((cur) => ({
            ...cur, busyAction: cur.busyAction === "wait_for_models" ? null : cur.busyAction,
            gateMode: strict ? "strict_offline" : "local",
          }))}
          onGateCommandsChange={(commands) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyGateCommandsChange(cur, commands));
          }}
          onPreviewWorkflowRoute={handlePreviewWorkflowRoute}
          onGenerateWorkflowDag={handleGenerateWorkflowDag}
          onFilesChange={(handle, attachments) => setStudio(cur => cur.workspace?.workspace_handle === handle
            ? { ...cur, attachments } : cur)}
          onLaunchMission={handleLaunchMission}
          onSelectMission={handleSelectMission}
          onRecoverMission={handleRecoverMission}
          onOpenPendingDialog={() => {
            const detail = studioRef.current.activeMissionDetail;
            if (!detail) return;
            if (detail.pending_approval) {
              setStudio((cur) => ({
                ...cur,
                pendingDialog: { kind: "approval", approval: detail.pending_approval! },
              }));
            }
          }}
          onWorkflowDetailUpdated={(detail, continueFromView) =>
            setStudio((cur) => {
              const follow = detail.workflow_run?.parent_mission_id;
              const select = follow && (follow === cur.activeMissionDetail?.summary.mission_id ||
                (continueFromView === cur.selectedMissionHandle &&
                  continueFromView === cur.activeMissionDetail?.summary.mission_handle));
              return applyMissionDetail({ ...cur, busyAction: null, errorBanner: null,
                ...(select ? { selectedMissionHandle: detail.summary.mission_handle } : {}) }, detail);
            })
          }
          onWorkflowActionError={(err) => setStudio((cur) => ({ ...cur, busyAction: null, errorBanner: err }))}
        />
      </main>
      {studio.pendingDialog && <ApprovalDialog
        key={studio.pendingDialog.approval.approval_handle}
        pending={studio.pendingDialog}
        busy={studio.busyAction !== null && studio.busyAction !== "generate_dag" && studio.busyAction !== "wait_for_models"}
        error={studio.errorBanner?.message}
        onApproveTool={(apr) => void handleResolveApproval(apr, "approve")}
        onDenyTool={(apr) => void handleResolveApproval(apr, "deny")}
      />}
    </div>
  );
}
