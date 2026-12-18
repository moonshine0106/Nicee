import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  DEFAULT_BUILT_IN_PRESET,
  executeNativeProjectPolicySignGate,
  executeTwoStageApprovalGate,
  MissionPresetStore,
  validateLaunchMissionRequest,
  validateRevokeProjectPolicyRequest,
  WorkflowStateRegistry,
} from "../electron/security";
import {
  buildJobLauncherArgs,
  resolveTrustedPythonExecutable,
  StdioWorkflowClient,
  WorkflowEventBatcher,
} from "../electron/workflowClient";
import {
  isValidModelId,
  isValidOpaqueHandle,
  isValidSha256Hex,
  type ApprovalPromptDto,
  type MissionDetailDto,
  type WorkflowEvent,
  type WorkflowGraphDto,
  type WorkflowNodeOutputChunkDto,
} from "../src/shared/types";
import {
  analyzeWorkflowAdvisories,
  arrangeWorkflow,
  createWorkflowFromTemplate,
  getTerminalWorkflowNodes,
  isPhaseBRunnable,
  isStandardFourStageGraph,
  isWorkflowRunnable,
  parseWorkflowGraphDetailed,
  reviewLimitText,
  stageModelsToWorkflowGraph,
  validateWorkflowGraph,
} from "../src/shared/workflowGraph";
import {
  applyActiveWorkflowChange,
  applyGateCommandsChange,
  applyGoalChange,
  applyMissionDetail,
  applyPauseAfterPlanChange,
  applyPresetSelected,
  applyPresetsLoaded,
  applyRoutePreviewLoaded,
  applyStageModelChange,
  applyWorkflowEvent,
  applyWorkspaceBound,
  createInitialMissionState,
} from "../src/state/missionState";
import { nodeOutputKey, readNodeOutput } from "../src/state/nodeOutput";

const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");

test("competition preset survives IPC with separate writers, reviews and no automatic delivery", () => {
  const graph = createWorkflowFromTemplate("competition", DEFAULT_BUILT_IN_PRESET.stage_models);
  const parsed = parseWorkflowGraphDetailed(graph);
  assert.ok(parsed.ok);
  assert.equal(parsed.graph.delivery_mode, "competition");
  assert.equal(parsed.graph.nodes.length, 6);
  assert.ok(isWorkflowRunnable(parsed.graph).runnable);
  assert.notEqual(graph.nodes[2].model, graph.nodes[4].model);
  graph.edges.at(-1)!.source_node_id = "variant_a";
  assert.equal(parseWorkflowGraphDetailed(graph).ok, false);
});

test("review limits preserve preset overrides and respect modes and explicit opt-out", () => {
  const legacy = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
  legacy.nodes[1].max_rework_rounds = 5;
  const parsed = parseWorkflowGraphDetailed(legacy);
  assert.ok(parsed.ok);
  assert.equal(legacy.review_mode, undefined);
  assert.equal(legacy.delivery_mode, undefined);
  for (const delivery_mode of ["auto_merge", "confirm", "candidate"] as const) {
    const parsed = parseWorkflowGraphDetailed({ ...legacy, delivery_mode });
    assert.ok(parsed.ok);
    assert.equal(parsed.graph.delivery_mode, delivery_mode);
  }
  assert.equal(parseWorkflowGraphDetailed({ ...legacy, delivery_mode: "unknown" }).ok, false);
  assert.match(reviewLimitText(legacy, "auto"), /打回 2 次.*自动返工 3 次/);
  assert.match(reviewLimitText({ ...legacy, review_mode: "light" }, "auto"), /打回 1 次.*自动返工 2 次/);
  legacy.review_mode = "strict";
  assert.match(reviewLimitText(legacy, "auto"), /打回 3 次.*自动返工 4 次/);
  legacy.nodes[1].max_rework_rounds = 1;
  assert.match(reviewLimitText(legacy, "custom"), /打回 1 次/);
  legacy.nodes[1].auto_rework = false;
  assert.match(reviewLimitText(legacy, "custom"), /打回 0 次/);
  const saved = parseWorkflowGraphDetailed(legacy);
  assert.ok(saved.ok);
  assert.equal(saved.graph.review_mode, "strict");
  assert.equal(saved.graph.nodes[1].auto_rework, false);
  assert.equal(saved.graph.nodes[1].max_rework_rounds, 1);
  assert.equal(parseWorkflowGraphDetailed({ ...legacy, review_mode: "wrong" }).ok, false);
});

function makeSampleDetail(overrides?: Partial<MissionDetailDto>): MissionDetailDto {
  const now = "2026-12-04T15:00:00Z";
  return {
    summary: {
      mission_handle: "m_1",
      mission_id: "msn_1",
      workspace_handle: "w_1",
      goal: "Add feature X",
      status: "awaiting_approval",
      current_stage: "implement",
      owner_generation: 2,
      pause_reason: "approval_required",
      target_branch: "main",
      created_at: now,
      updated_at: now,
      workflow_is_dag: true,
    },
    events: [
      {
        seq: "10",
        mission_handle: "m_1",
        stage_id: "plan",
        provider: "antigravity",
        native_model: "gemini-4-neon",
        kind: "stage_done",
        summary: "Plan completed",
        ts: now,
      },
    ],
    pending_approval: {
      approval_handle: "a_1",
      approval_id: "apr_1",
      mission_handle: "m_1",
      mission_id: "msn_1",
      owner_generation: 2,
      stage_id: "implement",
      provider: "antigravity",
      native_model: "gemini-4-hydrogen",
      operation_kind: "shell_command",
      operation_summary: "Run pytest",
      operation_summary_sha256: "a".repeat(64),
      risk_level: "high",
      created_at: now,
    },
    ...overrides,
  };
}

test("auto layout preserves the parallel review DAG and aligns siblings before their join", () => {
  const graph = createWorkflowFromTemplate("parallel_review", DEFAULT_BUILT_IN_PRESET.stage_models);
  const original = structuredClone(graph);
  const arranged = arrangeWorkflow(graph);
  assert.deepEqual(graph, original);
  assert.deepEqual(arrangeWorkflow(arranged), arranged);
  assert.deepEqual(arranged.edges, graph.edges);
  const withoutPosition = ({ position, ...node }: WorkflowGraphDto["nodes"][number]) => node;
  assert.deepEqual(arranged.nodes.map(withoutPosition), graph.nodes.map(withoutPosition));
  const [start, left, right, join] = arranged.nodes.map(node => node.position);
  assert.ok(start.x < left.x && left.x < join.x);
  assert.equal(left.x, right.x);
  assert.ok(left.y < right.y);
  assert.equal(join.y, (left.y + right.y) / 2);
});

test("validation helpers enforce strict model ID, opaque handle, and SHA-256 formats", () => {
  assert.equal(isValidModelId("gemini-4-neon"), true);
  assert.equal(isValidModelId("gpt-6.2-sol"), true);
  assert.equal(isValidModelId("openai/o3-mini:2026_01"), true);
  assert.equal(isValidModelId(""), false);
  assert.equal(isValidModelId("bad model with space"), false);
  assert.equal(isValidModelId("bad;rm -rf"), false);
  assert.equal(isValidModelId("a".repeat(81)), false);

  assert.equal(isValidOpaqueHandle("w_1", "w"), true);
  assert.equal(isValidOpaqueHandle("m_abc-1", "m"), true);
  assert.equal(isValidOpaqueHandle("a_99", "a"), true);
  assert.equal(isValidOpaqueHandle("w_../etc", "w"), false);
  assert.equal(isValidOpaqueHandle("m_1", "w"), false);

  assert.equal(isValidSha256Hex("f".repeat(64)), true);
  assert.equal(isValidSha256Hex("f".repeat(63)), false);
  assert.equal(isValidSha256Hex("g".repeat(64)), false);
});

test("buildJobLauncherArgs hard-rejects --unsafe-test-db in packaged mode and outside smoke mode", () => {
  assert.throws(
    () =>
      buildJobLauncherArgs({
        launcherScriptPath: "/app/nice/runtime/job_launcher.py",
        parentPid: 1234,
        isPackaged: true,
        unsafeTestDb: "/tmp/test.db",
        smokeMode: true,
        argv: ["--smoke-unsafe-test"],
      }),
    /UNSAFE_FLAG_REJECTED/,
  );

  assert.throws(
    () =>
      buildJobLauncherArgs({
        launcherScriptPath: "/app/nice/runtime/job_launcher.py",
        parentPid: 1234,
        isPackaged: true,
        smokeMode: true,
        argv: ["--unsafe-test-db=/tmp/test.db"],
      }),
    /UNSAFE_FLAG_REJECTED/,
  );

  assert.throws(
    () =>
      buildJobLauncherArgs({
        launcherScriptPath: "/app/nice/runtime/job_launcher.py",
        parentPid: 1234,
        isPackaged: false,
        unsafeTestDb: "/tmp/test.db",
        smokeMode: false,
        argv: [],
      }),
    /UNSAFE_FLAG_REJECTED/,
  );

  const allowed = buildJobLauncherArgs({
    launcherScriptPath: "/app/nice/runtime/job_launcher.py",
    parentPid: 1234,
    isPackaged: false,
    unsafeTestDb: "C:\\tmp\\smoke.db",
    smokeMode: true,
    argv: [],
  });
  assert.deepEqual(allowed.slice(0, 5), [
    "-s",
    "-E",
    "/app/nice/runtime/job_launcher.py",
    "--parent-pid",
    "1234",
  ]);
  assert.equal(allowed[5], "--unsafe-test-db");
  assert.equal(allowed[6], path.resolve("C:\\tmp\\smoke.db"));
  assert.throws(
    () =>
      buildJobLauncherArgs({
        launcherScriptPath: "/app/nice/runtime/job_launcher.py",
        parentPid: 1234,
        isPackaged: true,
        smokeMockMode: true,
        argv: [],
      }),
    /UNSAFE_FLAG_REJECTED/,
  );
  const withMock = buildJobLauncherArgs({
    launcherScriptPath: "/app/nice/runtime/job_launcher.py",
    parentPid: 1234,
    isPackaged: false,
    smokeMode: true,
    smokeMockMode: true,
    argv: [],
  });
  assert.equal(withMock.includes("--mock-mode"), true);
});

