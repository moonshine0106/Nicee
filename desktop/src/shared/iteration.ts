import type {
  IterationInput, MissionSummaryDto, WorkflowCandidateDto, WorkflowRunDetailDto,
} from "./types";

export function canContinue(candidate: WorkflowCandidateDto) {
  return ["active", "ready_to_merge", "superseded"].includes(candidate.status) && !candidate.has_inflight_merge;
}

export function versionName(candidate: { node_id: string; version_no: number }) {
  const side = candidate.node_id === "variant_a" ? "方案 A · " : candidate.node_id === "variant_b" ? "方案 B · " : "";
  return side + "版本 " + candidate.version_no;
}

export function validIteration(run: WorkflowRunDetailDto | null | undefined, value: unknown, launch: boolean): boolean {
  if (!run || !value || typeof value !== "object" || Array.isArray(value)) return false;
  const obj = value as Partial<IterationInput> & { token?: unknown; route?: unknown };
  const keys = launch ? ["source", "policies", "token", "route"] : ["source", "policies"];
  if (Object.keys(obj).some(k => !keys.includes(k)) || !obj.policies || typeof obj.policies !== "object"
      || Array.isArray(obj.policies) || Object.keys(obj.policies).length > 128
      || Object.entries(obj.policies).some(([id, v]) => !/^[\w-]{1,128}$/.test(id) ||
        !["keep", "flexible", "retired"].includes(v))) return false;
  if (launch && (typeof obj.token !== "string" || !/^[a-f0-9]{64}$/.test(obj.token) ||
      typeof obj.route !== "string" || !["auto", "micro", "fix", "feature", "deep", "competition", "original"].includes(obj.route))) return false;
  const ref = obj.source;
  if (ref === null) return run.status === "completed";
  return !!ref && ["completed", "paused_for_human"].includes(run.status)
    && Object.keys(ref).length === 2 && !!run.candidates?.some(c =>
      c.mission_id === run.mission_id && canContinue(c) && c.candidate_id === ref.candidate_id
      && c.candidate_head_sha === ref.candidate_head_sha);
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
