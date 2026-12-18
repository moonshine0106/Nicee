import assert from "node:assert/strict";
import { test } from "node:test";
import { deliveryResult, deliveryReview } from "../src/shared/delivery";
import type { WorkflowCandidateDto, WorkflowRunDetailDto } from "../src/shared/types";

const candidate = { candidate_id: "a", mission_id: "m", status: "active", node_id: "variant_a",
  candidate_head_sha: "head", target_base_commit_sha: "base", diff_sha256: "diff", ready_to_merge: true,
  merge_authorizations: [], reviews: [] } as unknown as WorkflowCandidateDto;

function workflow(candidates: WorkflowCandidateDto[], mode = "confirm") {
  return { mission_id: "m", snapshot: { delivery_mode: mode }, candidates, target_branch: "main" } as WorkflowRunDetailDto;
}

test("delivery never promotes historical, inflight, candidate-only or cross-mission changes", () => {
  assert.equal(deliveryResult(workflow([candidate]), false).state, "ready");
  assert.equal(deliveryResult(workflow([candidate]), true).state, "pending");
  assert.equal(deliveryResult(workflow([candidate], "candidate"), false).state, "saved");
  assert.equal(deliveryResult(workflow([candidate], "competition"), false).candidate, undefined);
  assert.equal(deliveryResult(workflow([{ ...candidate, status: "superseded" }]), false).state, "archived");
  assert.equal(deliveryResult(workflow([{ ...candidate, mission_id: "other" }]), false).state, "output");
});

test("an unrelated merge receipt or stale review cannot certify the delivered commit", () => {
  const merged = { ...candidate, status: "merged", merge_authorizations: [
    { status: "merged", candidate_id: "a", reviewed_candidate_sha: "stale",
      worktree_sync_status: "synced", merged_commit_sha: "wrong" }],
    reviews: [{ status: "valid", verdict: "approved", candidate_head_sha: "head", diff_sha256: "stale",
      target_base_commit_sha: "base", target_head_sha_at_review: "base" }] } as WorkflowCandidateDto;
  const run = workflow([merged, { ...candidate, node_id: "variant_b", candidate_id: "b" }], "competition");
  const result = deliveryResult(run, false);
  assert.equal(result.candidate, merged);
  assert.equal(result.commit, undefined);
  assert.equal(result.synced, false);
  assert.equal(deliveryReview(merged, run), "审阅已失效");
  merged.reviews[0].diff_sha256 = "diff";
  assert.equal(deliveryReview(merged, run), "审阅通过");
});
