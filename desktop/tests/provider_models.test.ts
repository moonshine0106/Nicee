import assert from "node:assert/strict";
import test from "node:test";
import { ACTIVE_PROVIDERS, type BoundWorkspaceInfo, type ModelCatalogEntry } from "../src/shared/types";
import { DEFAULT_BUILT_IN_PRESET, validateStageModelSelection, validatePresetRecord } from "../electron/security";
import { applyWorkspaceBound, applyPresetsLoaded, applyStageModelChange, applySuggestedModels,
  createInitialMissionState, DEFAULT_STAGE_MODELS, FALLBACK_MODEL_CATALOG, modelOptions } from "../src/state/missionState";
import { validateWorkflowGraph } from "../src/shared/workflowGraph";
import { createModelRefresh } from "../src/state/modelRefresh";
import { changeProvider, filterModels, pickModel, providerRows, stageIssue } from "../src/shared/modelCenter";
import { modelChoices, providerChoiceLabel } from "../src/shared/providerModels";
import { buildIsolatedPythonEnv } from "../electron/workflowClient";

const dsh: ModelCatalogEntry = { provider: "deepseek_harness", native_model: "deepseek-official/model",
  available: true, supported_reasoning_levels: ["off", "high"] };
const op: ModelCatalogEntry = { provider: "opencode", native_model: "local/model", available: true,
  supported_reasoning_levels: ["medium"] };
