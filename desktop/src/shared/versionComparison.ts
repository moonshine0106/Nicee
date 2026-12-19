import { canContinue } from "./iteration";
import type { AcceptanceCriterionDto, MissionSummaryDto, WorkflowCandidateDto, WorkflowRunDetailDto } from "./types";

export function comparisonMissions(current: MissionSummaryDto, recent: MissionSummaryDto[]) {
  const missions = new Map<string, MissionSummaryDto>();
  missions.set(current.mission_handle, current);
  for (const mission of recent) {
    if (mission.workflow_is_dag !== false && mission.workspace_handle === current.workspace_handle &&
        mission.target_branch === current.target_branch && !missions.has(mission.mission_handle)) {
      missions.set(mission.mission_handle, mission);
    }
  }
  return [...missions.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
}

export function comparisonCandidates(run?: WorkflowRunDetailDto | null) {
  return (run?.candidates ?? []).filter(candidate => candidate.mission_id === run?.mission_id &&
    Boolean(candidate.candidate_head_sha)).sort((a, b) =>
    (b.created_at ?? "").localeCompare(a.created_at ?? "") || b.version_no - a.version_no || b.attempt_no - a.attempt_no);
}

export function comparisonCandidateKey(candidate: WorkflowCandidateDto) {
  return JSON.stringify([candidate.candidate_id, candidate.candidate_head_sha]);
}

export function canContinueComparedVersion(run: WorkflowRunDetailDto, candidate: WorkflowCandidateDto) {
  return ["completed", "paused_for_human"].includes(run.status) && canContinue(candidate) &&
    !run.candidates?.some(c => c.has_inflight_merge || c.merge_authorizations.some(a =>
      a.status === "executing_git" || a.status === "ref_landed"));
}

type RequirementChange = {
  id: string;
  kind: "added" | "removed" | "modified" | "verification";
  before?: AcceptanceCriterionDto;
  after?: AcceptanceCriterionDto;
  regression: boolean;
};

function recordedReplacements(source: WorkflowCandidateDto, version: WorkflowCandidateDto, run?: WorkflowRunDetailDto) {
  const iteration = run?.iteration;
  const origin = iteration?.source;
  if (!run || !origin || version.mission_id !== run.mission_id || origin.mission_id !== source.mission_id ||
      origin.candidate_id !== source.candidate_id || origin.candidate_head_sha !== source.candidate_head_sha) return [];
  return (iteration.new_requirements ?? []).flatMap(requirement => {
    if (!requirement.replaces_id) return [];
    const before = source.acceptance?.find(item => item.id === requirement.replaces_id && item.policy !== "retired");
    const after = version.acceptance?.find(item => item.requirement === requirement.requirement && item.policy !== "retired");
    if (!before || !after || before.id === after.id || source.acceptance?.some(item => item.id === after.id)) return [];
    return [{ before, after }];
  });
}

export function compareRequirements(leftVersion: WorkflowCandidateDto, rightVersion: WorkflowCandidateDto,
  leftRun?: WorkflowRunDetailDto, rightRun?: WorkflowRunDetailDto) {
  const before = leftVersion.acceptance;
  const after = rightVersion.acceptance;
  if (!before || !after) return null;
  const left = new Map(before.map(item => [item.id, item]));
  const right = new Map(after.map(item => [item.id, item]));
  const changes: RequirementChange[] = [];
  const replacements = [...recordedReplacements(leftVersion, rightVersion, rightRun),
    ...recordedReplacements(rightVersion, leftVersion, leftRun).map(pair => ({ before: pair.after, after: pair.before }))];
  for (const pair of replacements) {
    if (!left.has(pair.before.id) || !right.has(pair.after.id)) continue;
    changes.push({ ...pair, id: pair.before.id, kind: "modified", regression: false });
    for (const id of [pair.before.id, pair.after.id]) {
      left.delete(id);
      right.delete(id);
    }
  }
  for (const id of new Set([...left.keys(), ...right.keys()])) {
    const oldItem = left.get(id);
    const newItem = right.get(id);
    const wasActive = oldItem && oldItem.policy !== "retired";
    const isActive = newItem && newItem.policy !== "retired";
    if (!wasActive && !isActive) continue;
    const regression = Boolean(wasActive && isActive && newItem.policy !== "flexible" &&
      oldItem.status === "passed" && newItem.status === "failed");
    const change = { id, before: oldItem, after: newItem, regression };
    if (!wasActive) changes.push({ ...change, kind: "added" });
    else if (!isActive) changes.push({ ...change, kind: "removed" });
    else if (oldItem.requirement !== newItem.requirement ||
        (oldItem.policy ?? "keep") !== (newItem.policy ?? "keep")) changes.push({ ...change, kind: "modified" });
    else if (oldItem.status !== newItem.status) changes.push({ ...change, kind: "verification" });
  }
  return changes.sort((a, b) => Number(b.regression) - Number(a.regression));
}
