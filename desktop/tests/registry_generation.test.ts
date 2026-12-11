import assert from "node:assert/strict";
import test from "node:test";
import { WorkflowStateRegistry } from "../electron/security";
import type { ApprovalPromptDto, MissionDetailDto } from "../src/shared/types";

function snapshot(generation: number): MissionDetailDto {
  return {
    summary: {
      mission_id: "mission", mission_handle: "m_1", workspace_handle: "w_1",
      owner_generation: generation, goal: `goal-${generation}`, status: "running",
      current_stage: "implement", pause_reason: null, target_branch: "main",
      created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    },
    pending_approval: {
      approval_id: `approval-${generation}`, approval_handle: "",
      mission_id: "mission", mission_handle: "m_1", owner_generation: generation,
      stage_id: "implement", provider: "codex", native_model: "model", operation_kind: "edit",
      operation_summary: "Synthetic change", operation_summary_sha256: "f".repeat(64),
      risk_level: "low", created_at: "2026-01-01T00:00:00Z",
    },
    events: [],
  };
}

function isCurrentApproval(registry: WorkflowStateRegistry, approval: ApprovalPromptDto) {
  return registry.verifyApprovalGateInput({ ...approval, decision: "deny" }).ok;
}

test("old summary/detail/prompt cannot change current snapshot or active approval", () => {
  const registry = new WorkflowStateRegistry();
  const current = registry.registerMissionDetail(snapshot(3));
  assert.ok(current?.pending_approval);
  const approval = current.pending_approval;
  const older = snapshot(2);

  assert.strictEqual(registry.registerMissionSummary(older.summary), current.summary);
  assert.equal(registry.registerMissionDetail({ ...older, pending_approval: null }), undefined);
  assert.equal(registry.registerMissionDetail(older), undefined);
  assert.strictEqual(registry.registerRpcMissionDetail(older), current);
  assert.equal(registry.registerApprovalPrompt({ ...approval, owner_generation: 2 }), undefined);
  const stored = registry.getMissionByHandle(current.summary.mission_handle);
  assert.ok(stored);
  assert.equal(stored.ownerGeneration, 3);
  assert.strictEqual(stored.detail, current);
  assert.strictEqual(stored.summary, current.summary);
  assert.ok(isCurrentApproval(registry, approval));
  // Updates and withdrawals within the current generation remain valid.
  assert.ok(registry.registerMissionDetail({ ...current, pending_approval: null }));
  assert.equal(isCurrentApproval(registry, approval), false);
});

test("a newer summary never relabels an older detail or its pending approval", () => {
  const registry = new WorkflowStateRegistry();
  const first = registry.registerMissionDetail(snapshot(1));
  assert.ok(first?.pending_approval);
  const next = snapshot(2);
  registry.registerMissionSummary(next.summary);
  assert.equal(registry.getMissionByHandle(next.summary.mission_handle)?.detail, null);
  assert.equal(isCurrentApproval(registry, first.pending_approval), false);
  assert.equal(registry.registerMissionDetail(first), undefined);
  assert.equal(registry.registerRpcMissionDetail(first), undefined);
  assert.equal(registry.getMissionByHandle(next.summary.mission_handle)?.detail, null);
  const current = registry.registerMissionDetail(next);
  assert.ok(current?.pending_approval);
  assert.ok(isCurrentApproval(registry, current.pending_approval));
});

test("a higher-generation standalone approval fences older detail until its own detail arrives", () => {
  const registry = new WorkflowStateRegistry();
  const old = registry.registerMissionDetail(snapshot(1));
  assert.ok(old);
  const next = snapshot(2);
  assert.ok(next.pending_approval);
  const pushed = registry.registerApprovalPrompt(next.pending_approval);
  assert.ok(pushed);
  const stored = registry.getMissionByHandle(old.summary.mission_handle);
  assert.ok(stored);
  assert.equal(stored.ownerGeneration, 2);
  assert.equal(stored.detail, null);
  assert.equal(registry.registerMissionDetail(old), undefined);
  assert.equal(registry.registerMissionSummary(old.summary), undefined);
  const fresh = registry.registerMissionDetail(next);
  assert.ok(fresh?.pending_approval);
  assert.equal(fresh.pending_approval.approval_handle, pushed.approval_handle);
  assert.ok(isCurrentApproval(registry, pushed));
});

test("a reserved workspace handle is not usable until the bind is registered", () => {
  const registry = new WorkflowStateRegistry();
  const root = "fixture-workspace";
  const reservation = registry.reserveWorkspaceHandle(root);
  assert.equal(registry.getWorkspaceRoot(reservation), null);
  assert.equal(registry.getWorkspace(reservation), null);
  assert.equal(registry.reserveWorkspaceHandle(root), reservation);
  assert.notEqual(registry.reserveWorkspaceHandle("another-workspace"), reservation);
  const info = registry.registerWorkspace(root, {
    repo_label: "test", repo_common_dir_sha256: "a".repeat(64), target_branch: "main",
    head_sha: "b".repeat(40), working_tree_clean: true, models_catalog: [],
    git_isolation_ok: true, warnings: [],
  });
  assert.equal(info.workspace_handle, reservation);
  assert.ok(registry.getWorkspaceRoot(reservation));
});

test("an in-flight detail read cannot unregister a newly pushed same-generation approval", () => {
  const registry = new WorkflowStateRegistry();
  const old = snapshot(1);
  const before = registry.registerMissionDetail({ ...old, pending_approval: null });
  const next = registry.registerMissionDetail(old);
  assert.ok(next?.pending_approval);
  const read = registry.registerReadMissionDetail({ ...old, pending_approval: null }, before);
  assert.strictEqual(read, next);
  assert.ok(isCurrentApproval(registry, next.pending_approval));
});
