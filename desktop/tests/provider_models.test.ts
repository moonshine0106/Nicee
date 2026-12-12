import assert from "node:assert/strict";
import test from "node:test";
import { ACTIVE_PROVIDERS, type BoundWorkspaceInfo, type ModelCatalogEntry } from "../src/shared/types";
import { DEFAULT_BUILT_IN_PRESET, validateStageModelSelection, validatePresetRecord } from "../electron/security";
import { applyWorkspaceBound, applyPresetsLoaded, applyStageModelChange, applySuggestedModels,
  createInitialMissionState, DEFAULT_STAGE_MODELS, FALLBACK_MODEL_CATALOG, modelOptions } from "../src/state/missionState";
import { validateWorkflowGraph } from "../src/shared/workflowGraph";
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
test("only usable Phase 1 providers are admitted; four-stage graph round trips and dsh accepts off", () => {
  assert.equal(ACTIVE_PROVIDERS.length, 4);
  assert.equal(FALLBACK_MODEL_CATALOG.some(m => m.available), false);
  for (const provider of ACTIVE_PROVIDERS) {
    const sel = { ...DEFAULT_STAGE_MODELS.plan, provider, reasoning_level: provider === "deepseek_harness" ? "off" : "high" };
    assert.ok(validateStageModelSelection(sel));
    const state = applyStageModelChange(createInitialMissionState(), "plan", sel);
    assert.ok(validateWorkflowGraph(state.activeWorkflow).runnable);
    assert.ok(validatePresetRecord({ ...DEFAULT_BUILT_IN_PRESET, stage_models: state.stageModels, workflow: state.activeWorkflow }));
  }
  for (const provider of ["claude_code","shell","unknown"]) {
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
test("tested CLI paths and explicit configuration pass into worker, raw credential env never does", () => {
  const names = ["NICE_DSH_EXE", "OPENCODE_CONFIG_DIR", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "OPENCODE_AUTH_CONTENT"];
  const saved = names.map(k => process.env[k]);
  try {
    for (const n of names) process.env[n] = "test-sentinel";
    const env = buildIsolatedPythonEnv();
    for (const n of names.slice(0, 2)) assert.equal(env[n], "test-sentinel");
    for (const n of names.slice(2)) assert.equal(env[n], undefined);
  } finally {
    names.forEach((n, i) => { if (saved[i] == null) delete process.env[n]; else process.env[n] = saved[i]; });
  }
});
