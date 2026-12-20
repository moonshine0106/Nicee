import type {
  ApprovalPromptDto,
  WishFile,
  BoundWorkspaceInfo,
  GateMode,
  BridgeErrorPayload,
  MissionDetailDto,
  MissionEventDto,
  MissionPreset,
  MissionSummaryDto,
  ModelDiscoveryDto,
  ModelCatalogEntry,
  StageId,
  StageModelSelection,
  WorkflowEvent,
  WorkflowGraphDto,
  WorkflowRoutePreviewDto,
  WorkflowSourceKind,
} from "../shared/types";
import { suggestModel, missingModel } from "../shared/providerModels";
import { compareDecimalSeq } from "../shared/types";
import {
  cloneWorkflowGraph,
  deriveStageModelsFromWorkflow,
  isStandardFourStageGraph,
  resolvePresetWorkflow,
  stageModelsToWorkflowGraph,
  updateStageNodeModelInGraph,
} from "../shared/workflowGraph";

export type PendingAuthDialogState = { kind: "approval"; approval: ApprovalPromptDto } | null;

export const DEFAULT_STAGE_MODELS: Record<StageId, StageModelSelection> = {
  plan: { provider: "antigravity", native_model: "gemini-4-neon", reasoning_level: "high" },
  plan_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "high" },
  implement: { provider: "antigravity", native_model: "gemini-4-hydrogen", reasoning_level: "medium" },
  code_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "high" },
};

export const FALLBACK_MODEL_CATALOG: ModelCatalogEntry[] = [
  {
    provider: "antigravity",
    native_model: "gemini-4-neon",
    supported_reasoning_levels: ["medium", "high", "xhigh"],
    available: false,
    note: "Complex planning & creative architecture",
  },
  {
    provider: "antigravity",
    native_model: "gemini-4-hydrogen",
    supported_reasoning_levels: ["low", "medium", "high"],
    available: false,
    note: "Standard implementation workhorse",
  },
  {
    provider: "codex",
    native_model: "gpt-6.2-sol",
    supported_reasoning_levels: ["medium", "high"],
    available: false,
    note: "Architecture review, security audit & hard debugging",
  },
];

export type ModelOption = ModelCatalogEntry & { label: string };

type ModelPreview = ModelDiscoveryDto & { discovery_pending?: boolean };

export function modelOptions(workspace: BoundWorkspaceInfo | ModelPreview | null): ModelOption[] {
  // Presets can be edited before there is a project to scan. Never treat a placeholder as a live model.
  const catalog = workspace?.models_catalog.length ? workspace.models_catalog : FALLBACK_MODEL_CATALOG;
  return catalog.map(entry => {
    const status = workspace?.providers_status?.find(p => p.provider === entry.provider)?.status;
    let hint = "";
    if (!workspace) hint = "绑定项目后检测";
    else if (workspace.discovery_pending) hint = "扫描中";
    else if (!entry.available) {
      if (status === "not_installed") hint = "CLI 未安装";
      else if (status === "auth_required") hint = "需登录";
      else if (status === "probe_failed" || status === "error" || !workspace.models_catalog.length) hint = "扫描失败";
      else hint = "未检测到";
    }
    return { ...entry, label: hint ? `${entry.native_model}（${hint}）` : entry.native_model };
  });
}

export interface MissionStudioState {
  workspace: BoundWorkspaceInfo | null;
  modelPreview?: ModelPreview;
  modelScanError?: string;
  presets: MissionPreset[];
  selectedPresetId: string;
  stageModels: Record<StageId, StageModelSelection>;
  activeWorkflow: WorkflowGraphDto;
  goal: string;
  attachments?: WishFile[];
  pauseAfterPlanApproved: boolean;
  gateCommands: string[][];
  gateMode: GateMode;
  gateKind: "web" | "auto" | "custom";
  routePreview: WorkflowRoutePreviewDto | null;
  workflowSource: WorkflowSourceKind;
  hasCustomWorkflowConfig: boolean;
  declaredProtectedPaths: string[];
  missions: MissionSummaryDto[];
  selectedMissionHandle: string | null;
  activeMissionDetail: MissionDetailDto | null;
  liveEvents: MissionEventDto[];

