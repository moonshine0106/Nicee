import { approvalChangedDuringRead } from "./shared/types";
import { useCallback, useEffect, useRef, useState } from "react";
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
  type MissionStudioState,
} from "./state/missionState";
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
      setStudio((cur) => applyWorkspaceBound({ ...cur, busyAction: null }, ws));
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
  }, []);

  const handleRefreshModels = useCallback(async () => {
    const handle = studioRef.current.workspace?.workspace_handle;
    if (!handle || studioRef.current.busyAction) return;
    setStudio(cur => ({ ...cur, busyAction: "discover_models" }));
    const res = await window.niceDesktop.discoverModels(handle).catch(() => null);
    setStudio(cur => {
      if (cur.workspace?.workspace_handle !== handle || cur.busyAction !== "discover_models") return cur;
      if (!res?.ok || !res.discovery) return { ...cur, busyAction: null, errorBanner: res?.error ??
        { code: "DISCOVERY_FAILED", message: "重新扫描 CLI 失败。" } };
      return { ...cur, busyAction: null, errorBanner: null, workspace: { ...cur.workspace,
        models_catalog: res.discovery.models_catalog, providers_status: res.discovery.providers_status } };
    });
  }, []);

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
    if (!snap.workspace) return;
    const phaseBCheck = isWorkflowRunnable(snap.activeWorkflow);
    if (!phaseBCheck.runnable) {
      setStudio((cur) => ({
        ...cur,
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
    const gateSource = snap.gateCommands.length === 0 ? "auto" : "manual";
    const res = await window.niceDesktop.launchMission({
      workspace_handle: snap.workspace.workspace_handle,
      goal: snap.goal,
      stage_models: launchStageModels,
      pause_after_plan_approved: snap.pauseAfterPlanApproved,
      gate_commands: snap.gateCommands,
      gate_mode: snap.gateMode,
      gate_source: gateSource,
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
      setStudio((cur) => ({
        ...cur,
        busyAction: null,
        errorBanner: res.error ?? { code: "WORKER_UNAVAILABLE", message: "启动协作任务失败" },
      }));
      return;
    }
    if (!res.mission) {
      setStudio((cur) => (cur.busyAction === "launch_mission" ? { ...cur, busyAction: null } : cur));
      return;
    }
    setStudio((cur) =>
      applyMissionDetail(
        {
          ...cur,
          busyAction: null,
          selectedMissionHandle: res.mission!.summary.mission_handle,
        },
        res.mission!,
      ),
    );
  }, []);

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
      <TopBar studio={studio} onRefreshModels={() => void handleRefreshModels()} onBindWorkspace={(mode) => void handleBindWorkspace(mode)} />

      <main className="workbench is-studio">
        <MissionStudio
          studio={studio}
          onBindWorkspace={handleBindWorkspace}
          onSelectPreset={(presetId) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => ({
              ...applyPresetSelected(cur, presetId),
              routePreview: null,
              workflowSource: "manual",
              declaredProtectedPaths: [],
              busyAction:
                cur.busyAction === "preview_route" || cur.busyAction === "generate_dag"
                  ? null
                  : cur.busyAction,
            }));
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
            setStudio((cur) => applyGoalChange(cur, goal));
          }}
          onPauseAfterPlanChange={(checked) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyPauseAfterPlanChange(cur, checked));
          }}
          onStrictGatesChange={(strict) => setStudio((cur) => ({ ...cur, gateMode: strict ? "strict_offline" : "local" }))}
          onGateCommandsChange={(commands) => {
            routeRequestSeqRef.current += 1;
            setStudio((cur) => applyGateCommandsChange(cur, commands));
          }}
          onPreviewWorkflowRoute={handlePreviewWorkflowRoute}
          onGenerateWorkflowDag={handleGenerateWorkflowDag}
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
          onWorkflowDetailUpdated={(detail) =>
            setStudio((cur) => applyMissionDetail({ ...cur, busyAction: null, errorBanner: null }, detail))
          }
          onWorkflowActionError={(err) => setStudio((cur) => ({ ...cur, busyAction: null, errorBanner: err }))}
        />
      </main>
      {studio.pendingDialog && <ApprovalDialog
        key={studio.pendingDialog.approval.approval_handle}
        pending={studio.pendingDialog}
        busy={studio.busyAction !== null}
        error={studio.errorBanner?.message}
        onApproveTool={(apr) => void handleResolveApproval(apr, "approve")}
        onDenyTool={(apr) => void handleResolveApproval(apr, "deny")}
      />}
    </div>
  );
}