test("MissionPresetStore persists presets atomically, validates schema, and protects built-in default", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "nice_presets_"));
  try {
    const store = new MissionPresetStore(tmp);
    const initial = store.list();
    assert.equal(initial.length, 1);
    assert.equal(initial[0].preset_id, DEFAULT_BUILT_IN_PRESET.preset_id);
    assert.equal(initial[0].stage_models.plan.native_model, "gemini-4-neon");
    assert.equal(initial[0].stage_models.plan_review.native_model, "gpt-6.2-sol");
    assert.equal(initial[0].stage_models.implement.native_model, "gemini-4-hydrogen");
    assert.equal(initial[0].stage_models.code_review.native_model, "gpt-6.2-sol");

    const invalidSave = store.save({
      name: "Bad Model Preset",
      stage_models: {
        ...DEFAULT_BUILT_IN_PRESET.stage_models,
        plan: { provider: "antigravity", native_model: "bad model!", reasoning_level: "high" },
      },
    });
    assert.equal(invalidSave.ok, false);

    const saved = store.save({
      name: "All Sol Audit",
      stage_models: {
        ...DEFAULT_BUILT_IN_PRESET.stage_models,
        implement: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "high" },
      },
    });
    assert.equal(saved.ok, true);

    // No temp files left behind after atomic write.
    const leftoverTmp = fs.readdirSync(tmp).filter((f) => f.includes(".tmp."));
    assert.deepEqual(leftoverTmp, []);

    const reloaded = new MissionPresetStore(tmp).list();
    assert.equal(reloaded.length, 2);
    assert.equal(reloaded[1].name, "All Sol Audit");
    assert.equal(reloaded[1].stage_models.implement.provider, "codex");

    // Cannot delete built-in default preset.
    assert.equal(store.remove(DEFAULT_BUILT_IN_PRESET.preset_id).ok, false);

    // Can delete custom preset.
    if (saved.ok) {
      assert.equal(store.remove(saved.preset.preset_id).ok, true);
    }
    assert.equal(store.list().length, 1);

    // Corrupt JSON gracefully falls back to default preset.
    fs.writeFileSync(store.getFilePath(), "{corrupt json", "utf8");
    assert.equal(store.list()[0].preset_id, DEFAULT_BUILT_IN_PRESET.preset_id);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("WorkflowEventBatcher coalesces events over 50ms and flushes immediately before high-priority events", async () => {
  const emitted: WorkflowEvent[] = [];
  const batcher = new WorkflowEventBatcher((ev) => emitted.push(ev), 40);
  try {
    batcher.enqueue("m_1", {
      seq: "1",
      mission_handle: "m_1",
      stage_id: "plan",
      provider: "antigravity",
      native_model: "gemini-4-neon",
      kind: "token",
      summary: "step 1",
      ts: "2026-12-04T00:00:01Z",
    });
    batcher.enqueue("m_1", {
      seq: "2",
      mission_handle: "m_1",
      stage_id: "plan",
      provider: "antigravity",
      native_model: "gemini-4-neon",
      kind: "token",
      summary: "step 2",
      ts: "2026-12-04T00:00:02Z",
    });
    assert.equal(emitted.length, 0);
    await new Promise((r) => setTimeout(r, 70));
    assert.equal(emitted.length, 1);
    assert.equal(emitted[0].type, "mission_events_batch");
    if (emitted[0].type === "mission_events_batch") {
      assert.equal(emitted[0].events.length, 2);
    }
  } finally {
    batcher.dispose();
  }
});

test("StdioWorkflowClient handles RPC, 50ms event batching, immediate approval push, and control_shutdown", async () => {
  const py = resolveTrustedPythonExecutable(undefined, REPO_ROOT);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "nice_wf_client_"));
  const scriptPath = path.join(tmp, "mock_launcher.py");
  try {
    fs.writeFileSync(
      scriptPath,
      [
        "import json, sys",
        "while True:",
        "    raw = sys.stdin.readline()",
        "    if not raw:",
        "        break",
        "    line = raw.strip()",
        "    if not line: continue",
        "    req = json.loads(line)",
        "    rid = req.get('id')",
        "    method = req.get('method')",
        "    if method == 'ping_push':",
        "        sys.stdout.write(json.dumps({'type':'mission_event','mission_handle':'m_1','event':{'seq':'1','mission_handle':'m_1','stage_id':'plan','provider':'antigravity','native_model':'gemini-4-neon','kind':'log','summary':'e1','ts':'t1'}}) + '\\n')",
        "        sys.stdout.write(json.dumps({'type':'mission_event','mission_handle':'m_1','event':{'seq':'2','mission_handle':'m_1','stage_id':'plan','provider':'antigravity','native_model':'gemini-4-neon','kind':'log','summary':'e2','ts':'t2'}}) + '\\n')",
        "        sys.stdout.write(json.dumps({'type':'approval_requested','approval':{'approval_handle':'a_1','approval_id':'apr_1','mission_handle':'m_1','mission_id':'msn_1','owner_generation':1,'stage_id':'implement','provider':'antigravity','native_model':'gemini-4-hydrogen','operation_kind':'shell','operation_summary':'run','operation_summary_sha256':'" + "a".repeat(64) + "','risk_level':'high','created_at':'t3'}}) + '\\n')",
        "        sys.stdout.write(json.dumps({'id':rid,'ok':True,'result':{'pong':True}}) + '\\n')",
        "        sys.stdout.flush()",
        "    elif method == 'control_shutdown':",
        "        sys.stdout.write(json.dumps({'id':rid,'ok':True,'result':{'closed':True}}) + '\\n')",
        "        sys.stdout.flush()",
        "        break",
      ].join("\n"),
      "utf8",
    );

    const events: WorkflowEvent[] = [];
    const client = new StdioWorkflowClient({
      pythonExecutable: py,
      launcherScriptPath: scriptPath,
      repoRoot: REPO_ROOT,
      isPackaged: false,
      smokeMode: true,
      argv: [],
      coalesceMs: 50,
      onWorkflowEvent: (ev) => events.push(ev),
    });

    try {
      const res = await client.request<{ pong: boolean }>("ping_push", {});
      assert.equal(res.ok, true);
      assert.equal(res.result?.pong, true);

      // approval_requested should have flushed the buffered mission_events_batch BEFORE itself!
      assert.equal(events.length, 2);
      assert.equal(events[0].type, "mission_events_batch");
      assert.equal(events[1].type, "approval_requested");

      const shut = await client.shutdown();
      assert.equal(shut.clean, true);
      assert.equal(client.hasExited, true);
    } finally {
      await client.shutdown();
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  }
});

test("Two-stage native authorization gate rejects stale owner_generation, hash mismatch, and native decline", async () => {
  const registry = new WorkflowStateRegistry();
  registry.registerWorkspace("C:\\repo\\demo", {
    repo_label: "demo",
    repo_common_dir_sha256: "b".repeat(64),
    target_branch: "main",
    head_sha: "1".repeat(40),
    working_tree_clean: true,
    models_catalog: [],
    git_isolation_ok: true,
    warnings: [],
  });

  const detail = makeSampleDetail();
  const registered = registry.registerMissionDetail(detail);
  assert.ok(registered);
  const apr = registered.pending_approval!;

  let nativeCalls = 0;
  let dispatchCalls = 0;

  // 1. Stale owner_generation MUST be rejected before touching native dialog or worker!
  const staleRes = await executeTwoStageApprovalGate({
    req: {
      approval_handle: apr.approval_handle,
      mission_handle: apr.mission_handle,
      mission_id: apr.mission_id,
      owner_generation: 1,
      operation_summary_sha256: apr.operation_summary_sha256,
      decision: "approve",
    },
    registry,
    confirmNativeDialog: async () => {
      nativeCalls += 1;
      return true;
    },
    dispatchToWorker: async () => {
      dispatchCalls += 1;
      return { ok: true };
    },
  });
  assert.equal(staleRes.ok, false);
  assert.equal(staleRes.error?.code, "STALE_GENERATION");
  assert.equal(nativeCalls, 0);
  assert.equal(dispatchCalls, 0);

  // 2. Hash mismatch MUST be rejected before native dialog!
  const badHashRes = await executeTwoStageApprovalGate({
    req: {
      approval_handle: apr.approval_handle,
      mission_handle: apr.mission_handle,
      mission_id: apr.mission_id,
      owner_generation: 2,
      operation_summary_sha256: "f".repeat(64),
      decision: "approve",
    },
    registry,
    confirmNativeDialog: async () => {
      nativeCalls += 1;
      return true;
    },
    dispatchToWorker: async () => {
      dispatchCalls += 1;
      return { ok: true };
    },
  });
  assert.equal(badHashRes.ok, false);
  assert.equal(badHashRes.error?.code, "HASH_MISMATCH");
  assert.equal(nativeCalls, 0);
  assert.equal(dispatchCalls, 0);

  // 3. Declining native dialog MUST block dispatch!
  const declinedRes = await executeTwoStageApprovalGate({
    req: {
      approval_handle: apr.approval_handle,
      mission_handle: apr.mission_handle,
      mission_id: apr.mission_id,
      owner_generation: 2,
      operation_summary_sha256: apr.operation_summary_sha256,
      decision: "approve",
    },
    registry,
    confirmNativeDialog: async () => {
      nativeCalls += 1;
      return false;
    },
    dispatchToWorker: async () => {
      dispatchCalls += 1;
      return { ok: true };
    },
  });
  assert.equal(declinedRes.approved, false);
  assert.equal(declinedRes.cancelled, true);
  assert.equal(nativeCalls, 1);
  assert.equal(dispatchCalls, 0);

  // 4. Confirming native dialog sends human_confirmed_native_dialog: true!
  let capturedApprovalPayload: Record<string, unknown> | null = null;
  const approvedRes = await executeTwoStageApprovalGate({
    req: {
      approval_handle: apr.approval_handle,
      mission_handle: apr.mission_handle,
      mission_id: apr.mission_id,
      owner_generation: 2,
      operation_summary_sha256: apr.operation_summary_sha256,
      decision: "approve",
    },
    registry,
    confirmNativeDialog: async () => true,
    dispatchToWorker: async (payload) => {
      capturedApprovalPayload = payload as unknown as Record<string, unknown>;
      return { ok: true };
    },
  });
  assert.equal(approvedRes.ok, true);
  assert.equal(approvedRes.approved, true);
  assert.equal(capturedApprovalPayload!["human_confirmed_native_dialog"], true);
});

