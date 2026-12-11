// Actual renderer + sandboxed preload; all worker replies are offline fixtures.
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const os = require("node:os");
const { app, BrowserWindow, ipcMain } = require("electron");
const { WorkflowStateRegistry, validateLaunchMissionRequest, DEFAULT_BUILT_IN_PRESET } = require("../dist-electron/electron/security");
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "nice-l2-renderer-"));
app.setPath("userData", scratch);

async function check() {
  const reg = new WorkflowStateRegistry();
  const dsh = { provider: "deepseek_harness", native_model: "deepseek-official/fixture", available: true,
    supported_reasoning_levels: ["off", "high"] };
  const dsStatus = { provider: dsh.provider, installed: true, authenticated: true, models_available: true, status: "ready" };
  const opStatus = { provider: "opencode", installed: true, authenticated: false, models_available: false, status: "auth_required" };
  const workspace = reg.registerWorkspace(scratch, { repo_label: "Test", repo_common_dir_sha256: "a".repeat(64),
    target_branch: "main", head_sha: "1".repeat(40), working_tree_clean: true, models_catalog: [dsh], providers_status: [dsStatus, opStatus],
    git_isolation_ok: true, warnings: [], gate_environment: { local_ready: true, strict_offline_ready: false,
      strict_offline_network_policy: "unverified_firewall_disabled", strict_offline_reason: "Public=False" } });
  const summary = { workspace_handle: workspace.workspace_handle, mission_id: "msn_fixture", mission_handle: "m_fixture",
    goal: "renderer gate fixture", owner_generation: 1, workflow_is_dag: true, target_branch: "main", current_stage: "implement",
    status: "paused_for_human", pause_reason: "QUALITY_GATE_INFRA_FAILURE", created_at: "", updated_at: "" };
  const spec = { node_id: "write", title: "实现", kind: "execute", model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
    execution_mode: "modify_code", instructions: "", position: { x: 80, y: 80 } };
  const candidate = { mission_id: summary.mission_id, candidate_id: "cand_exact", candidate_head_sha: "f".repeat(40),
    node_id: "write", target_base_commit_sha: "1".repeat(40), worktree_start_commit_sha: "1".repeat(40), diff_sha256: "e".repeat(64),
    status: "active", version_no: 1, attempt_no: 1, parent_candidate_ids: [], protected_paths_touched: [], files_changed: ["index.html"],
    gates_configured: true, gates_passed: false, gates: [], reviews: [], merge_authorizations: [], eligible_reviewer_providers: [],
    contributing_providers: [], branch_name: "candidate", gate_failure: { error_code: "QUALITY_GATE_INFRA_FAILURE",
      reason: "unverified_firewall_disabled", category: "environment_or_infra_failure", summary: "Fixture firewall off" } };
  const detail = { summary, events: [], pending_approval: null, workflow_run: { mission_id: summary.mission_id, format_version: 2,
    status: "paused_for_human", snapshot: { format_version: 2, nodes: [spec], edges: [] }, max_concurrency: 1,
    nodes: [{ ...spec, id: "nr", mission_id: summary.mission_id, status: "awaiting_human", attempt_no: 1,
      output_json: {}, output_text: "", input_sources: [], error_code: "QUALITY_GATE_INFRA_FAILURE", error_message: "fixture infra",
      candidate_id: candidate.candidate_id, candidate_head_sha: candidate.candidate_head_sha }],
    candidates: [candidate], gate_commands: [{ gate_index: 0, gate_name: "test", argv: ["node", "--test", "test with spaces.cjs"] }] } };

  let release; const launches = [], retries = [], checkpoints = [];
  ipcMain.handle("nice:list-presets", () => [DEFAULT_BUILT_IN_PRESET]);
  ipcMain.handle("nice:select-workspace-dialog", () => ({ workspace }));
  let scans = 0;
  const diffOffsets = [];
  ipcMain.handle("nice:discover-models", (_, handle) => {
    assert.equal(handle, workspace.workspace_handle); scans++;
    return { ok: true, discovery: { models_catalog: [dsh], providers_status: [{ ...dsStatus, cli_version: "fixture-v2" }, opStatus] } };
  });
  ipcMain.handle("nice:get-workflow-candidate-diff", (_, req) => {
    assert.equal(req.candidate_id, candidate.candidate_id);
    diffOffsets.push(req.offset_chars);
    const txt = req.offset_chars === 0 ? "first\n" : "last\n";
    return { ok: true, page: { candidate_id: candidate.candidate_id, candidate_head_sha: candidate.candidate_head_sha,
      target_base_commit_sha: candidate.target_base_commit_sha, diff_sha256: candidate.diff_sha256,
      offset_chars: req.offset_chars, limit_chars: 60000, total_chars: 11, has_more: req.offset_chars === 0,
      next_offset: req.offset_chars === 0 ? 6 : null, diff_chunk: txt, diff_stat: "", files_changed: [], protected_paths_touched: [] } };
  });
  ipcMain.handle("nice:list-missions", () => ({ ok: true, missions: [summary] }));
  ipcMain.handle("nice:get-mission-detail", () => ({ ok: true, mission: detail }));
  ipcMain.handle("nice:launch-mission", (_, req) => {
    const valid = validateLaunchMissionRequest(req, reg);
    assert.ok(valid.ok); launches.push(valid.gate_mode);
    return valid.gate_mode === "strict_offline"
      ? { ok: false, error: { code: "GATE_ENVIRONMENT_NOT_READY", message: "当前网络防火墙未启用" } } : { ok: true, mission: detail };
  });
  ipcMain.handle("nice:confirm-workflow-checkpoint", (_, req) => {
    checkpoints.push(req);
    return { ok: true, mission: detail };
  });
  ipcMain.handle("nice:run-workflow-candidate-gates", async (_, req) => {
    retries.push(req);
    await new Promise(r => { release = r; });
    candidate.gate_failure = { error_code: "QUALITY_GATE_CODE_FAILURE", category: "code_test_failure",
      reason: "assertion", summary: "expected 2, received 1" };
    return { ok: true, mission: detail };
  });
  const win = new BrowserWindow({ show: false, width: 1100, height: 800, webPreferences: {
    preload: path.resolve(__dirname, "../dist-electron/electron/preload.js"), sandbox: true, contextIsolation: true } });
  const js = code => win.webContents.executeJavaScript(code);
  const wait = async (pred, label) => {
    for (let i = 0; i < 160; ++i) { if (await pred()) return; await new Promise(r => setTimeout(r, 25)); }
    throw Error(label + ": " + await js("document.body.innerText.slice(-1200)"));
  };
  await win.loadFile(path.resolve(__dirname, "../dist/index.html"));
  await js("document.querySelector('[data-workspace-action=create]').click()");
  await wait(() => js("!!document.querySelector('.wf-run-inspector')"), "bound fixture");
  assert.equal(await js(`document.querySelector('select[id$="-plan-provider"]').value`), "deepseek_harness");
  await js("document.querySelector('.provider-status summary').click()");
  assert.match(await js("document.querySelector('.provider-status-panel').innerText"), /OpenCode[\s\S]*登录：否/);
  await js("document.querySelector('.provider-status button').click()");
  await wait(() => js("document.querySelector('.provider-status-panel').innerText.includes('fixture-v2')"), "updated CLI status");
  assert.equal(scans, 1);
  await js("document.querySelector('.provider-status summary').click()");
  await js("document.querySelector('.gate-disclosure > summary').click()");
  assert.equal(await js("document.querySelector('.gate-toolbar input').checked"), false);
  assert.equal(await js("document.querySelector('.gate-body [role=status]')"), null);
  await js(`const t=document.querySelector('.goal-textarea'); Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(t,'demo'); t.dispatchEvent(new Event('input',{bubbles:true}));`);
  const launch = () => js("document.querySelector('.goal-composer .btn-primary-pill').click()");
  await launch(); await wait(() => launches.length === 1 && js("!document.querySelector('.gate-toolbar input').disabled"), "local launch completed");
  await js("document.querySelector('.gate-toolbar input').click()");
  await wait(() => js("document.querySelector('.gate-body [role=status]')?.innerText.includes('防火墙')"), "strict hint");
  await launch(); await wait(() => js("document.querySelector('.error-banner')?.innerText.includes('GATE_ENVIRONMENT_NOT_READY')"), "strict rejection");
  assert.deepEqual(launches, ["local", "strict_offline"]);
  assert.ok(await js("document.querySelector('.wf-run-inspector').innerText.includes('门禁环境未就绪')"));
  assert.equal(await js("document.querySelector('.wf-run-inspector').innerText.includes('确认完成')"), false);
  await js(`const b=[...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='重跑门禁'); b.click(); b.click();`);
  await wait(() => !!release, "retry");
  assert.deepEqual(retries, [{ mission_handle: "m_fixture", candidate_id: "cand_exact" }]); release();
  await wait(() => js("document.querySelector('.wf-run-inspector').innerText.includes('expected 2, received 1')"), "new failure");
  assert.ok(await js("document.querySelector('.wf-run-inspector').innerText.includes('测试未通过')"));
  assert.equal(await js("document.body.innerText.includes('门禁环境未就绪 · 实现')"), false);
  await js("document.querySelector('[role=tab][id$=wf-tab-candidates]').click()");
  await wait(() => js("document.querySelector('.wf-candidates-panel')?.innerText.includes('测试未通过')"), "candidate panel failure");
  candidate.gates_passed = true; candidate.gate_failure = null;
  candidate.same_provider_review = true; candidate.diff_truncated = true;
  candidate.eligible_reviewer_providers = ["deepseek_harness"];
  win.webContents.send("nice:workflow-event", { type: "mission_state_changed", detail });
  await wait(() => js("document.querySelector('.wf-candidates-panel')?.innerText.includes('已通过')"), "L2 succeeded");
  assert.equal(await js("document.querySelector('.wf-candidates-panel').innerText.includes('测试未通过')"), false);
  assert.match(await js("document.querySelector('.wf-candidates-panel').innerText"), /单 Provider 同源审阅。.*只审阅了部分 diff。/s);
  const diffButton = name => js(`[...document.querySelectorAll('.wf-candidates-panel button')].find(b=>b.innerText===${JSON.stringify(name)}).click()`);
  await diffButton("加载 Diff");
  await wait(() => js("document.querySelector('.wf-diff-box')?.textContent.includes('first')"), "first page of full diff");
  await diffButton("加载更多 Diff");
  await wait(() => js("document.querySelector('.wf-diff-box')?.textContent.includes('last')"), "second page of full diff");
  assert.deepEqual(diffOffsets.slice(-2), [0, 6]);
  console.log("PROVIDER_UI_SMOKE_PASS");
  await js("document.querySelector('[role=tab][id$=wf-tab-node]').click()");
  await wait(() => js("document.querySelector('.wf-run-inspector').innerText.includes('继续流程')"), "explicit continue after L2");
  assert.equal(checkpoints.length, 0);
  await js(`[...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='继续流程').click()`);
  await wait(() => checkpoints.length === 1, "continue only on explicit click");
  assert.deepEqual(checkpoints[0], { mission_handle: summary.mission_handle, node_id: "write", attempt_no: 1,
    owner_generation: 1, action: "continue" });
  assert.equal(launches.length, 2); assert.equal(retries.length, 1);
  win.destroy();
}

app.whenReady().then(check).then(() => { console.log("L2_GATES_SMOKE_PASS"); app.exit(0); })
  .catch(e => { console.error(e); app.exit(1); });
app.once("quit", () => { try { fs.rmSync(scratch, { recursive: true, force: true }); } catch {} });