  pendingDialog: PendingAuthDialogState;
  workerConnected: boolean;
  busyAction: string | null;
  errorBanner: BridgeErrorPayload | null;
}

const MAX_LIVE_EVENTS = 500;

function cloneStageModels(models: Record<StageId, StageModelSelection>): Record<StageId, StageModelSelection> {
  return {
    plan: { ...models.plan },
    plan_review: { ...models.plan_review },
    implement: { ...models.implement },
    code_review: { ...models.code_review },
  };
}

function mergeEvents(existing: MissionEventDto[], incoming: MissionEventDto[]): MissionEventDto[] {
  if (incoming.length === 0) {
    return existing;
  }
  const seen = new Set(existing.map((e) => `${e.seq}:${e.kind}:${e.ts}`));
  const combined = [...existing];
  for (const ev of incoming) {
    const key = `${ev.seq}:${ev.kind}:${ev.ts}`;
    if (!seen.has(key)) {
      seen.add(key);
      combined.push(ev);
    }
  }
  combined.sort((a, b) => compareDecimalSeq(a.seq, b.seq));
  return combined.length > MAX_LIVE_EVENTS ? combined.slice(-MAX_LIVE_EVENTS) : combined;
}

export function createInitialMissionState(): MissionStudioState {
  return {
    workspace: null,
    presets: [],
    selectedPresetId: "default-three-model-loop",
    stageModels: cloneStageModels(DEFAULT_STAGE_MODELS),
    activeWorkflow: stageModelsToWorkflowGraph(DEFAULT_STAGE_MODELS),
    goal: "",
    pauseAfterPlanApproved: false,
    gateCommands: [],
    gateMode: "local", gateKind: "web",
    routePreview: null,
    workflowSource: "manual",
    hasCustomWorkflowConfig: false,
    declaredProtectedPaths: [],

    missions: [],
    selectedMissionHandle: null,
    activeMissionDetail: null,
    liveEvents: [],

    pendingDialog: null,
    workerConnected: true,
    busyAction: null,
    errorBanner: null,
  };
}

function resetWorkflowToSelectedPreset(state: MissionStudioState): {
  stageModels: Record<StageId, StageModelSelection>;
  activeWorkflow: WorkflowGraphDto;
} {
  const currentPreset = state.presets.find((p) => p.preset_id === state.selectedPresetId) ?? state.presets[0];
  return {
    activeWorkflow: currentPreset
      ? resolvePresetWorkflow(currentPreset)
      : stageModelsToWorkflowGraph(DEFAULT_STAGE_MODELS),
    stageModels: currentPreset
      ? cloneStageModels(currentPreset.stage_models)
      : cloneStageModels(DEFAULT_STAGE_MODELS),
  };
}

export function finishModelScan(
  state: MissionStudioState, workspace: BoundWorkspaceInfo, suggest: boolean,
  result: { ok: boolean; discovery?: ModelDiscoveryDto; error?: BridgeErrorPayload } | null,
): MissionStudioState {
  if (state.workspace !== workspace) return state;
  const discovery = result?.ok ? result.discovery : undefined;
  const next = { ...state, workspace: { ...workspace, ...discovery, discovery_pending: false },
    modelScanError: discovery ? undefined : result?.error?.message || "扫描模型失败",
    errorBanner: state.errorBanner?.code === "DISCOVERY_FAILED" ? null : state.errorBanner };
  if (!discovery?.models_catalog.some(model => model.available)) {
    return { ...next, busyAction: state.busyAction === "wait_for_models" ? null : state.busyAction,
      errorBanner: result?.error ?? { code: "DISCOVERY_FAILED",
        message: discovery ? "未发现可用模型，请检查 CLI 登录状态后重新扫描。" : "扫描模型失败" } };
  }
  return suggest && !state.hasCustomWorkflowConfig && state.selectedPresetId === "default-three-model-loop"
    ? applySuggestedModels(next) : next;
}

