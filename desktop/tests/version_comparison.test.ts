import assert from "node:assert/strict";
import { test } from "node:test";
import type { AcceptanceCriterionDto, MissionSummaryDto, WorkflowCandidateDto, WorkflowRunDetailDto } from "../src/shared/types";
import { canContinueComparedVersion, compareRequirements, comparisonCandidateKey, comparisonCandidates,
  comparisonMissions } from "../src/shared/versionComparison";

function criterion(id: string, overrides: Partial<AcceptanceCriterionDto> = {}): AcceptanceCriterionDto {
  return { id, requirement: id, status: "passed", source: "plan", evidence: "", verification: "", ...overrides };
}

function candidate(mission_id: string, acceptance: AcceptanceCriterionDto[] = []): WorkflowCandidateDto {
  return { mission_id, acceptance, candidate_id: "saved", candidate_head_sha: mission_id.repeat(40), status: "active",
    merge_authorizations: [] } as unknown as WorkflowCandidateDto;
}

test("compare actual requirements, including retirement and only demonstrated regressions", () => {
  const left = candidate("a", [criterion("regressed"), criterion("unverified"), criterion("lost"), criterion("retired"),
    criterion("flexible"), criterion("same"), criterion("previously-retired", { policy: "retired" })]);
  const right = candidate("b", [criterion("regressed", { status: "failed" }), criterion("unverified", { status: "unverified" }),
    criterion("retired", { policy: "retired", status: "failed" }), criterion("added"),
    criterion("flexible", { policy: "flexible", status: "failed" }), criterion("same", { policy: "keep" }),
    criterion("previously-retired", { policy: "retired" }), criterion("other", { status: "failed", regression: true })]);
  assert.deepEqual(compareRequirements(left, right)?.map(({ id, kind, regression }) => [id, kind, regression]), [
    ["regressed", "verification", true], ["unverified", "verification", false], ["lost", "removed", false],
    ["retired", "removed", false], ["flexible", "modified", false], ["added", "added", false], ["other", "added", false],
  ]);
  assert.equal(compareRequirements({ ...left, acceptance: undefined }, right), null);
  assert.deepEqual(compareRequirements(candidate("a"), candidate("b")), []);
});

test("recorded revisions of a requirement are directional and specific to the source commit", () => {
  const left = candidate("a", [criterion("day", { requirement: "背景是白天" })]);
  const right = candidate("b", [criterion("day", { requirement: "背景是白天", status: "failed", policy: "flexible" }),
    criterion("night", { requirement: "背景是夜晚" })]);
  const run = { mission_id: right.mission_id, iteration: {
    source: { mission_id: left.mission_id, candidate_id: left.candidate_id, candidate_head_sha: left.candidate_head_sha },
    new_requirements: [{ requirement: "背景是夜晚", replaces_id: "day" }],
  } } as WorkflowRunDetailDto;
  const changes = compareRequirements(left, right, undefined, run)!;
  assert.equal(changes.length, 1);
  assert.equal(changes[0].kind, "modified");
  assert.equal(changes[0].regression, false);
  assert.equal(changes[0].after?.requirement, "背景是夜晚");
  const reverse = compareRequirements(right, left, run)!;
  assert.equal(reverse.length, 1);
  assert.equal(reverse[0].after?.requirement, "背景是白天");
  const differentSource = { ...left, candidate_head_sha: "c".repeat(40) };
  assert.deepEqual(compareRequirements(differentSource, right, undefined, run)?.map(change => change.kind), ["modified", "added"]);
});

test("compare recent tasks on the exact branch and workspace, including unrelated tasks", () => {
  const current = { mission_id: "a", mission_handle: "a", goal: "current", workspace_handle: "w", target_branch: "main",
    created_at: "2026-01-01" } as MissionSummaryDto;
  const other = { ...current, mission_id: "b", mission_handle: "b", created_at: "2025-12-31" };
  assert.deepEqual(comparisonMissions(current, [other, { ...current, goal: "old copy" },
    { ...other, mission_handle: "x", workspace_handle: "foreign" }, { ...other, mission_handle: "y", target_branch: "dev" },
    { ...other, mission_handle: "z", workflow_is_dag: false }]), [current, other]);
  const old = candidate("a");
  const next = { ...old, candidate_head_sha: "b".repeat(40), version_no: 2 };
  const run = { mission_id: current.mission_id, status: "completed", candidates: [next, candidate("b"), old] } as WorkflowRunDetailDto;
  assert.deepEqual(comparisonCandidates(run), [next, old]);
  assert.notEqual(comparisonCandidateKey(old), comparisonCandidateKey(next));
  assert.equal(canContinueComparedVersion(run, old), true);
  assert.equal(canContinueComparedVersion({ ...run, status: "running" }, old), false);
  assert.equal(canContinueComparedVersion({ ...run, candidates: [{ ...next, has_inflight_merge: true }, old] }, old), false);
  assert.equal(canContinueComparedVersion(run, { ...old, status: "cleaned" }), false);
});