function ws(models_catalog: ModelCatalogEntry[], handle = "w_1"): BoundWorkspaceInfo {
  return { workspace_handle: handle, repo_label: "fixture", models_catalog, repo_common_dir_sha256: "", target_branch: "main",
    head_sha: "", working_tree_clean: true, git_isolation_ok: true, warnings: [] };
}
test("template, scanning and detected Codex options do not confuse availability", () => {
  const sol = FALLBACK_MODEL_CATALOG.find(m => m.provider === "codex")!;
  const option = (workspace: BoundWorkspaceInfo | null) => modelOptions(workspace).find(m => m.provider === "codex")!;
  assert.equal(option(null).label, "gpt-6.2-sol（绑定项目后检测）");
  assert.equal(option(null).available, false);
  assert.equal(option({ ...ws([]), discovery_pending: true }).label, "gpt-6.2-sol（扫描中）");
  assert.equal(option(ws([])).label, "gpt-6.2-sol（扫描失败）");
  assert.equal(option(ws([sol])).label, "gpt-6.2-sol（未检测到）");
  const live = { ...sol, available: true };
  assert.equal(option(ws([live])).label, live.native_model);
  assert.equal(option({ ...ws([live]), discovery_pending: true }).label, "gpt-6.2-sol（扫描中）");
  assert.equal(option(ws([live])).available, true);
});
test("only registered providers are admitted; four-stage graph round trips and dsh accepts off", () => {
  assert.equal(ACTIVE_PROVIDERS.length, 5);
  assert.ok(ACTIVE_PROVIDERS.includes("claude_code"));
  assert.equal(FALLBACK_MODEL_CATALOG.some(m => m.available), false);
  for (const provider of ACTIVE_PROVIDERS) {
    const sel = { ...DEFAULT_STAGE_MODELS.plan, provider, reasoning_level: provider === "deepseek_harness" ? "off" : "high" };
    assert.ok(validateStageModelSelection(sel));
    const state = applyStageModelChange(createInitialMissionState(), "plan", sel);
    assert.ok(validateWorkflowGraph(state.activeWorkflow).runnable);
    assert.ok(validatePresetRecord({ ...DEFAULT_BUILT_IN_PRESET, stage_models: state.stageModels, workflow: state.activeWorkflow }));
  }
  for (const provider of ["claude","shell","unknown"]) {
    assert.equal(validateStageModelSelection({ ...DEFAULT_STAGE_MODELS.plan, provider }), null);
  }
});
test("first bind adapts pristine template to two providers or one; explicit presets/drafts require consent", () => {
  const fresh = createInitialMissionState();
  const first = applyWorkspaceBound(fresh, ws([op, dsh]));
  assert.equal(first.stageModels.plan.provider, "deepseek_harness");
  assert.equal(first.stageModels.code_review.provider, "opencode");
  assert.deepEqual(applyPresetsLoaded(first, [DEFAULT_BUILT_IN_PRESET]).stageModels, first.stageModels);
  assert.equal(applyWorkspaceBound(fresh, ws([dsh])).stageModels.code_review.native_model, dsh.native_model);
  assert.deepEqual(applyWorkspaceBound(fresh, ws([{ ...dsh, available: false }])).stageModels, fresh.stageModels);
  const custom = { ...DEFAULT_BUILT_IN_PRESET, preset_id: "saved", name: "My template" };
  const selected = applyPresetsLoaded(fresh, [custom]);
  const bound = applyWorkspaceBound(selected, ws([op]));
  assert.deepEqual(bound.stageModels, selected.stageModels);
  const suggested = applySuggestedModels(bound);
  assert.equal(suggested.stageModels.implement.provider, "opencode");
  assert.deepEqual(suggested.presets[0], custom);
  assert.equal(custom.stage_models.implement.provider, "antigravity");
  const edit = applyStageModelChange(fresh, "plan", { ...DEFAULT_STAGE_MODELS.plan, native_model: "my-edited-model" });
  assert.equal(applyWorkspaceBound(edit, ws([op])).stageModels.plan.native_model, "my-edited-model");
});
test("Claude Code is selectable only after successful discovery", () => {
  const fresh = createInitialMissionState();
  const cc: ModelCatalogEntry = { provider: "claude_code", native_model: "sonnet", available: true,
    supported_reasoning_levels: ["medium", "high"] };
  assert.deepEqual(applyWorkspaceBound(fresh, ws([{ ...cc, available: false }])).stageModels, fresh.stageModels);
  const bound = applyWorkspaceBound(fresh, ws([cc]));
  assert.equal(bound.stageModels.implement.provider, "claude_code");
  assert.equal(bound.stageModels.code_review.native_model, "sonnet");
  assert.equal(modelOptions(ws([cc])).find(m => m.provider === "claude_code")?.available, true);
});
test("automatic refresh groups all agents, coalesces rapid checks and leaves the draft untouched", async () => {
  let state = createInitialMissionState();
  const graph = state.activeWorkflow;
  const models = ACTIVE_PROVIDERS.map(provider => ({ ...op, provider, native_model: provider + "-live" }));
  const calls: Array<string | null> = [];
  const refresh = createModelRefresh({ discoverModels: async (handle, background) => {
    assert.equal(background, true);
    calls.push(handle);
    return { ok: true, discovery: { models_catalog: models, providers_status: [] } };
  } }, () => state, reduce => { state = reduce(state); });
  await Promise.all([refresh.check(), refresh.check()]);
  assert.equal(state.workspace, null);
  assert.equal(state.modelPreview?.models_catalog.length, 5);
  state = applyWorkspaceBound(state, ws([op]));
  assert.equal(state.modelPreview, undefined);
  const boundGraph = state.activeWorkflow;
  await refresh.check();
  await refresh.check();
  assert.deepEqual(calls, [null, "w_1"]);
  assert.equal(state.activeWorkflow, boundGraph);
  assert.deepEqual(state.presets, createInitialMissionState().presets);
  assert.equal(graph.nodes.length, 4);
  for (const provider of ACTIVE_PROVIDERS) {
    const selected = { provider, native_model: provider + "-live", reasoning_level: "medium" };
    const catalog = [...state.workspace!.models_catalog, { ...op, provider, available: false }];
    assert.equal(modelChoices(catalog, selected).length, 1);
    assert.match(providerChoiceLabel(catalog, provider), /\(1\)$/);
  }
});
test("late or failed background scans never replace a rebound project or block launching", async () => {
  let state = applyWorkspaceBound(createInitialMissionState(), ws([op]));
  let fail = false;
  const refresh = createModelRefresh({ discoverModels: async () => {
    if (fail) throw new Error("disconnected");
    return { ok: true, discovery: { models_catalog: [dsh], providers_status: [] } };
  } }, () => state, reduce => { state = reduce(state); });
  const request = refresh.check();
  assert.equal(state.busyAction, null);
  assert.ok(!state.workspace?.discovery_pending);
  state = applyWorkspaceBound(state, ws([op], "w_2"));
  const rebound = state;
  await request;
  assert.equal(state, rebound);
  fail = true;
  await refresh.check();
  assert.equal(state, rebound);
});
test("tested CLI paths and explicit configuration pass into worker, raw credential env never does", () => {
  const names = ["NICE_DSH_EXE", "OPENCODE_CONFIG_DIR", "NICE_CLAUDE_EXE", "CLAUDE_CONFIG_DIR", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "OPENCODE_AUTH_CONTENT"];
  const saved = names.map(k => process.env[k]);
  try {
    for (const n of names) process.env[n] = "test-sentinel";
    const env = buildIsolatedPythonEnv();
    for (const n of names.slice(0, 4)) assert.equal(env[n], "test-sentinel");
    for (const n of names.slice(4)) assert.equal(env[n], undefined);
  } finally {
    names.forEach((n, i) => { if (saved[i] == null) delete process.env[n]; else process.env[n] = saved[i]; });
  }
});

