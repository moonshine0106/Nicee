import type { NiceDesktopApi } from "../shared/types";
import type { MissionStudioState } from "./missionState";

// Share one refresh between focus, editor and picker events. Only the initial bind blocks launch.
export function createModelRefresh(
  api: Pick<NiceDesktopApi, "discoverModels">,
  current: () => MissionStudioState,
  update: (reduce: (state: MissionStudioState) => MissionStudioState) => void,
) {
  let lastHandle: string | null | undefined;
  let nextCheck = 0;
  let scanning = false;

  function markScanned(handle: string | null) {
    lastHandle = handle;
    nextCheck = Date.now() + 30_000;
  }

  async function check() {
    const { workspace, busyAction, modelPreview } = current();
    const handle = workspace?.workspace_handle ?? null;
    if (scanning || busyAction || workspace?.discovery_pending ||
        (lastHandle === handle && Date.now() < nextCheck)) return;
    scanning = true;
    if (!workspace && !modelPreview) {
      update(state => state.workspace ? state : { ...state,
        modelPreview: { models_catalog: [], providers_status: [], discovery_pending: true } });
    }
    try {
      const result = await api.discoverModels(handle, true).catch(() => null);
      const discovery = result?.ok ? result.discovery : undefined;
      if (discovery) markScanned(handle);
      update(state => {
        if (state.workspace !== workspace) return state;
        if (!workspace) return { ...state, modelPreview: discovery ?? modelPreview };
        if (!discovery) return state;
        const recovered = discovery.models_catalog.some(model => model.available);
        return { ...state, workspace: { ...workspace, ...discovery },
          errorBanner: recovered && state.errorBanner?.code === "DISCOVERY_FAILED" ? null : state.errorBanner };
      });
    } finally {
      scanning = false;
    }
  }
  return { check, markScanned };
}
