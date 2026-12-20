import type { NiceDesktopApi } from "../shared/types";
import { approvalChangedDuringRead } from "../shared/types";
import { applyMissionDetail, type MissionStudioState } from "./missionState";

type Update = (reduce: (current: MissionStudioState) => MissionStudioState) => void;

export async function selectMission(
  handle: string, api: Pick<NiceDesktopApi, "getMissionDetail">, state: MissionStudioState,
  sequence: { current: number }, update: Update,
) {
  const workspace = state.workspace?.workspace_handle;
  if (!workspace) return;
  const ticket = ++sequence.current;
  update(cur => ({ ...cur, selectedMissionHandle: handle, pendingDialog: null, busyAction: "load_mission", errorBanner: null }));
  const res = await api.getMissionDetail(handle).catch(() => null);
  update(cur => {
    if (ticket !== sequence.current || cur.selectedMissionHandle !== handle ||
        cur.workspace?.workspace_handle !== workspace) return cur;
    const loading = cur.busyAction === "load_mission";
    const next = loading ? { ...cur, busyAction: null } : cur;
    if (!res?.ok || !res.mission || res.mission.summary.mission_handle !== handle) {
      return loading ? { ...next, errorBanner: res?.error ?? { code: "UNKNOWN_HANDLE", message: "加载任务详情失败" } } : next;
    }
    return approvalChangedDuringRead(state.activeMissionDetail, cur.activeMissionDetail, res.mission)
      ? next : applyMissionDetail(next, res.mission);
  });
}
