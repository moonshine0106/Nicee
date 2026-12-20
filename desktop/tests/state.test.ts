import assert from "node:assert/strict";
import test from "node:test";
import { applyMissionDetail, applyMissionList, applyWorkflowEvent, createInitialMissionState } from "../src/state/missionState";
import { selectMission } from "../src/state/selectMission";
import { replaceDraftModels, runWorkflowRoute } from "../src/state/routeRequest";
import { approvalChangedDuringRead } from "../src/shared/types";
import { createWorkflowFromTemplate, WORKFLOW_TEMPLATES } from "../src/shared/workflowGraph";

test("a late route result cannot overwrite a newer draft or a later request", async () => {
  for (const change of ["goal", "workspace", "gates", "ticket", "error"]) {
    let state = { ...createInitialMissionState(), goal: "one", workspace: { workspace_handle: "ws" } };
    const sequence = { current: 0 };
    const reply = Promise.withResolvers();
    const pending = runWorkflowRoute("preview_route", { previewWorkflowRoute: () => reply.promise },
      state, sequence, reduce => { state = reduce(state); });
    if (change === "ticket") sequence.current++;
    if (change === "goal" || change === "error") state = { ...state, goal: "two" };
    if (change === "workspace") state = { ...state, workspace: { workspace_handle: "other" } };
    if (change === "gates") state = { ...state, gateCommands: [["test"]] };
    const original = state.activeWorkflow;
    reply.resolve(change === "error" ? { ok: false, error: { code: "OLD", message: "late" } }
      : { ok: true, route: { workflow: original } });
    await pending;
    assert.equal(state.activeWorkflow, original, change);
    assert.equal(state.routePreview, null, change);
    assert.equal(state.errorBanner, null, change);
    assert.equal(state.busyAction, change === "ticket" ? "preview_route" : null);
  }
});

test("approval replacement or removal wins over a stale detail read", () => {
  const summary = { workspace_handle: "ws", mission_handle: "handle", mission_id: "m", owner_generation: 1 };
  const before = { summary, pending_approval: { approval_id: "first" } };
  assert.equal(approvalChangedDuringRead(before, before, before), false);
  for (const pending_approval of [null, { approval_id: "next" }]) {
    assert.equal(approvalChangedDuringRead(before, { summary, pending_approval }, before), true);
  }
});

test("template nodes do not share writable model selections or positions", () => {
  const { stageModels } = createInitialMissionState();
  for (const { id } of WORKFLOW_TEMPLATES) {
    const build = () => createWorkflowFromTemplate(id, stageModels);
    const nodes = build().nodes;
    const saved = structuredClone(nodes);
    assert.equal(new Set(nodes.map(n => n.model)).size, nodes.length);
    for (const node of nodes) {
      node.model.native_model = "edited";
      node.position.y++;
    }
    assert.deepEqual(build().nodes, saved);
  }
});

const summary = (handle: string, generation: number, status: string, seq: string) => ({
  mission_id: handle, mission_handle: handle, workspace_handle: "ws", owner_generation: generation,
  status, view_seq: seq, updated_at: "2026-12-20T12:00:00.000000+00:00",
});
const detail = (summary, pending_approval = null) => ({ summary, events: [], pending_approval });
const push = (state, detail) => applyWorkflowEvent(state, { type: "mission_state_changed", detail });
const initial = () => ({ ...createInitialMissionState(), workspace: { workspace_handle: "ws" } });

test("an old detail, list or background event cannot roll back newer state or dismiss unrelated errors", () => {
  const old = summary("a", 1, "running", "9");
  const done = summary("a", 1, "completed", "10");
  const current = push(initial(), detail(done));
  assert.equal(applyMissionDetail(current, detail(old)).activeMissionDetail.summary.status, "completed");
  assert.equal(applyMissionList(current, [old]).missions[0], done);
  const legacy = { ...old, view_seq: undefined, updated_at: "2026-12-20T11:59:59.000000+00:00" };
  assert.equal(push(current, detail(legacy)), current);
  const b = summary("b", 3, "running", "11");
  const selected = push({ ...current, selectedMissionHandle: "b" }, detail(b));
  const banner = { code: "ERR", message: "b" };
  const state = push({ ...selected, errorBanner: banner }, detail({ ...old, owner_generation: 0, view_seq: "12" }));
  assert.equal(state.missions.find(m => m.mission_handle === "a"), done);
  assert.equal(push(state, detail(summary("a", 2, "running", "13"))).errorBanner, banner);
  assert.equal(push(current, detail({ ...done, owner_generation: 2, workspace_handle: "other" })), current);
  const paused = push(initial(), detail(summary("a", 2, "paused_for_human", "15")));
  assert.equal(push(paused, detail(summary("a", 2, "running", "16"))).activeMissionDetail.summary.status, "running");
});

