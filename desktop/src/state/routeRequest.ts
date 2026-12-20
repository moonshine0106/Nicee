import type { BridgeErrorPayload, NiceDesktopApi, WorkflowRoutePreviewDto } from "../shared/types";
import { applyRoutePreviewLoaded, applySuggestedModels, draftTestSettings, type MissionStudioState } from "./missionState";

type RouteAction = "preview_route" | "generate_dag";
type RouteApi = Pick<NiceDesktopApi, "previewWorkflowRoute" | "generateWorkflowDag">;

export async function runWorkflowRoute(
  action: RouteAction,
  api: RouteApi,
  state: MissionStudioState,
  sequence: { current: number },
  update: (reduce: (current: MissionStudioState) => MissionStudioState) => void,
): Promise<void> {
  const preview = action === "preview_route";
  if (!state.workspace || !state.goal.trim()) return;
  if (typeof (preview ? api.previewWorkflowRoute : api.generateWorkflowDag) !== "function") return;
  const ticket = ++sequence.current;
  const request = {
    workspace_handle: state.workspace.workspace_handle,
    goal: state.goal,
    allow_write: true,
    pause_after_plan_approved: state.pauseAfterPlanApproved,
    ...draftTestSettings(state.gateCommands, state.gateKind),
    gate_mode: state.gateMode,
  };
  const gateSnapshot = JSON.stringify(state.gateCommands);
  const code = preview ? "ROUTE_PREVIEW_FAILED" : "PLANNER_GENERATION_FAILED";
  update((current) => ({ ...current, busyAction: action, errorBanner: null }));
  let route: WorkflowRoutePreviewDto | null | undefined;
  let error: BridgeErrorPayload | undefined;
  try {
    if (preview) {
      const result = await api.previewWorkflowRoute(request);
      route = result.ok ? result.route : null;
      error = result.error;
    } else {
      const result = await api.generateWorkflowDag(request);
      route = result.ok ? result.decision : null;
      error = result.error;
    }
  } catch (err) {
    error = { code, message: String(err) };
  }

  // Check ownership inside the update: React may apply it after a newer request or edit.
  update((current) => {
    if (ticket !== sequence.current) return current;
    const busyAction = current.busyAction === action ? null : current.busyAction;
    if (current.workspace?.workspace_handle !== request.workspace_handle ||
        current.goal !== request.goal || current.pauseAfterPlanApproved !== request.pause_after_plan_approved ||
        current.gateKind !== state.gateKind || current.gateMode !== state.gateMode || JSON.stringify(current.gateCommands) !== gateSnapshot) {
      return busyAction === current.busyAction ? current : { ...current, busyAction };
    }
    if (route) return { ...applyRoutePreviewLoaded(current, route), busyAction };
    return { ...current, busyAction, errorBanner: error ?? {
      code, message: preview ? "智能匹配模板失败" : "按需生成 DAG 失败",
    } };
  });
}

export function replaceDraftModels(
  sequence: { current: number },
  update: (reduce: (current: MissionStudioState) => MissionStudioState) => void,
) {
  ++sequence.current;
  update(state => applySuggestedModels(state.busyAction === "preview_route" || state.busyAction === "generate_dag"
    ? { ...state, busyAction: null } : state));
}