test("provider browser separates authentication from availability and excludes fallback rows", () => {
  const rows = providerRows([dsh, { ...op, available: false }, ...FALLBACK_MODEL_CATALOG], [
    { provider: "opencode", installed: true, authenticated: null, models_available: false, status: "auth_required" },
    { provider: "deepseek_harness", installed: true, authenticated: null, models_available: true, status: "auth_unknown" },
  ]);
  const auth = rows.find(r => r.provider === "opencode")!;
  assert.equal(auth.authenticated, false);
  assert.equal(auth.models.length, 0);
  assert.equal(rows.find(r => r.provider === "deepseek_harness")!.authenticated, null);
  assert.deepEqual(rows.flatMap(r => r.models), [dsh]);
  assert.deepEqual(filterModels([op, dsh], "  OFFICIAL   high "), [dsh]);
  assert.deepEqual(filterModels([op, dsh], "unmatched"), []);
});

test("switching providers preserves supported reasoning and never silently chooses a placeholder", () => {
  const previous = { ...DEFAULT_STAGE_MODELS.plan, reasoning_level: "high" };
  const next = pickModel(dsh, previous);
  assert.equal(next.reasoning_level, "high");
  assert.equal(pickModel(op, next).reasoning_level, "medium");
  const custom = changeProvider([{ ...op, available: false }], "opencode", next);
  assert.equal(custom.native_model, "");
  assert.ok(custom.is_custom && stageIssue(custom, []));
  assert.ok(stageIssue({ ...custom, native_model: "not valid" }, []));
  assert.equal(stageIssue({ ...custom, native_model: "local/a-b:1" }, []), "");
  assert.ok(stageIssue(next, []));
  assert.ok(stageIssue({ ...next, reasoning_level: "medium" }, [dsh]));
  assert.equal(stageIssue(next, [dsh]), "");
});

test("manual global CLI refresh skips cache and preserves prior results on failure", async () => {
  let state = createInitialMissionState();
  let calls = 0;
  const refresh = createModelRefresh({ discoverModels: async (handle, background) => {
    assert.equal(handle, null);
    assert.equal(background, true);
    calls++;
    if (calls === 2) throw new Error("offline");
    return { ok: true, discovery: { models_catalog: [dsh], providers_status: [] } };
  } }, () => state, reduce => { state = reduce(state); });
  await refresh.check();
  const previous = state.modelPreview;
  const retry = refresh.rescanPreview();
  assert.ok(state.modelPreview?.discovery_pending);
  await Promise.all([retry, refresh.rescanPreview()]);
  assert.equal(calls, 2);
  assert.equal(state.modelPreview, previous);
  assert.ok(state.modelScanError);
  await refresh.rescanPreview();
  assert.equal(state.modelScanError, undefined);
  state = applyWorkspaceBound(state, ws([op]));
  await refresh.rescanPreview();
  assert.equal(calls, 3);
  assert.equal(state.modelPreview, undefined);
});