test("validateLaunchMissionRequest preserves exact gate_commands argv including empty strings", () => {
  const registry = new WorkflowStateRegistry();
  const ws = registry.registerWorkspace("C:\\repo\\demo", {
    repo_label: "demo",
    repo_common_dir_sha256: "b".repeat(64),
    target_branch: "main",
    head_sha: "1".repeat(40),
    working_tree_clean: true,
    models_catalog: [],
    git_isolation_ok: true,
    warnings: [],
  });

  const ok = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Check empty argv preservation",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: true,
      gate_commands: [["python", "-c", ""]],
    },
    registry,
  );
  assert.equal(ok.ok, true);
  if (ok.ok) {
    assert.deepEqual(ok.gate_commands, [["python", "-c", ""]]);
    assert.equal(ok.pause_after_plan_approved, true);
  }

  const bad = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Invalid empty executable",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [["   ", "-c"]],
    },
    registry,
  );
  assert.equal(bad.ok, false);
});

test("gate mode defaults to local, rejects malformed IPC and does not leak across workspaces", () => {
  const reg = new WorkflowStateRegistry();
  const env = { local_ready: true, strict_offline_ready: false, strict_offline_network_policy: "unverified_firewall_disabled",
    strict_offline_reason: "Public=False" };
  const raw = { repo_label: "A", repo_common_dir_sha256: "b".repeat(64), target_branch: "main", head_sha: "1".repeat(40),
    working_tree_clean: true, models_catalog: [], git_isolation_ok: true, warnings: [], gate_environment: env };
  const a = reg.registerWorkspace("gate-mode-A", raw), b = reg.registerWorkspace("gate-mode-B", { ...raw, repo_label: "B" });
  assert.deepEqual(a.gate_environment, env);
  const payload = { workspace_handle: a.workspace_handle, goal: "quality", stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
    pause_after_plan_approved: false, gate_commands: [["node", "--test"]] };
  for (const mode of [undefined, "local", "strict_offline"] as const) {
    const result = validateLaunchMissionRequest(mode ? { ...payload, gate_mode: mode } : payload, reg);
    assert.ok(result.ok);
    assert.equal(result.gate_mode, mode ?? "local");
  }
  for (const mode of [null, true, {}, "STRICT_OFFLINE", "unsandboxed_test_only"])
    assert.equal(validateLaunchMissionRequest({ ...payload, gate_mode: mode }, reg).ok, false);
  const state = { ...applyWorkspaceBound(createInitialMissionState(), a), gateMode: "strict_offline" as const };
  assert.equal(applyWorkspaceBound(state, a).gateMode, "strict_offline");
  assert.equal(applyWorkspaceBound(state, b).gateMode, "local");
});

test("loading a just-saved workflow selects the same graph and launch mode as manual selection", () => {
  const initial = applyPresetsLoaded(createInitialMissionState(), [DEFAULT_BUILT_IN_PRESET]);
  const workflow = createWorkflowFromTemplate("single_execute", initial.stageModels);
  const saved = { ...DEFAULT_BUILT_IN_PRESET, preset_id: "saved", workflow_version: 2 as const, workflow };
  const presets = [DEFAULT_BUILT_IN_PRESET, saved];
  const loaded = applyPresetsLoaded({ ...initial, selectedPresetId: saved.preset_id }, presets);
  assert.deepEqual(loaded, applyPresetSelected({ ...initial, presets }, saved.preset_id));
  assert.equal(loaded.hasCustomWorkflowConfig, true);
  assert.deepEqual(loaded.activeWorkflow, workflow);
  const reverted = applyPresetsLoaded(loaded, [DEFAULT_BUILT_IN_PRESET]);
  assert.equal(reverted.hasCustomWorkflowConfig, false);
});

test("node output pages stay on one attempt and use Unicode character offsets", async () => {
  const run = { mission_id: "mission", node_id: "write", attempt_no: 2 };
  assert.notEqual(nodeOutputKey(run), nodeOutputKey({ ...run, attempt_no: 1 }));
  const first: WorkflowNodeOutputChunkDto = { ...run, status: "completed", review_verdict: null,
    offset: 0, limit: 120000, total_chars: 4, output_text: "改🎨", has_more: true, next_offset: 2 };
  const last = { ...first, offset: 2, output_text: "完成", has_more: false, next_offset: null };
  const offsets: number[] = [];
  const text = await readNodeOutput(async req => {
    assert.equal(req.mission_handle, "handle");
    assert.equal(req.node_id, run.node_id);
    assert.equal(req.attempt_no, 2);
    offsets.push(req.offset!);
    return { ok: true, chunk: req.offset === 0 ? first : last };
  }, "handle", run);
  assert.equal(text, "改🎨完成");
  assert.deepEqual(offsets, [0, 2]);
  for (const invalid of [
    { mission_id: "other" }, { node_id: "other" }, { attempt_no: 1 }, { offset: 0 },
    { total_chars: 5 }, { next_offset: 2 }, { output_text: "", has_more: true, next_offset: 2 },
  ]) {
    await assert.rejects(readNodeOutput(async req => ({
      ok: true, chunk: req.offset === 0 ? first : { ...last, ...invalid },
    }), "handle", run), /分页位置不符/);
  }
  await assert.rejects(readNodeOutput(async req => req.offset === 0
    ? { ok: true, chunk: first } : { ok: false }, "handle", run), /加载完整输出失败/);
});

test("missionState reducer rejects stale owner_generation and handles workflow events", () => {
  let state = createInitialMissionState();
  state = applyPresetsLoaded(state, [DEFAULT_BUILT_IN_PRESET]);
  state = applyPresetSelected(state, DEFAULT_BUILT_IN_PRESET.preset_id);

  const detailGen2 = makeSampleDetail();
  state = applyMissionDetail(state, detailGen2);
  assert.equal(state.selectedMissionHandle, "m_1");
  assert.equal(state.pendingDialog?.kind, "approval");

  // Out-of-order older generation snapshot MUST be ignored.
  const staleDetailGen1 = makeSampleDetail({
    summary: { ...detailGen2.summary, owner_generation: 1, status: "running" },
    pending_approval: null,
  });
  const afterStale = applyMissionDetail(state, staleDetailGen1);
  assert.equal(afterStale, state);

  // Event batch appends and sorts by decimal seq.
  state = applyWorkflowEvent(state, {
    type: "mission_events_batch",
    mission_handle: "m_1",
    events: [
      {
        seq: "12",
        mission_handle: "m_1",
        stage_id: "implement",
        provider: "antigravity",
        native_model: "gemini-4-hydrogen",
        kind: "log",
        summary: "later",
        ts: "2026-12-04T15:00:02Z",
      },
      {
        seq: "11",
        mission_handle: "m_1",
        stage_id: "implement",
        provider: "antigravity",
        native_model: "gemini-4-hydrogen",
        kind: "log",
        summary: "middle",
        ts: "2026-12-04T15:00:01Z",
      },
    ],
  });
  assert.deepEqual(
    state.liveEvents.map((e) => e.seq),
    ["10", "11", "12"],
  );
});

test("Round 2 P0/P1 gates reject inactive approval, resume with confirm_takeover, and stale checkpoint generation", () => {
  const registry = new WorkflowStateRegistry();
  registry.registerWorkspace("C:\\repo\\r2", {
    repo_label: "r2",
    repo_common_dir_sha256: "b".repeat(64),
    target_branch: "main",
    head_sha: "1".repeat(40),
    working_tree_clean: true,
    models_catalog: [],
    git_isolation_ok: true,
    warnings: [],
  });

  const detail = makeSampleDetail({
    summary: {
      mission_handle: "m_r2",
      mission_id: "msn_r2",
      workspace_handle: "w_1",
      goal: "Test R2 gates",
      status: "paused_for_human",
      current_stage: "plan_review",
      owner_generation: 2,
      pause_reason: "PLAN_CHECKPOINT_AWAITING_HUMAN",
      target_branch: "main",
      base_commit_sha: "2".repeat(40),
      canonical_plan_sha256: "f".repeat(64),
      plan_summary: "Old approved plan",
      created_at: "2026-12-04T15:00:00Z",
      updated_at: "2026-12-04T15:00:00Z",
      workflow_is_dag: true,
    },
    pending_approval: {
      approval_handle: "",
      approval_id: "apr_old",
      mission_handle: "m_r2",
      mission_id: "msn_r2",
      owner_generation: 2,
      stage_id: "plan_review",
      provider: "antigravity",
      native_model: "gemini-4-neon",
      operation_kind: "user_input",
      operation_summary: "Approve old plan",
      operation_summary_sha256: "e".repeat(64),
      risk_level: "high",
      created_at: "2026-12-04T15:00:00Z",
    },
  });
  const reg = registry.registerMissionDetail(detail);
  assert.ok(reg);
  const oldApr = reg.pending_approval!;

  // 1. Clearing pending_approval prunes old handle -> UNKNOWN_HANDLE even with matching gen & hash!
  registry.registerMissionDetail({ ...reg, pending_approval: null });
  const staleHandleCheck = registry.verifyApprovalGateInput({
    approval_handle: oldApr.approval_handle,
    mission_handle: reg.summary.mission_handle,
    mission_id: reg.summary.mission_id,
    owner_generation: 2,
    operation_summary_sha256: oldApr.operation_summary_sha256,
    decision: "approve",
  });
  assert.equal(staleHandleCheck.ok, false);
  if (!staleHandleCheck.ok) {
    assert.equal(staleHandleCheck.error.code, "UNKNOWN_HANDLE");
  }

  // 2. resume with confirm_takeover MUST fail with INVALID_ARGS
  const badTakeoverFlag = registry.verifyRecoveryInput({
    mission_handle: reg.summary.mission_handle,
    owner_generation: 2,
    action: "resume",
    confirm_takeover: true,
  });
  assert.equal(badTakeoverFlag.ok, false);

  // 3. force_takeover when pause_reason != OWNER_TREE_EXIT_UNPROVEN MUST fail with INVALID_RECOVERY_STATE
  const badStateTakeover = registry.verifyRecoveryInput({
    mission_handle: reg.summary.mission_handle,
    owner_generation: 2,
    action: "force_takeover",
    confirm_takeover: true,
  });
  assert.equal(badStateTakeover.ok, false);
  if (!badStateTakeover.ok) {
    assert.equal(badStateTakeover.error.code, "INVALID_RECOVERY_STATE");
  }

  // 4. Checkpoint input validation rejects stale generation and oversized comment, passes on valid continue/rework
  const staleCheckpoint = registry.verifyCheckpointInput({
    mission_handle: reg.summary.mission_handle,
    attempt_no: 1,
    node_id: "node_plan_review",
    owner_generation: 1,
    action: "continue",
  });
  assert.equal(staleCheckpoint.ok, false);
  if (!staleCheckpoint.ok) {
    assert.equal(staleCheckpoint.error.code, "STALE_GENERATION");
  }
  const okCheckpoint = registry.verifyCheckpointInput({
    mission_handle: reg.summary.mission_handle,
    attempt_no: 1,
    node_id: "node_plan_review",
    owner_generation: 2,
    action: "rework",
    comment: "请补充边界测试",
  });
  assert.equal(okCheckpoint.ok, true);
});

