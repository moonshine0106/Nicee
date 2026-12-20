import type {
  MissionSummaryDto, WorkflowCandidateDto, RetentionPolicy, VerificationStatus,
} from "./types";

export const VERIFICATION_LABELS: Record<VerificationStatus, string> = { passed: "通过", failed: "未通过", unverified: "待验证" };
export const RETENTION_LABELS: Record<RetentionPolicy, string> = { keep: "必须保留", flexible: "允许调整", retired: "已废弃" };

export function canContinue(candidate: WorkflowCandidateDto) {
  return ["active", "ready_to_merge", "superseded"].includes(candidate.status) && !candidate.has_inflight_merge;
}

export function versionName(candidate: { node_id: string; version_no: number }) {
  const side = candidate.node_id === "variant_a" ? "方案 A · " : candidate.node_id === "variant_b" ? "方案 B · " : "";
  return side + "版本 " + candidate.version_no;
}

// Keep sibling iterations visible even if the user opens an older version.
export function relatedMissions(current: MissionSummaryDto, recent: MissionSummaryDto[]) {
  const byId = new Map(recent.filter(m => m.workspace_handle === current.workspace_handle &&
    m.target_branch === current.target_branch).map(m => [m.mission_id, m]));
  byId.set(current.mission_id, current);
  const children = new Map<string, MissionSummaryDto[]>();
  for (const item of byId.values()) {
    if (!item.parent_mission_id) continue;
    const list = children.get(item.parent_mission_id) ?? [];
    list.push(item);
    children.set(item.parent_mission_id, list);
  }
  let root = current;
  const seen = new Set<string>();
  while (root.parent_mission_id && !seen.has(root.mission_id)) {
    seen.add(root.mission_id);
    const parent = byId.get(root.parent_mission_id);
    if (!parent) break;
    root = parent;
  }
  seen.clear();
  const rows: Array<{ mission: MissionSummaryDto; depth: number }> = [];
  function visit(mission: MissionSummaryDto, depth: number) {
    if (seen.has(mission.mission_id)) return;
    seen.add(mission.mission_id);
    rows.push({ mission, depth });
    const list = children.get(mission.mission_id) ?? [];
    list.sort((a,b) => a.created_at.localeCompare(b.created_at)).forEach(child => visit(child, depth + 1));
  }
  visit(root, 0);
  return rows;
}