function invalidateRoutedWorkflow(state: MissionStudioState): MissionStudioState {
  const nextBusy =
    state.busyAction === "preview_route" || state.busyAction === "generate_dag" || state.busyAction === "wait_for_models"
      ? null
      : state.busyAction;
  if (state.workflowSource !== "manual") {
    const reset = resetWorkflowToSelectedPreset(state);
    reset.activeWorkflow.review_mode = state.activeWorkflow.review_mode;
    return {
      ...state,
      ...reset,
      routePreview: null,
      workflowSource: "manual",
      declaredProtectedPaths: [],
      busyAction: nextBusy,
    };
  }
  return {
    ...state,
    routePreview: null,
    declaredProtectedPaths: [],
    busyAction: nextBusy,
  };
}

export function applyWorkspaceBound(
  state: MissionStudioState,
  workspace: BoundWorkspaceInfo,
): MissionStudioState {
  // P1-4: Switching workspaces MUST invalidate any previously routed/generated graph + source + risk declarations
  const firstFactoryBind = !state.workspace && state.selectedPresetId === "default-three-model-loop" &&
    state.workflowSource === "manual" &&
    JSON.stringify(state.activeWorkflow) === JSON.stringify(stageModelsToWorkflowGraph(DEFAULT_STAGE_MODELS));
  const reset = state.workflowSource === "manual"
    ? { stageModels: state.stageModels, activeWorkflow: state.activeWorkflow }
    : resetWorkflowToSelectedPreset(state);
  const next: MissionStudioState = {
    ...state,
    workspace,
    attachments: state.workspace?.workspace_handle === workspace.workspace_handle ? state.attachments : [],
    modelPreview: undefined,
    modelScanError: undefined,
    gateCommands: state.workspace && state.workspace.repo_common_dir_sha256 !== workspace.repo_common_dir_sha256
      ? [] : state.gateCommands,
    busyAction: state.busyAction === "wait_for_models" ? null : state.busyAction,
    ...reset,
    ...(state.workspace?.workspace_handle === workspace.workspace_handle
      ? {}
      : { gateMode: "local", gateKind: "web", missions: [], selectedMissionHandle: null, activeMissionDetail: null, liveEvents: [], pendingDialog: null }),
    routePreview: null,
    workflowSource: "manual",
    hasCustomWorkflowConfig: state.workflowSource === "manual" ? state.hasCustomWorkflowConfig : false,
    declaredProtectedPaths: [],
    errorBanner: null,
  };
  return firstFactoryBind ? applySuggestedModels(next) : next;
}

// Edits the current draft only. A recommendation never saves a preset or changes the DAG shape.
export function applySuggestedModels(state: MissionStudioState): MissionStudioState {
  const catalog = state.workspace?.models_catalog ?? [];
  if (!catalog.some(m => m.available) || state.workflowSource !== "manual") return state;
  const graph = cloneWorkflowGraph(state.activeWorkflow);
  for (const n of graph.nodes) {
    if (!missingModel(catalog, n.model)) continue;
    const next = suggestModel(catalog, n.model, n.kind === "review");
    if (next) n.model = next;
  }
  return { ...state, activeWorkflow: graph, stageModels: deriveStageModelsFromWorkflow(graph, state.stageModels) };
}

export function applyGoalChange(state: MissionStudioState, goal: string): MissionStudioState {
  return invalidateRoutedWorkflow({ ...state, goal });
}

export function applyPauseAfterPlanChange(
  state: MissionStudioState,
  pauseAfterPlanApproved: boolean,
): MissionStudioState {
  return invalidateRoutedWorkflow({ ...state, pauseAfterPlanApproved });
}