test("Phase A: v1 presets map to linear v2 templates preserving models, and v2 parallel-review DAG round-trips cleanly", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "nice-preset-v2-"));
  try {
    // 1. Seed a legacy v1 mission-presets.json without `workflow` field.
    const legacyV1 = {
      schema_version: 1,
      presets: [
        {
          preset_id: "legacy-v1-custom",
          name: "旧版四阶段预设",
          stage_models: {
            plan: { provider: "antigravity", native_model: "gemini-4-neon", reasoning_level: "ultra" },
            plan_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "xhigh" },
            implement: { provider: "antigravity", native_model: "gemini-4-hydrogen", reasoning_level: "low" },
            code_review: { provider: "codex", native_model: "gpt-6.2-sol", reasoning_level: "medium" },
          },
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        },
      ],
    };
    fs.writeFileSync(path.join(dir, "mission-presets.json"), JSON.stringify(legacyV1, null, 2), "utf8");

    const store = new MissionPresetStore(dir);
    const loaded = store.list();
    const migrated = loaded.find((p) => p.preset_id === "legacy-v1-custom");
    assert.ok(migrated, "Legacy v1 preset must load");
    assert.equal(migrated.workflow?.format_version, 2);
    assert.equal(migrated.workflow?.nodes.length, 4);
    assert.equal(migrated.workflow?.edges.length, 3);
    assert.equal(migrated.workflow?.nodes[0].model.reasoning_level, "ultra");
    assert.equal(migrated.workflow?.nodes[1].model.reasoning_level, "xhigh");
    assert.equal(migrated.workflow?.nodes[2].model.reasoning_level, "low");
    assert.equal(migrated.workflow?.nodes[3].model.reasoning_level, "medium");

    // 2. Create & save a v2 graph with TWO review nodes (parallel review -> summarize -> execute).
    const parallelGraph = createWorkflowFromTemplate("parallel_review", DEFAULT_BUILT_IN_PRESET.stage_models);
    parallelGraph.nodes[1].position = { x: 336, y: 64 };
    parallelGraph.nodes[2].position = { x: 336, y: 256 };
    const savedRes = store.save({
      name: "双审阅并行工作流",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      workflow_version: 2,
      workflow: parallelGraph,
    });
    assert.equal(savedRes.ok, true);
    if (!savedRes.ok) return;

    // 3. Reload from a brand new MissionPresetStore instance and verify exact node/edge/layout persistence.
    const reloadedStore = new MissionPresetStore(dir);
    const reloaded = reloadedStore.list().find((p) => p.preset_id === savedRes.preset.preset_id);
    assert.ok(reloaded?.workflow);
    assert.equal(reloaded.workflow.nodes.filter((n) => n.kind === "review").length, 2);
    assert.deepEqual(reloaded.workflow.nodes[1].position, { x: 336, y: 64 });
    assert.deepEqual(reloaded.workflow.nodes[2].position, { x: 336, y: 256 });
    assert.equal(reloaded.workflow.edges.length, 5);

    // 4. Blank canvas can be saved as draft, but validateWorkflowGraph marks runnable = false.
    const blankGraph = createWorkflowFromTemplate("blank", DEFAULT_BUILT_IN_PRESET.stage_models);
    const blankCheck = validateWorkflowGraph(blankGraph);
    assert.equal(blankCheck.validForSave, true);
    assert.equal(blankCheck.runnable, false);
    const savedBlank = store.save({
      name: "空白草稿",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      workflow_version: 2,
      workflow: blankGraph,
    });
    assert.equal(savedBlank.ok, true);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Phase A: DAG validator pinpoints exact cycle edges, self-loops, dangling edges, and store rejects saving cycles", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "nice-preset-cycle-"));
  try {
    const cyclicGraph: WorkflowGraphDto = {
      format_version: 2,
      nodes: [
        {
          node_id: "n_plan",
          kind: "plan",
          title: "规划",
          model: DEFAULT_BUILT_IN_PRESET.stage_models.plan,
          instructions: "",
          position: { x: 48, y: 128 },
        },
        {
          node_id: "n_rev",
          kind: "review",
          title: "审阅",
          model: DEFAULT_BUILT_IN_PRESET.stage_models.plan_review,
          instructions: "",
          review_target: "plan",
          position: { x: 320, y: 128 },
        },
        {
          node_id: "n_sum",
          kind: "summarize",
          title: "汇总",
          model: DEFAULT_BUILT_IN_PRESET.stage_models.plan,
          instructions: "",
          position: { x: 592, y: 128 },
        },
      ],
      edges: [
        { edge_id: "e_ok", source_node_id: "n_plan", target_node_id: "n_rev" },
        { edge_id: "e_cyc_1", source_node_id: "n_rev", target_node_id: "n_sum" },
        { edge_id: "e_cyc_2", source_node_id: "n_sum", target_node_id: "n_rev" },
      ],
    };

    assert.equal(arrangeWorkflow(cyclicGraph), cyclicGraph);
    const result = validateWorkflowGraph(cyclicGraph);
    assert.equal(result.validForSave, false);
    assert.equal(result.runnable, false);
    assert.ok(result.issues.some((i) => i.code === "CYCLE"));
    // Non-cycle edge e_ok must NOT be flagged; exact cycle edges e_cyc_1 and e_cyc_2 MUST be flagged.
    assert.equal(result.errorEdgeIds.includes("e_ok"), false);
    assert.equal(result.errorEdgeIds.includes("e_cyc_1"), true);
    assert.equal(result.errorEdgeIds.includes("e_cyc_2"), true);

    const store = new MissionPresetStore(dir);
    const rejected = store.save({
      name: "非法环路图",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      workflow_version: 2,
      workflow: cyclicGraph,
    });
    assert.equal(rejected.ok, false);

    // Self-loop and dangling edge checks.
    const badEdgesGraph: WorkflowGraphDto = {
      format_version: 2,
      nodes: [cyclicGraph.nodes[0]],
      edges: [
        { edge_id: "e_self", source_node_id: "n_plan", target_node_id: "n_plan" },
        { edge_id: "e_dangling", source_node_id: "n_plan", target_node_id: "n_missing" },
      ],
    };
    const badCheck = validateWorkflowGraph(badEdgesGraph);
    assert.equal(badCheck.validForSave, false);
    assert.ok(badCheck.issues.some((i) => i.code === "SELF_LOOP" && i.edge_ids.includes("e_self")));
    assert.ok(badCheck.issues.some((i) => i.code === "DANGLING_EDGE" && i.edge_ids.includes("e_dangling")));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Phase A P1 regressions: launch guard, non-destructive stage model sync, strict v2 schema & no-throw validation", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "nice-preset-p1-"));
  try {
    // Standard 4-stage template defaults to automatic plan rework loop on node_plan_review.
    const stdGraph = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
    assert.equal(isStandardFourStageGraph(stdGraph), true);
    assert.equal(stdGraph.nodes[1].rework_target_node_id, "node_plan");
    assert.equal(stdGraph.nodes[1].max_rework_rounds, 2);

    const parallelGraph = createWorkflowFromTemplate("parallel_review", DEFAULT_BUILT_IN_PRESET.stage_models);
    assert.equal(isStandardFourStageGraph(parallelGraph), false);

    const singleExec = createWorkflowFromTemplate("single_execute", DEFAULT_BUILT_IN_PRESET.stage_models);
    assert.equal(isStandardFourStageGraph(singleExec), false);

    // P1-2: applyStageModelChange updates ONLY the target node's model without resetting title/instructions/position.
    let state = createInitialMissionState();
    const customizedLinear = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
    customizedLinear.nodes[0].title = "自定义架构规划";
    customizedLinear.nodes[0].instructions = "保留这份说明";
    customizedLinear.nodes[0].position = { x: 96, y: 208 };
    state = applyActiveWorkflowChange(state, customizedLinear);
    state = applyStageModelChange(state, "plan", {
      provider: "antigravity",
      native_model: "gemini-4-neon",
      reasoning_level: "medium",
    });
    assert.equal(state.activeWorkflow.nodes[0].model.reasoning_level, "medium");
    assert.equal(state.activeWorkflow.nodes[0].title, "自定义架构规划");
    assert.equal(state.activeWorkflow.nodes[0].instructions, "保留这份说明");
    assert.deepEqual(state.activeWorkflow.nodes[0].position, { x: 96, y: 208 });

    // P1-3a: Missing or invalid execution_mode / review_target MUST NOT be silently coerced.
    const missingExecMode = {
      format_version: 2,
      nodes: [
        {
          node_id: "n_exec",
          kind: "execute",
          title: "执行",
          model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
          instructions: "",
          position: { x: 64, y: 64 },
        },
      ],
      edges: [],
    };
    assert.equal(parseWorkflowGraphDetailed(missingExecMode).ok, false);

    const invalidExecMode = {
      ...missingExecMode,
      nodes: [{ ...missingExecMode.nodes[0], execution_mode: "read_only_typo" }],
    };
    assert.equal(parseWorkflowGraphDetailed(invalidExecMode).ok, false);

    // P1-3b: Malformed raw payload with null fields returns structured error and NEVER throws.
    const store = new MissionPresetStore(dir);
    const malformedSave = store.save({
      name: "异常载荷",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      workflow_version: 2,
      workflow: {
        format_version: 2,
        nodes: [{ node_id: "n_bad", kind: "plan", title: null, model: null, position: null }],
        edges: [],
      } as unknown as WorkflowGraphDto,
    });
    assert.equal(malformedSave.ok, false);
    if (!malformedSave.ok) {
      assert.equal(malformedSave.error.code, "INVALID_ARGS");
    }

    // P1-3c: Unknown top-level schema_version or explicit workflow_version=2 missing workflow is rejected safely.
    fs.writeFileSync(
      path.join(dir, "mission-presets.json"),
      JSON.stringify({
        schema_version: 99,
        presets: [
          {
            preset_id: "future-preset",
            name: "未来格式",
            stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
          },
        ],
      }),
      "utf8",
    );
    const futureList = store.list();
    assert.equal(futureList.some((p) => p.preset_id === "future-preset"), false);

    fs.writeFileSync(
      path.join(dir, "mission-presets.json"),
      JSON.stringify({
        schema_version: 2,
        presets: [
          {
            preset_id: "broken-v2",
            name: "损坏的 v2",
            workflow_version: 2,
            stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
          },
        ],
      }),
      "utf8",
    );
    const brokenV2List = store.list();
    assert.equal(brokenV2List.some((p) => p.preset_id === "broken-v2"), false);

    // Round 2 P1-1: save() and remove() MUST refuse to overwrite unknown schema_version files and preserve exact file contents.
    const futureFilePayload = JSON.stringify(
      {
        schema_version: 99,
        presets: [{ preset_id: "future-keep", name: "未来保留预设", stage_models: DEFAULT_BUILT_IN_PRESET.stage_models }],
      },
      null,
      2,
    );
    fs.writeFileSync(path.join(dir, "mission-presets.json"), futureFilePayload, "utf8");
    const blockedSave = store.save({
      name: "试图覆盖未来版本",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
    });
    assert.equal(blockedSave.ok, false);
    if (!blockedSave.ok) {
      assert.equal(blockedSave.error.code, "UNSUPPORTED_SCHEMA_VERSION");
    }
    const blockedRemove = store.remove("future-keep");
    assert.equal(blockedRemove.ok, false);
    if (!blockedRemove.ok) {
      assert.equal(blockedRemove.error.code, "UNSUPPORTED_SCHEMA_VERSION");
    }
    assert.equal(fs.readFileSync(path.join(dir, "mission-presets.json"), "utf8"), futureFilePayload);

    // Round 2 P1-2: Conflicting workflow node model vs stage_models MUST be rejected in save() and validatePresetRecord().
    const cleanDir = fs.mkdtempSync(path.join(os.tmpdir(), "nice-preset-conflict-"));
    try {
      const cleanStore = new MissionPresetStore(cleanDir);
      const mediumWorkflow = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
      mediumWorkflow.nodes[0].model.reasoning_level = "medium"; // conflicts with DEFAULT plan=high!
      const conflictSave = cleanStore.save({
        name: "模型冲突预设",
        stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
        workflow_version: 2,
        workflow: mediumWorkflow,
      });
      assert.equal(conflictSave.ok, false);
      if (!conflictSave.ok) {
        assert.equal(conflictSave.error.code, "INVALID_ARGS");
      }

      // Also verify conflicting v2 preset on disk is rejected by list() (never loaded with split-brain models).
      fs.writeFileSync(
        path.join(cleanDir, "mission-presets.json"),
        JSON.stringify({
          schema_version: 2,
          presets: [
            {
              preset_id: "disk-conflict",
              name: "磁盘模型冲突",
              stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
              workflow_version: 2,
              workflow: mediumWorkflow,
              created_at: "2026-12-05T00:00:00Z",
              updated_at: "2026-12-05T00:00:00Z",
            },
          ],
        }),
        "utf8",
      );
      assert.equal(cleanStore.list().some((p) => p.preset_id === "disk-conflict"), false);
    } finally {
      fs.rmSync(cleanDir, { recursive: true, force: true });
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Phase B: validateLaunchMissionRequest DAG validation, isPhaseBRunnable, and terminal nodes", () => {
  const reg = new WorkflowStateRegistry();
  const ws = reg.registerWorkspace("D:/mock-repo", {
    repo_label: "mock-repo",
    repo_common_dir_sha256: "a".repeat(64),
    target_branch: "main",
    head_sha: "1".repeat(40),
    working_tree_clean: true,
    models_catalog: [],
    git_isolation_ok: true,
    warnings: [],
  });

  // 1. Valid custom DAG (answer + review + summarize) passes validateLaunchMissionRequest and isPhaseBRunnable
  const validDag: WorkflowGraphDto = {
    format_version: 2,
    nodes: [
      {
        node_id: "n_plan",
        kind: "plan",
        title: "规划",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.plan,
        instructions: "",
        position: { x: 16, y: 64 },
      },
      {
        node_id: "n_rev_a",
        kind: "review",
        title: "审阅 A",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.plan_review,
        instructions: "",
        review_target: "plan",
        position: { x: 224, y: 16 },
      },
      {
        node_id: "n_exec_ans",
        kind: "execute",
        title: "问答执行",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
        instructions: "",
        execution_mode: "answer",
        position: { x: 224, y: 144 },
      },
    ],
    edges: [
      { edge_id: "e1", source_node_id: "n_plan", target_node_id: "n_rev_a" },
      { edge_id: "e2", source_node_id: "n_plan", target_node_id: "n_exec_ans" },
    ],
  };

  assert.equal(isPhaseBRunnable(validDag).runnable, true);
  assert.deepEqual(
    getTerminalWorkflowNodes(validDag).map((n) => n.node_id),
    ["n_rev_a", "n_exec_ans"],
  );

  const okDag = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Run Phase B custom DAG",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [],
      workflow: validDag,
      max_concurrency: 2,
    },
    reg,
  );
  assert.equal(okDag.ok, true);
  if (okDag.ok) {
    assert.equal(okDag.workflow?.nodes.length, 3);
    assert.equal(okDag.max_concurrency, 2);
  }

  // 2. Rejects blank canvas workflow
  const blankRes = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Blank canvas",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [],
      workflow: { format_version: 2, nodes: [], edges: [] },
    },
    reg,
  );
  assert.equal(blankRes.ok, false);
  assert.equal(isPhaseBRunnable({ format_version: 2, nodes: [], edges: [] }).runnable, false);

  // 3. Rejects cyclic workflow
  const cyclicRes = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Cyclic DAG",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [],
      workflow: {
        format_version: 2,
        nodes: [validDag.nodes[0], validDag.nodes[1]],
        edges: [
          { edge_id: "e1", source_node_id: "n_plan", target_node_id: "n_rev_a" },
          { edge_id: "e2", source_node_id: "n_rev_a", target_node_id: "n_plan" },
        ],
      },
    },
    reg,
  );
  assert.equal(cyclicRes.ok, false);

  // 4. Rejects standard 4-stage graph when workflow node models conflict with stage_models
  const stdWorkflow = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
  stdWorkflow.nodes[0].model.reasoning_level = "low";
  const conflictRes = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Conflicting stage models",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [],
      workflow: stdWorkflow,
    },
    reg,
  );
  assert.equal(conflictRes.ok, false);

  // 5. Rejects invalid max_concurrency
  const badConc = validateLaunchMissionRequest(
    {
      workspace_handle: ws.workspace_handle,
      goal: "Invalid concurrency",
      stage_models: DEFAULT_BUILT_IN_PRESET.stage_models,
      pause_after_plan_approved: false,
      gate_commands: [],
      workflow: validDag,
      max_concurrency: 8,
    },
    reg,
  );
  assert.equal(badConc.ok, false);

  // 6. Phase C enables custom DAG with modify_code execute node (`isWorkflowRunnable`), allows standard 4-stage
  assert.equal(isWorkflowRunnable(stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models)).runnable, true);
  const parallelWithModify = createWorkflowFromTemplate("parallel_review", DEFAULT_BUILT_IN_PRESET.stage_models);
  const modifyGate = isWorkflowRunnable(parallelWithModify);
  assert.equal(modifyGate.runnable, true);
  assert.equal(isPhaseBRunnable(parallelWithModify).runnable, true);

  // 7. Unified DAG recovery allows abort/resume/force_takeover
  const dagMissionSummary = reg.registerMissionSummary({
    mission_id: "msn_dag_guard_1",
    workspace_handle: ws.workspace_handle,
    goal: "DAG guard",
    status: "paused_for_human",
    current_stage: "plan",
    owner_generation: 1,
    pause_reason: "OWNER_TREE_EXIT_UNPROVEN",
    target_branch: "main",
    created_at: "2026-12-05T00:00:00Z",
    updated_at: "2026-12-05T00:00:00Z",
    workflow_is_dag: true,
  });
  assert.ok(dagMissionSummary);
  const okDagResume = reg.verifyRecoveryInput({
    mission_handle: dagMissionSummary.mission_handle,
    owner_generation: 1,
    action: "resume",
  });
  assert.equal(okDagResume.ok, true);
  const okDagAbort = reg.verifyRecoveryInput({
    mission_handle: dagMissionSummary.mission_handle,
    owner_generation: 1,
    action: "abort",
  });
  assert.equal(okDagAbort.ok, true);

  // 8. Phase C candidate_source_policy + protected-path & candidate-merge security checks
  const explicitBad = parseWorkflowGraphDetailed({
    format_version: 2,
    nodes: [
      {
        node_id: "n1",
        kind: "execute",
        title: "修改节点",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
        instructions: "",
        execution_mode: "modify_code",
        candidate_source_policy: "explicit",
        selected_source_node_ids: ["not_a_parent"],
        position: { x: 100, y: 100 },
      },
    ],
    edges: [],
  });
  assert.equal(explicitBad.ok, false);

  const candSummary = reg.registerMissionDetail({
    summary: {
      mission_handle: "m_c4_1",
      mission_id: "msn_dag_c4_1",
      workspace_handle: ws.workspace_handle,
      goal: "C4 merge snapshot security check",
      status: "paused_for_human",
      current_stage: "plan",
      owner_generation: 2,
      pause_reason: null,
      target_branch: "main",
      created_at: "2026-12-05T00:00:00Z",
      updated_at: "2026-12-05T00:00:00Z",
      workflow_is_dag: true,
    },
    events: [],
    pending_approval: null,
    workflow_run: {
      mission_id: "msn_dag_c4_1",
      format_version: 2,
      snapshot: parallelWithModify,
      snapshot_sha256: "e".repeat(64),
      max_concurrency: 2,
      status: "completed",
      target_branch: "main",
      base_commit_sha: "1".repeat(40),
      nodes: [
        {
          id: "wnr_1",
          mission_id: "msn_dag_c4_1",
          node_id: "node_exec_1",
          kind: "execute",
          title: "实现节点",
          attempt_no: 2,
          status: "paused_unknown",
          review_verdict: null,
          provider: "antigravity",
          native_model: "gemini-4-hydrogen",
          reasoning_level: "medium",
          input_sources: [],
          output_text: "",
          output_json: {},
          error_code: "WRITE_NODE_OUTCOME_UNKNOWN",
          error_message: "interrupted",
          conflict_info: {
            probe_state: "dirty_uncommitted",
            available_actions: ["commit_and_continue", "retry_clean", "abort"],
          },
          started_at: "2026-12-05T00:00:00Z",
          ended_at: "2026-12-05T00:00:01Z",
        },
      ],
      candidates: [
        {
          candidate_id: "cand_c4_1",
          mission_id: "msn_dag_c4_1",
          node_id: "node_exec_1",
          attempt_no: 1,
          version_no: 1,
          supersedes_candidate_id: null,
          branch_name: "nice/cand_c4_1",
          worktree_path: "C:/wt/cand_c4_1",
          target_base_commit_sha: "1".repeat(40),
          worktree_start_commit_sha: "1".repeat(40),
          candidate_head_sha: "2".repeat(40),
          diff_sha256: "a".repeat(64),
          has_code_changes: true,
          files_changed: [".github/workflows/ci.yml"],
          protected_paths_touched: [".github/workflows/ci.yml"],
          protected_authorized: false,
          is_high_risk: true,
          contributing_providers: ["antigravity"],
          eligible_reviewer_providers: ["codex"],
          parent_candidate_ids: [],
          gates_configured: true,
          gates_passed: true,
          gates: [],
          reviews: [],
          merge_authorizations: [],
          ready_to_merge: true,
          pending_merge_confirmation: {
            mission_id: "msn_dag_c4_1",
            candidate_id: "cand_c4_1",
            owner_generation: 2,
            receipt_id: "rcpt_c4_1",
            binding_snapshot_sha256: "b".repeat(64),
            target_base_commit_sha: "1".repeat(40),
            candidate_ref: "refs/heads/nice/cand_c4_1",
            reviewed_candidate_sha: "2".repeat(40),
            target_ref: "refs/heads/main",
            old_target_sha: "1".repeat(40),
            diff_sha256: "a".repeat(64),
            gate_receipt_ids_sha256: "c".repeat(64),
            protected_paths_touched: [".github/workflows/ci.yml"],
          },
          status: "ready_to_merge",
          created_at: "2026-12-05T00:00:00Z",
          updated_at: "2026-12-05T00:00:00Z",
        },
      ],
      created_at: "2026-12-05T00:00:00Z",
      updated_at: "2026-12-05T00:00:00Z",
    },
  });
  assert.ok(candSummary);
  const okProtAuth = reg.verifyAuthorizeProtectedPathsInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    candidate_id: "cand_c4_1",
    owner_generation: 2,
    approved: true,
    expected_candidate_head_sha: "2".repeat(40),
  });
  assert.equal(okProtAuth.ok, true);
  const badCandMergeHash = reg.verifyConfirmCandidateMergeInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    candidate_id: "cand_c4_1",
    owner_generation: 2,
    receipt_id: "rcpt_c4_1",
    binding_snapshot_sha256: "b".repeat(64),
    target_base_commit_sha: "1".repeat(40),
    candidate_ref: "refs/heads/nice/cand_c4_1",
    reviewed_candidate_sha: "9".repeat(40),
    target_ref: "refs/heads/main",
    old_target_sha: "1".repeat(40),
    diff_sha256: "a".repeat(64),
    gate_receipt_ids_sha256: "c".repeat(64),
  });
  assert.equal(badCandMergeHash.ok, false);
  if (!badCandMergeHash.ok) {
    assert.equal(badCandMergeHash.error.code, "HASH_MISMATCH");
  }
  const okCandMerge = reg.verifyConfirmCandidateMergeInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    candidate_id: "cand_c4_1",
    owner_generation: 2,
    receipt_id: "rcpt_c4_1",
    binding_snapshot_sha256: "b".repeat(64),
    target_base_commit_sha: "1".repeat(40),
    candidate_ref: "refs/heads/nice/cand_c4_1",
    reviewed_candidate_sha: "2".repeat(40),
    target_ref: "refs/heads/main",
    old_target_sha: "1".repeat(40),
    diff_sha256: "a".repeat(64),
    gate_receipt_ids_sha256: "c".repeat(64),
  });
  assert.equal(okCandMerge.ok, true);

  // Recover write node: validates owner_generation, attempt_no, and allowed action
  const badGenRec = reg.verifyRecoverWriteNodeInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    owner_generation: 99,
    node_id: "node_exec_1",
    attempt_no: 2,
    action: "commit_and_continue",
  });
  assert.equal(badGenRec.ok, false);
  if (!badGenRec.ok) assert.equal(badGenRec.error.code, "STALE_GENERATION");

  const badAttemptRec = reg.verifyRecoverWriteNodeInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    owner_generation: 2,
    node_id: "node_exec_1",
    attempt_no: 1,
    action: "commit_and_continue",
  });
  assert.equal(badAttemptRec.ok, false);
  if (!badAttemptRec.ok) assert.equal(badAttemptRec.error.code, "STALE_NODE_ATTEMPT");

  const okRec = reg.verifyRecoverWriteNodeInput({
    mission_handle: candSummary.summary.mission_handle,
    mission_id: "msn_dag_c4_1",
    owner_generation: 2,
    node_id: "node_exec_1",
    attempt_no: 2,
    action: "commit_and_continue",
  });
  assert.equal(okRec.ok, true);

  // Dual-candidate guard: unresolved `executing_git` on cand A blocks merging cand B!
  const dualSummary = reg.registerMissionDetail({
    summary: {
      ...candSummary.summary,
      mission_id: "msn_dag_dual_1",
      mission_handle: "",
      owner_generation: 3,
      workflow_is_dag: true,
    },
    events: [],
    pending_approval: null,
    workflow_run: {
      mission_id: "msn_dag_dual_1",
      format_version: 2,
      snapshot: parallelWithModify,
      snapshot_sha256: "e".repeat(64),
      max_concurrency: 2,
      status: "paused_for_human",
      target_branch: "main",
      base_commit_sha: "1".repeat(40),
      nodes: [],
      candidates: [
        {
          candidate_id: "cand_a",
          mission_id: "msn_dag_dual_1",
          node_id: "node_exec_1",
          attempt_no: 1,
          version_no: 1,
          supersedes_candidate_id: null,
          branch_name: "nice/cand_a",
          worktree_path: "C:/wt/cand_a",
          target_base_commit_sha: "1".repeat(40),
          worktree_start_commit_sha: "1".repeat(40),
          candidate_head_sha: "2".repeat(40),
          diff_sha256: "a".repeat(64),
          has_code_changes: true,
          files_changed: ["a.py"],
          protected_paths_touched: [],
          protected_authorized: true,
          is_high_risk: false,
          contributing_providers: ["antigravity"],
          eligible_reviewer_providers: ["codex", "antigravity"],
          parent_candidate_ids: [],
          gates_configured: true,
          gates_passed: true,
          gates: [],
          reviews: [],
          merge_authorizations: [
            {
              approval_id: "wma_inflight",
              candidate_id: "cand_a",
              receipt_id: "rcpt_a",
              binding_snapshot_sha256: "b".repeat(64),
              target_base_commit_sha: "1".repeat(40),
              reviewed_candidate_sha: "2".repeat(40),
              old_target_sha: "1".repeat(40),
              status: "executing_git",
              worktree_sync_status: "",
              merged_commit_sha: null,
              revoked_reason: "",
              created_at: "2026-12-05T00:00:00Z",
            },
          ],
          has_inflight_merge: true,
          ready_to_merge: false,
          pending_merge_confirmation: null,
          status: "ready_to_merge",
          created_at: "2026-12-05T00:00:00Z",
          updated_at: "2026-12-05T00:00:00Z",
        },
        {
          candidate_id: "cand_b",
          mission_id: "msn_dag_dual_1",
          node_id: "node_exec_2",
          attempt_no: 1,
          version_no: 1,
          supersedes_candidate_id: null,
          branch_name: "nice/cand_b",
          worktree_path: "C:/wt/cand_b",
          target_base_commit_sha: "1".repeat(40),
          worktree_start_commit_sha: "1".repeat(40),
          candidate_head_sha: "3".repeat(40),
          diff_sha256: "d".repeat(64),
          has_code_changes: true,
          files_changed: ["b.py"],
          protected_paths_touched: [],
          protected_authorized: true,
          is_high_risk: false,
          contributing_providers: ["codex"],
          eligible_reviewer_providers: ["antigravity", "codex"],
          parent_candidate_ids: [],
          gates_configured: true,
          gates_passed: true,
          gates: [],
          reviews: [],
          merge_authorizations: [],
          has_inflight_merge: false,
          ready_to_merge: true,
          pending_merge_confirmation: {
            mission_id: "msn_dag_dual_1",
            candidate_id: "cand_b",
            owner_generation: 3,
            receipt_id: "rcpt_b",
            binding_snapshot_sha256: "b".repeat(64),
            target_base_commit_sha: "1".repeat(40),
            candidate_ref: "refs/heads/nice/cand_b",
            reviewed_candidate_sha: "3".repeat(40),
            target_ref: "refs/heads/main",
            old_target_sha: "1".repeat(40),
            diff_sha256: "d".repeat(64),
            gate_receipt_ids_sha256: "c".repeat(64),
            protected_paths_touched: [],
          },
          status: "ready_to_merge",
          created_at: "2026-12-05T00:00:00Z",
          updated_at: "2026-12-05T00:00:00Z",
        },
      ],
      created_at: "2026-12-05T00:00:00Z",
      updated_at: "2026-12-05T00:00:00Z",
    },
  });
  assert.ok(dualSummary);
  const blockedB = reg.verifyConfirmCandidateMergeInput({
    mission_handle: dualSummary.summary.mission_handle,
    mission_id: "msn_dag_dual_1",
    candidate_id: "cand_b",
    owner_generation: 3,
    receipt_id: "rcpt_b",
    binding_snapshot_sha256: "b".repeat(64),
    target_base_commit_sha: "1".repeat(40),
    candidate_ref: "refs/heads/nice/cand_b",
    reviewed_candidate_sha: "3".repeat(40),
    target_ref: "refs/heads/main",
    old_target_sha: "1".repeat(40),
    diff_sha256: "d".repeat(64),
    gate_receipt_ids_sha256: "c".repeat(64),
  });
  assert.equal(blockedB.ok, false);
  if (!blockedB.ok) {
    assert.equal(blockedB.error.code, "UNRESOLVED_MERGE_AUTHORIZATION");
  }
});