test("a delayed push cannot replace or clear a newer approval, a fresh revocation can", () => {
  const prompt = { mission_handle: "a", approval_id: "second", approval_handle: "second" };
  const waiting = push(initial(), detail(summary("a", 1, "awaiting_approval", "11"), prompt));
  for (const previous of [null, { ...prompt, approval_id: "first" }]) {
    const old = detail(summary("a", 1, "running", "10"), previous);
    assert.equal(push(waiting, old).pendingDialog.approval, prompt);
  }
  assert.equal(push(waiting, detail(summary("a", 1, "running", "12"))).pendingDialog, null);
});

test("replacing missing models ends only the invalidated route request", async () => {
  for (const outcome of ["ok", "error", "new request"]) {
    let state = { ...initial(), goal: "task", workspace: { workspace_handle: "ws", models_catalog: [
      { provider: "codex", native_model: "local", available: true, supported_reasoning_levels: ["high"] },
    ] } };
    const seq = { current: 0 };
    const update = reduce => { state = reduce(state); };
    const reply = Promise.withResolvers();
    const pending = runWorkflowRoute("preview_route", { previewWorkflowRoute: () => reply.promise }, state, seq, update);
    replaceDraftModels(seq, update);
    assert.equal(state.busyAction, null);
    if (outcome === "new request") state = { ...state, busyAction: "generate_dag" };
    reply.resolve(outcome === "error" ? { ok: false } : { ok: true, route: { workflow: initial().activeWorkflow } });
    await pending;
    assert.equal(state.busyAction, outcome === "new request" ? "generate_dag" : null);
    assert.equal(state.activeWorkflow.nodes[0].model.native_model, "local");
    assert.equal(state.errorBanner, null);
  }
});

test("A to B to A ignores stale failures and delayed successes, including workspace changes", async () => {
  let state = initial();
  const seq = { current: 0 };
  const load = (handle, reply) => selectMission(handle, { getMissionDetail: () => reply.promise },
    state, seq, reduce => { state = reduce(state); });
  const first = Promise.withResolvers(), second = Promise.withResolvers(), third = Promise.withResolvers();
  const a = load("a", first), b = load("b", second), newest = load("a", third);
  first.resolve({ ok: false });
  second.resolve({ ok: true, mission: detail(summary("b", 1, "running", "2")) });
  await Promise.all([a, b]);
  assert.equal(state.busyAction, "load_mission");
  assert.equal(state.errorBanner, null);
  assert.equal(state.activeMissionDetail, null);
  third.resolve({ ok: true, mission: detail(summary("a", 1, "completed", "3")) });
  await newest;
  assert.equal(state.activeMissionDetail.summary.status, "completed");
  assert.equal(state.busyAction, null);
  const fourth = Promise.withResolvers();
  const stale = load("a", fourth);
  state = { ...initial(), workspace: { workspace_handle: "other" } };
  fourth.reject(new Error("late"));
  await stale;
  assert.equal(state.errorBanner, null);
});

test("a same-time unsequenced approval conflict requests a fresh read", () => {
  const s = { ...summary("a", 1, "running", "1"), view_seq: undefined };
  const waiting = push(initial(), detail(s, { approval_id: "p", mission_handle: "a" }));
  const conflict = push(waiting, detail(s));
  assert.equal(conflict.pendingDialog.approval.approval_id, "p");
  assert.equal(conflict.refreshMission, "a");
  assert.equal(applyMissionDetail(conflict, detail(s)).pendingDialog, null);
});

test("a newer speech generation or reconnect requests detail without consuming stale text", () => {
  const state = push(initial(), detail(summary("a", 2, "running", "9")));
  const hint = { type: "speech_available", workspace_handle: "ws", mission_handle: "a", cursor: "201" };
  for (const owner_generation of [1, 2]) {
    assert.equal(applyWorkflowEvent(state, { ...hint, owner_generation }), state);
  }
  assert.equal(applyWorkflowEvent(state, { ...hint, owner_generation: 3 }).refreshMission, "a");
  assert.equal(applyWorkflowEvent({ ...state, workerConnected: false },
    { type: "workflow_worker_status", connected: true }).refreshMission, "a");
});