// Blank draft rows are placeholders. Preserve every argument on a real command.
export function draftTestSettings(rows: string[][], kind: MissionStudioState["gateKind"] = rows.length ? "custom" : "web") {
  const commands = rows.filter(row => row.some(arg => arg.trim() !== ""));
  return { gate_kind: kind, gate_commands: kind === "custom" ? commands : [], gate_source: kind === "auto" ? "auto" : "manual" } as const;
}

export function applyGateCommandsChange(
  state: MissionStudioState,
  gateCommands: string[][],
): MissionStudioState {
  return invalidateRoutedWorkflow({ ...state, gateCommands });
}

export function applyRoutePreviewLoaded(
  state: MissionStudioState,
  route: WorkflowRoutePreviewDto,
): MissionStudioState {
  const cloned = cloneWorkflowGraph(route.workflow);
  if (state.activeWorkflow.review_mode) cloned.review_mode = state.activeWorkflow.review_mode;
  const src: WorkflowSourceKind =
    route.source === "on_demand_generated" ? "generated" : "auto_route";
  return {
    ...state,
    activeWorkflow: cloned,
    stageModels: deriveStageModelsFromWorkflow(cloned, state.stageModels),
    routePreview: route,
    workflowSource: src,
    hasCustomWorkflowConfig: true,
    declaredProtectedPaths: [...(route.matched_protected_paths ?? [])],
    busyAction: null,
    errorBanner: null,
  };
}

export function applyPresetsLoaded(
  state: MissionStudioState,
  presets: MissionPreset[],
): MissionStudioState {
  if (presets.length === 0) {
    return state;
  }
  const current = presets.find((p) => p.preset_id === state.selectedPresetId) ?? presets[0];
  if (!state.presets.length && state.workspace && current.preset_id === "default-three-model-loop") {
    // The asynchronous initial preset read may complete after bind or a user's first edit.
    return { ...state, presets };
  }
  return applyPresetSelected({ ...state, presets }, current.preset_id);
}

export function applyPresetSelected(
  state: MissionStudioState,
  presetId: string,
): MissionStudioState {
  const found = state.presets.find((p) => p.preset_id === presetId);
  if (!found) {
    return state;
  }
  return {
    ...state,
    selectedPresetId: found.preset_id,
    routePreview: null,
    workflowSource: "manual",
    declaredProtectedPaths: [],
    busyAction: state.busyAction === "preview_route" || state.busyAction === "generate_dag" || state.busyAction === "wait_for_models" ? null : state.busyAction,
    hasCustomWorkflowConfig: found.preset_id !== "default-three-model-loop",
    stageModels: cloneStageModels(found.stage_models),
    activeWorkflow: resolvePresetWorkflow(found),
  };
}

export function applyStageModelChange(
  state: MissionStudioState,
  stageId: StageId,
  nextSelection: StageModelSelection,
): MissionStudioState {
  const nextStageModels = {
    ...state.stageModels,
    [stageId]: { ...nextSelection },
  };
  // Update ONLY the matching node's model field so custom titles, instructions, and layout positions are preserved.
  const nextWorkflow = isStandardFourStageGraph(state.activeWorkflow)
    ? updateStageNodeModelInGraph(state.activeWorkflow, stageId, nextSelection)
    : state.activeWorkflow;
  return {
    ...state,
    hasCustomWorkflowConfig: true,
    busyAction: state.busyAction === "wait_for_models" ? null : state.busyAction,
    stageModels: nextStageModels,
    activeWorkflow: nextWorkflow,
  };
}

export function applyActiveWorkflowChange(
  state: MissionStudioState,
  workflow: WorkflowGraphDto,
): MissionStudioState {
  const cloned = cloneWorkflowGraph(workflow);
  return {
    ...state,
    hasCustomWorkflowConfig: true,
    activeWorkflow: cloned,
    stageModels: deriveStageModelsFromWorkflow(cloned, state.stageModels),
  };
}