test("Workflow gate_policy validation and static advisories (cross-provider high-risk mix, multi-candidate direct review, deferred gates)", () => {
  const agyModel = { provider: "antigravity" as const, native_model: "gemini-4-hydrogen", reasoning_level: "medium" };
  const agyNeon = { provider: "antigravity" as const, native_model: "gemini-4-neon", reasoning_level: "high" };
  const codexModel = { provider: "codex" as const, native_model: "gpt-6.2-sol", reasoning_level: "high" };

  // 1. Standard 4-stage graph produces zero advisories; setting gate_policy='defer' keeps it on the 4-stage
  //    pipeline (preserving plan review loop & human confirmation) while adjusting only Stage 3.5 gate timing.
  const std4 = stageModelsToWorkflowGraph(DEFAULT_BUILT_IN_PRESET.stage_models);
  assert.deepEqual(analyzeWorkflowAdvisories(std4), []);
  const std4Deferred: WorkflowGraphDto = {
    ...std4,
    nodes: std4.nodes.map((n) => (n.node_id === "node_implement" ? { ...n, gate_policy: "defer" } : n)),
  };
  assert.equal(parseWorkflowGraphDetailed(std4Deferred).ok, true);

  // 1b. Strict validation for rework_target_node_id, max_rework_rounds, and pause_after_complete
  const okReworkAndPause = parseWorkflowGraphDetailed({
    format_version: 2,
    nodes: [
      {
        node_id: "p1",
        kind: "plan",
        title: "规划",
        model: agyNeon,
        instructions: "",
        pause_after_complete: true,
        position: { x: 16, y: 128 },
      },
      {
        node_id: "r1",
        kind: "review",
        title: "审阅",
        model: codexModel,
        instructions: "",
        review_target: "plan",
        rework_target_node_id: "p1",
        max_rework_rounds: 3,
        pause_after_complete: true,
        position: { x: 240, y: 128 },
      },
    ],
    edges: [{ edge_id: "e1", source_node_id: "p1", target_node_id: "r1" }],
  });
  assert.equal(okReworkAndPause.ok, true);

  const badReworkNonParent = parseWorkflowGraphDetailed({
    format_version: 2,
    nodes: [
      { node_id: "p1", kind: "plan", title: "规划", model: agyNeon, instructions: "", position: { x: 16, y: 128 } },
      {
        node_id: "r1",
        kind: "review",
        title: "审阅",
        model: codexModel,
        instructions: "",
        review_target: "plan",
        rework_target_node_id: "p1",
        position: { x: 240, y: 128 },
      },
    ],
    edges: [],
  });
  assert.equal(badReworkNonParent.ok, false);

  const badReworkBounds = parseWorkflowGraphDetailed({
    format_version: 2,
    nodes: [
      { node_id: "p1", kind: "plan", title: "规划", model: agyNeon, instructions: "", position: { x: 16, y: 128 } },
      {
        node_id: "r1",
        kind: "review",
        title: "审阅",
        model: codexModel,
        instructions: "",
        review_target: "plan",
        rework_target_node_id: "p1",
        max_rework_rounds: 9,
        position: { x: 240, y: 128 },
      },
    ],
    edges: [{ edge_id: "e1", source_node_id: "p1", target_node_id: "r1" }],
  });
  assert.equal(badReworkBounds.ok, false);

  // 2. Strict parseWorkflowGraphDetailed validation for gate_policy
  const parsedDefer = parseWorkflowGraphDetailed({
    format_version: 2,
    nodes: [
      {
        node_id: "n_fe",
        kind: "execute",
        title: "前端实现",
        model: agyModel,
        instructions: "",
        execution_mode: "modify_code",
        gate_policy: "defer",
        position: { x: 64, y: 64 },
      },
    ],
    edges: [],
  });
  assert.equal(parsedDefer.ok, true);
  if (parsedDefer.ok) {
    assert.equal(parsedDefer.graph.nodes[0].gate_policy, "defer");
  }

  for (const invalidPayload of [
    {
      format_version: 2,
      nodes: [
        {
          node_id: "n_bad_val",
          kind: "execute",
          title: "非法策略",
          model: agyModel,
          instructions: "",
          execution_mode: "modify_code",
          gate_policy: "skip",
          position: { x: 64, y: 64 },
        },
      ],
      edges: [],
    },
    {
      format_version: 2,
      nodes: [
        {
          node_id: "n_bad_ans",
          kind: "execute",
          title: "问答节点",
          model: agyModel,
          instructions: "",
          execution_mode: "answer",
          gate_policy: "defer",
          position: { x: 64, y: 64 },
        },
      ],
      edges: [],
    },
    {
      format_version: 2,
      nodes: [
        {
          node_id: "n_bad_rev",
          kind: "review",
          title: "审阅节点",
          model: codexModel,
          instructions: "",
          review_target: "candidate_diff",
          gate_policy: "defer",
          position: { x: 64, y: 64 },
        },
      ],
      edges: [],
    },
  ]) {
    assert.equal(parseWorkflowGraphDetailed(invalidPayload).ok, false);
  }

  // 3. Five-node FE + BE directly into candidate_diff review triggers MULTI_CANDIDATE_DIRECT_REVIEW
  const fiveNodeDirectReview: WorkflowGraphDto = {
    format_version: 2,
    nodes: [
      { node_id: "plan", kind: "plan", title: "需求规划", model: agyNeon, instructions: "", position: { x: 16, y: 128 } },
      { node_id: "fe", kind: "execute", title: "前端实现", model: agyModel, instructions: "", execution_mode: "modify_code", position: { x: 240, y: 48 } },
      { node_id: "be", kind: "execute", title: "后端实现", model: codexModel, instructions: "", execution_mode: "modify_code", position: { x: 240, y: 208 } },
      { node_id: "rev", kind: "review", title: "核验与合并", model: codexModel, instructions: "", review_target: "candidate_diff", position: { x: 464, y: 128 } },
    ],
    edges: [
      { edge_id: "e1", source_node_id: "plan", target_node_id: "fe" },
      { edge_id: "e2", source_node_id: "plan", target_node_id: "be" },
      { edge_id: "e3", source_node_id: "fe", target_node_id: "rev" },
      { edge_id: "e4", source_node_id: "be", target_node_id: "rev" },
    ],
  };
  const directAdvisories = analyzeWorkflowAdvisories(fiveNodeDirectReview);
  assert.equal(directAdvisories.length, 1);
  assert.equal(directAdvisories[0].code, "MULTI_CANDIDATE_DIRECT_REVIEW");
  assert.deepEqual(directAdvisories[0].node_ids, ["rev", "fe", "be"]);

  // 4. Six-node mixed-provider FE (antigravity, defer) + BE (codex, defer) -> integrate (codex, run) -> review
  //    triggers ONLY CROSS_PROVIDER_HIGH_RISK_MIX (no deferred-gate or multi-candidate warnings).
  const sixNodeMixed: WorkflowGraphDto = {
    format_version: 2,
    nodes: [
      { node_id: "fe", kind: "execute", title: "前端实现", model: agyModel, instructions: "", execution_mode: "modify_code", gate_policy: "defer", position: { x: 16, y: 48 } },
      { node_id: "be", kind: "execute", title: "后端实现", model: codexModel, instructions: "", execution_mode: "modify_code", gate_policy: "defer", position: { x: 16, y: 208 } },
      { node_id: "int", kind: "execute", title: "联调整合", model: codexModel, instructions: "", execution_mode: "modify_code", candidate_source_policy: "auto", position: { x: 240, y: 128 } },
      { node_id: "rev", kind: "review", title: "核验与合并", model: codexModel, instructions: "", review_target: "candidate_diff", position: { x: 464, y: 128 } },
    ],
    edges: [
      { edge_id: "e1", source_node_id: "fe", target_node_id: "int" },
      { edge_id: "e2", source_node_id: "be", target_node_id: "int" },
      { edge_id: "e3", source_node_id: "int", target_node_id: "rev" },
    ],
  };
  const mixedAdvisories = analyzeWorkflowAdvisories(sixNodeMixed);
  assert.equal(mixedAdvisories.length, 1);
  assert.equal(mixedAdvisories[0].code, "CROSS_PROVIDER_HIGH_RISK_MIX");
  assert.deepEqual(mixedAdvisories[0].node_ids, ["int", "fe", "be", "rev"]);

  // 5. Same-provider write lineage (all antigravity writes + deferred FE/BE -> run integrate -> codex review) => 0 warnings!
  const sixNodeClean: WorkflowGraphDto = {
    ...sixNodeMixed,
    nodes: sixNodeMixed.nodes.map((n) =>
      n.node_id === "be" || n.node_id === "int" ? { ...n, model: agyNeon } : n,
    ),
  };
  assert.deepEqual(analyzeWorkflowAdvisories(sixNodeClean), []);

  // 6. Deferred-gate node whose downstream write node forks from base (does NOT inherit) triggers DEFERRED_GATE_WITHOUT_DOWNSTREAM_GATE_NODE
  const orphanedDefer: WorkflowGraphDto = {
    format_version: 2,
    nodes: [
      { node_id: "fe", kind: "execute", title: "前端实现", model: agyModel, instructions: "", execution_mode: "modify_code", gate_policy: "defer", position: { x: 16, y: 128 } },
      { node_id: "other", kind: "execute", title: "独立分支", model: agyNeon, instructions: "", execution_mode: "modify_code", candidate_source_policy: "base", position: { x: 240, y: 128 } },
    ],
    edges: [{ edge_id: "e1", source_node_id: "fe", target_node_id: "other" }],
  };
  const orphanAdvisories = analyzeWorkflowAdvisories(orphanedDefer);
  assert.equal(orphanAdvisories.length, 1);
  assert.equal(orphanAdvisories[0].code, "DEFERRED_GATE_WITHOUT_DOWNSTREAM_GATE_NODE");
  assert.deepEqual(orphanAdvisories[0].node_ids, ["fe"]);
});

