import assert from "node:assert/strict";
import test from "node:test";
import type { BoundWorkspaceInfo, GenerateWorkflowDagResult, PreviewWorkflowRouteResult, WorkflowRoutePreviewDto } from "../src/shared/types";
import { applyGoalChange, createInitialMissionState, type MissionStudioState } from "../src/state/missionState";
import { runWorkflowRoute } from "../src/state/routeRequest";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function fixture() {
  const workspace: BoundWorkspaceInfo = {
    workspace_handle: "ws-A", repo_label: "A", repo_common_dir_sha256: "a".repeat(64),
    target_branch: "main", head_sha: "b".repeat(40), working_tree_clean: true,
    models_catalog: [], git_isolation_ok: true, warnings: [],
  };
  const initial = createInitialMissionState();
  let state: MissionStudioState = { ...initial, workspace, goal: "  build  ", gateCommands: [["check", ""]] };
  const sequence = { current: 0 };
  const update = (reduce: (current: typeof state) => typeof state) => { state = reduce(state); };
  const preview = deferred<PreviewWorkflowRouteResult>();
  const secondPreview = deferred<PreviewWorkflowRouteResult>();
  const generated = deferred<GenerateWorkflowDagResult>();
  const calls: string[] = [];
  const previews = [preview, secondPreview];
  const api = {
    previewWorkflowRoute: async (request: unknown) => { calls.push("preview"); assert.deepEqual(request, expected); return previews.shift()!.promise; },
    generateWorkflowDag: async (request: unknown) => { calls.push("generate"); assert.deepEqual(request, expected); return generated.promise; },
  };
  const expected = { workspace_handle: "ws-A", goal: "  build  ", gate_commands: [["check", ""]], allow_write: true, pause_after_plan_approved: false };
  const route: WorkflowRoutePreviewDto = {
    template_id: "standard", source: "auto_route", risk_level: "low", is_high_risk: false, matched_protected_paths: [], reasons: [], warnings: [],
    requires_human_confirmation: false, recommend_on_demand_generation: false, deliverable: true, allow_write: true,
    codex_quota_pressure: "", independent_reviewer_available: true, eligible_final_review_providers: [], estimated_node_count: 0, estimated_calls: 0,
    workflow: initial.activeWorkflow,
  };
  return { get state() { return state; }, update, sequence, preview, secondPreview, generated, calls, route,
    run: (mode: "preview_route" | "generate_dag") => runWorkflowRoute(mode, api, state, sequence, update) };
}

test("late preview errors cannot clear a newer generation request; both use their own RPC", async () => {
  const f = fixture();
  const first = f.run("preview_route");
  const second = f.run("generate_dag");
  f.preview.reject(new Error("old request"));
  await first;
  assert.equal(f.state.busyAction, "generate_dag");
  assert.equal(f.state.errorBanner, null);
  f.generated.resolve({ ok: true, decision: { ...f.route, source: "on_demand_generated" } });
  await second;
  assert.deepEqual(f.calls, ["preview", "generate"]);
  assert.equal(f.state.workflowSource, "generated");
  assert.equal(f.state.busyAction, null);
});

test("two previews with identical inputs still have distinct ownership", async () => {
  const f = fixture();
  const first = f.run("preview_route");
  const second = f.run("preview_route");
  f.preview.resolve({ ok: true, route: f.route });
  await first;
  assert.equal(f.state.busyAction, "preview_route");
  assert.equal(f.state.routePreview, null);
  f.secondPreview.reject(new Error("preview offline"));
  await second;
  assert.deepEqual(f.state.errorBanner, { code: "ROUTE_PREVIEW_FAILED", message: "Error: preview offline" });
  assert.deepEqual(f.calls, ["preview", "preview"]);
});

test("opening mission history does not discard a valid preview or lose its own busy state", async () => {
  const f = fixture();
  const pending = f.run("preview_route");
  f.update((cur) => ({ ...cur, busyAction: "load_mission" }));
  f.preview.resolve({ ok: true, route: f.route });
  await pending;
  assert.equal(f.state.routePreview, f.route);
  assert.equal(f.state.busyAction, "load_mission");
});

test("an older successful response cannot overwrite the applied preview", async () => {
  const f = fixture();
  const first = f.run("generate_dag");
  const second = f.run("preview_route");
  f.preview.resolve({ ok: true, route: f.route });
  await second;
  const applied = f.state;
  f.generated.resolve({ ok: true, decision: { ...f.route, source: "on_demand_generated" } });
  await first;
  assert.equal(f.state, applied);
  assert.equal(applied.workflowSource, "auto_route");
});

test("late routes do not replace a manual graph after edits or a workspace change", async () => {
  for (const edit of ["goal", "workspace"] as const) {
    const f = fixture();
    const manual = f.state.activeWorkflow;
    const pending = f.run("preview_route");
    if (edit === "goal") {
      f.sequence.current++;
      f.update((cur) => applyGoalChange(cur, "next goal"));
    } else {
      f.update((cur) => ({ ...cur, workspace: { ...cur.workspace!, workspace_handle: "ws-B" } }));
    }
    f.preview.resolve({ ok: true, route: f.route });
    await pending;
    assert.deepEqual(f.calls, ["preview"]);
    assert.equal(f.state.activeWorkflow, manual);
    assert.equal(f.state.workflowSource, "manual");
    assert.equal(f.state.busyAction, null);
  }
});

test("failed generation reports its own error and never applies a fallback as a decision", async () => {
  const f = fixture();
  const pending = f.run("generate_dag");
  f.generated.resolve({ ok: false, fallback_decision: f.route });
  await pending;
  assert.deepEqual(f.state.errorBanner, { code: "PLANNER_GENERATION_FAILED", message: "按需生成 DAG 失败" });
  assert.equal(f.state.workflowSource, "manual");
  assert.equal(f.state.routePreview, null);
});