export function applyMissionList(
  state: MissionStudioState,
  missions: MissionSummaryDto[],
): MissionStudioState {
  const selectedExists =
    state.selectedMissionHandle !== null &&
    missions.some((m) => m.mission_handle === state.selectedMissionHandle);
  const nextSelected = selectedExists
    ? state.selectedMissionHandle
    : missions.length > 0
      ? missions[0].mission_handle
      : null;
  return {
    ...state,
    missions,
    selectedMissionHandle: nextSelected,
  };
}

export function applyMissionDetail(
  state: MissionStudioState,
  detail: MissionDetailDto,
): MissionStudioState {
  if (state.workspace && detail.summary.workspace_handle && detail.summary.workspace_handle !== state.workspace.workspace_handle) {
    return state;
  }
  const handle = detail.summary.mission_handle;
  const currentDetail = state.activeMissionDetail;
  if (
    currentDetail &&
    currentDetail.summary.mission_handle === handle &&
    detail.summary.owner_generation < currentDetail.summary.owner_generation
  ) {
    // Reject stale generation snapshot from out-of-order RPC/event.
    return state;
  }

  const nextMissions = state.missions.some((m) => m.mission_handle === handle)
    ? state.missions.map((m) => (m.mission_handle === handle ? detail.summary : m))
    : [detail.summary, ...state.missions];

  const isSelected = state.selectedMissionHandle === null || state.selectedMissionHandle === handle;
  const nextSelectedHandle = state.selectedMissionHandle ?? handle;
  const nextEvents = isSelected
    ? mergeEvents(
        currentDetail?.summary.mission_handle === handle ? state.liveEvents : [],
        detail.events,
      )
    : state.liveEvents;

  let nextPending: PendingAuthDialogState = state.pendingDialog;
  if (isSelected) {
    if (detail.pending_approval) {
      nextPending = { kind: "approval", approval: detail.pending_approval };
    } else if (state.pendingDialog && state.pendingDialog.approval.mission_handle === handle) {
      nextPending = null;
    }
  }

  return {
    ...state,
    missions: nextMissions,
    selectedMissionHandle: nextSelectedHandle,
    activeMissionDetail: isSelected ? detail : state.activeMissionDetail,
    liveEvents: nextEvents,
    pendingDialog: nextPending,
    errorBanner: null,
  };
}

export function applyWorkflowEvent(
  state: MissionStudioState,
  event: WorkflowEvent,
): MissionStudioState {
  if (event.type === "workflow_worker_status") {
    return {
      ...state,
      workerConnected: event.connected,
      errorBanner: event.error ?? state.errorBanner,
    };
  }
  if (event.type === "mission_state_changed") {
    return applyMissionDetail(state, event.detail);
  }
  if (event.type === "mission_events_batch") {
    if (state.selectedMissionHandle !== event.mission_handle) {
      return state;
    }
    return {
      ...state,
      liveEvents: mergeEvents(state.liveEvents, event.events),
    };
  }
  if (event.type === "approval_requested") {
    const { approval } = event;
    const currentDetail = state.activeMissionDetail;
    // Worker emits the scoped mission snapshot before its standalone approval notification.
    // Other missions stay discoverable in the inbox; never show their command on this task.
    if (!currentDetail || state.selectedMissionHandle !== approval.mission_handle ||
        currentDetail.summary.mission_handle !== approval.mission_handle ||
        currentDetail.summary.mission_id !== approval.mission_id ||
        currentDetail.summary.workspace_handle !== state.workspace?.workspace_handle ||
        currentDetail.summary.owner_generation !== approval.owner_generation ||
        currentDetail.pending_approval?.approval_handle !== approval.approval_handle) return state;
    return {
      ...state,
      pendingDialog: { kind: "approval", approval },
    };
  }
  return state;
}