test("Phase 4B.2 P1-8: verifyQuotaResumeInput enforces strict boolean clear_cooldown and owner_generation", () => {
  const registry = new WorkflowStateRegistry();
  const detail = makeSampleDetail({
    summary: {
      mission_handle: "m_quota",
      mission_id: "msn_quota",
      workspace_handle: "w_1",
      goal: "Quota resume test",
      status: "paused_for_human",
      current_stage: "plan",
      owner_generation: 3,
      pause_reason: "PROVIDER_QUOTA_EXHAUSTED",
      target_branch: "main",
      base_commit_sha: "3".repeat(40),
      canonical_plan_sha256: null,
      plan_summary: "",
      created_at: "2026-12-07T15:00:00Z",
      updated_at: "2026-12-07T15:00:00Z",
      workflow_is_dag: true,
    },
    pending_approval: null,
  });
  const reg = registry.registerMissionDetail(detail);
  assert.ok(reg);

  // String "false" MUST be rejected by strict boolean validation
  const badBool = registry.verifyQuotaResumeInput({
    mission_handle: reg.summary.mission_handle,
    node_id: "node_plan",
    attempt_no: 1,
    owner_generation: 3,
    clear_cooldown: "false" as unknown as boolean,
  });
  assert.equal(badBool.ok, false);
  if (!badBool.ok) {
    assert.equal(badBool.error.code, "INVALID_ARGS");
  }

  // Stale generation MUST be rejected
  const staleGen = registry.verifyQuotaResumeInput({
    mission_handle: reg.summary.mission_handle,
    node_id: "node_plan",
    attempt_no: 1,
    owner_generation: 2,
    clear_cooldown: false,
  });
  assert.equal(staleGen.ok, false);
  if (!staleGen.ok) {
    assert.equal(staleGen.error.code, "STALE_GENERATION");
  }

  // Valid boolean passes
  const okReq = registry.verifyQuotaResumeInput({
    mission_handle: reg.summary.mission_handle,
    node_id: "node_plan",
    attempt_no: 1,
    owner_generation: 3,
    clear_cooldown: false,
  });
  assert.equal(okReq.ok, true);
});

test("Phase 4D P2: editing goal, gates, or pause setting invalidates applied auto-routed/generated workflow", () => {
  let base = createInitialMissionState();
  base = applyPresetsLoaded(base, [DEFAULT_BUILT_IN_PRESET]);
  const presetNodeCount = base.activeWorkflow.nodes.length;
  assert.equal(presetNodeCount, 4);

  const leanGraph: WorkflowGraphDto = {
    format_version: 2,
    nodes: [
      {
        node_id: "node_implement",
        kind: "execute",
        title: "实现与门禁",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
        instructions: "",
        execution_mode: "modify_code",
        gate_policy: "run",
        position: { x: 160, y: 140 },
      },
      {
        node_id: "node_code_review",
        kind: "review",
        title: "核验与合并",
        model: DEFAULT_BUILT_IN_PRESET.stage_models.code_review,
        instructions: "",
        review_target: "candidate_diff",
        position: { x: 480, y: 140 },
      },
    ],
    edges: [
      {
        edge_id: "e_impl_rev",
        source_node_id: "node_implement",
        target_node_id: "node_code_review",
      },
    ],
  };

  const routed = applyRoutePreviewLoaded(
    { ...base, busyAction: "preview_route" },
    {
      template_id: "lean",
      source: "deterministic_template",
      risk_level: "low",
      is_high_risk: false,
      matched_protected_paths: [".github/workflows/ci.yml"],
      reasons: ["lean"],
      warnings: [],
      requires_human_confirmation: false,
      recommend_on_demand_generation: false,
      deliverable: true,
      allow_write: true,
      codex_quota_pressure: "normal",
      independent_reviewer_available: true,
      eligible_final_review_providers: ["codex"],
      estimated_node_count: 2,
      estimated_calls: 2,
      workflow: leanGraph,
      planner_calls_used: 0,
    },
  );
  assert.equal(routed.workflowSource, "auto_route");
  assert.equal(routed.activeWorkflow.nodes.length, 2);
  assert.deepEqual(routed.declaredProtectedPaths, [".github/workflows/ci.yml"]);

  const saved = { ...DEFAULT_BUILT_IN_PRESET, preset_id: "saved", workflow: leanGraph, workflow_version: 2 as const };
  const afterSave = applyPresetsLoaded({ ...routed, selectedPresetId: saved.preset_id }, [saved]);
  assert.equal(afterSave.workflowSource, "manual");
  assert.equal(afterSave.routePreview, null);
  assert.deepEqual(afterSave.declaredProtectedPaths, []);
  assert.equal(afterSave.hasCustomWorkflowConfig, true);

  // 1. Editing goal invalidates the old auto-routed graph, source, declarations, and preview
  const afterGoal = applyGoalChange({ ...routed, busyAction: "generate_dag" }, "新目标");
  assert.equal(afterGoal.goal, "新目标");
  assert.equal(afterGoal.workflowSource, "manual");
  assert.equal(afterGoal.routePreview, null);
  assert.deepEqual(afterGoal.declaredProtectedPaths, []);
  assert.equal(afterGoal.activeWorkflow.nodes.length, 4);
  assert.equal(afterGoal.busyAction, null);

  // 2. Toggling pauseAfterPlanApproved invalidates the old routed graph so stale Lean cannot launch
  const afterPause = applyPauseAfterPlanChange(routed, true);
  assert.equal(afterPause.pauseAfterPlanApproved, true);
  assert.equal(afterPause.workflowSource, "manual");
  assert.equal(afterPause.routePreview, null);
  assert.equal(afterPause.activeWorkflow.nodes.length, 4);

  // 3. Editing gateCommands invalidates the old routed graph
  const afterGates = applyGateCommandsChange(routed, [["pytest"]]);
  assert.deepEqual(afterGates.gateCommands, [["pytest"]]);
  assert.equal(afterGates.workflowSource, "manual");
  assert.equal(afterGates.routePreview, null);
  assert.equal(afterGates.activeWorkflow.nodes.length, 4);

  // 4. Manual workflow edits remain intact when editing goal/gates/pause
  const manualCustom = applyActiveWorkflowChange(base, leanGraph);
  assert.equal(manualCustom.workflowSource, "manual");
  const manualAfterGoal = applyGoalChange(manualCustom, "手工图改目标");
  assert.equal(manualAfterGoal.workflowSource, "manual");
  assert.equal(manualAfterGoal.activeWorkflow.nodes.length, 2);
});

test("Phase 4E.1: native project policy sign & revoke gates enforce dialog confirmation and allow_network=false", async () => {
  const registry = new WorkflowStateRegistry();
  const ws = registry.registerWorkspace("C:\\repo\\p4e", {
    repo_label: "p4e",
    repo_common_dir_sha256: "a".repeat(64),
    target_branch: "main",
    head_sha: "1".repeat(40),
    working_tree_clean: true,
    models_catalog: [],
    git_isolation_ok: true,
    warnings: [],
  });

  const futureIso = new Date(Date.now() + 3600_000).toISOString();

  // 1. allow_network=true MUST be rejected before showing native dialog
  let dialogCalled = false;
  const badNet = await executeNativeProjectPolicySignGate({
    req: {
      workspace_handle: ws.workspace_handle,
      target_branch: "main",
      allowed_write_globs: ["src/**"],
      allow_network: true as unknown as false,
      expires_at: futureIso,
    },
    registry,
    confirmNativeDialog: async () => {
      dialogCalled = true;
      return true;
    },
    dispatchToWorker: async () => ({ ok: true }),
  });
  assert.equal(badNet.ok, false);
  assert.equal(badNet.error?.code, "POLICY_NETWORK_FORBIDDEN");
  assert.equal(dialogCalled, false);

  // 2. Native dialog declined MUST NOT dispatch to worker
  let workerDispatched = false;
  const declined = await executeNativeProjectPolicySignGate({
    req: {
      workspace_handle: ws.workspace_handle,
      target_branch: "main",
      allowed_write_globs: ["src/**"],
      gate_commands: [["pytest"]],
      auto_merge_local: true,
      expires_at: futureIso,
    },
    registry,
    confirmNativeDialog: async () => false,
    dispatchToWorker: async () => {
      workerDispatched = true;
      return { ok: true };
    },
  });
  assert.equal(declined.cancelled, true);
  assert.equal(workerDispatched, false);

  // 3. Confirmed native dialog dispatches with human_confirmed_native_dialog=true and allow_network=false
  let capturedPayload: Record<string, unknown> | null = null;
  const signed = await executeNativeProjectPolicySignGate({
    req: {
      workspace_handle: ws.workspace_handle,
      target_branch: "main",
      allowed_write_globs: ["src/**"],
      allowed_command_prefixes: [["pytest"]],
      gate_commands: [["pytest"]],
      auto_merge_local: true,
      expires_at: futureIso,
    },
    registry,
    confirmNativeDialog: async () => true,
    dispatchToWorker: async (payload) => {
      capturedPayload = payload;
      return { ok: true, policy: { policy_id: "pol_12345678" } };
    },
  });
  assert.equal(signed.ok, true);
  assert.equal(capturedPayload!["human_confirmed_native_dialog"], undefined);
  assert.equal(capturedPayload!["allow_network"], false);
  assert.equal(capturedPayload!["auto_merge_local"], true);

  // 4. Revoke validation rejects invalid policy_id and accepts valid policy_id
  const badRev = validateRevokeProjectPolicyRequest(
    { workspace_handle: ws.workspace_handle, policy_id: "bad_id" },
    registry,
  );
  assert.equal(badRev.ok, false);
  const okRev = validateRevokeProjectPolicyRequest(
    { workspace_handle: ws.workspace_handle, policy_id: "pol_12345678", reason: "STOP" },
    registry,
  );
  assert.equal(okRev.ok, true);
});

test("a newly bound workspace drops the previous inbox and rejects an old snapshot", () => {
  const workspace = {
    workspace_handle: "w_1", repo_label: "first", repo_common_dir_sha256: "a".repeat(64),
    target_branch: "main", head_sha: "b".repeat(40), working_tree_clean: true,
    models_catalog: [], git_isolation_ok: true, warnings: [],
  };
  const detail = makeSampleDetail();
  const previous = applyMissionDetail(applyWorkspaceBound(createInitialMissionState(), workspace), detail);
  assert.equal(previous.missions.length, 1);
  assert.ok(previous.activeMissionDetail);
  const next = applyWorkspaceBound(previous, { ...workspace, workspace_handle: "w_2", repo_label: "second" });
  assert.deepEqual(next.missions, []);
  assert.equal(next.selectedMissionHandle, null);
  assert.equal(next.activeMissionDetail, null);
  assert.deepEqual(next.liveEvents, []);
  assert.equal(next.pendingDialog, null);
  assert.strictEqual(applyMissionDetail(next, detail), next);
});
