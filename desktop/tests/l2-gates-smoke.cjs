// Actual renderer + sandboxed preload; all worker replies are offline fixtures.
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const os = require("node:os");
const { app, BrowserWindow, ipcMain, nativeTheme } = require("electron");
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
    candidates: [candidate], gate_commands: [{ gate_index: 0, gate_name: "test", argv: ["node", "--test", "test with spaces.cjs", ""] }] } };

  let release; const launches = [], retries = [], checkpoints = [];
  ipcMain.handle("nice:get-app-meta", () => ({ theme: nativeTheme.themeSource }));
  ipcMain.handle("nice:set-theme", (_, value) => { nativeTheme.themeSource = value; return true; });
  ipcMain.handle("nice:list-presets", () => [DEFAULT_BUILT_IN_PRESET]);
  ipcMain.handle("nice:select-workspace-dialog", () => ({ workspace }));
  let scans = 0, autoScans = 0, finishRefresh;
  const diffOffsets = [];
  const patch = "diff --git a/index.html b/index.html\n--- a/index.html\n+++ b/index.html\n@@ -4 +4 @@\n-first\n+last 🎨\n";
  const split = patch.indexOf("+last") + 2;
  let staleDiff = false;
  ipcMain.handle("nice:discover-models", async (_, handle, background) => {
    assert.equal(handle, workspace.workspace_handle);
    if (background) {
      autoScans++;
      const extra = { ...dsh, native_model: "deepseek-official/extra" };
      return { ok: true, discovery: { models_catalog: [dsh, extra],
        providers_status: [{ ...dsStatus, cli_version: "auto-fixture" }, opStatus] } };
    }
    scans++;
    if (scans === 2) await new Promise(resolve => { finishRefresh = resolve; });
    return { ok: true, discovery: { models_catalog: [dsh], providers_status: [{ ...dsStatus, cli_version: "fixture-v2" }, opStatus] } };
  });
  ipcMain.handle("nice:get-workflow-candidate-diff", (_, req) => {
    assert.equal(req.candidate_id, candidate.candidate_id);
    diffOffsets.push(req.offset_chars);
    const txt = req.offset_chars === 0 ? patch.slice(0, split) : patch.slice(split);
    return { ok: true, page: { candidate_id: candidate.candidate_id, candidate_head_sha: candidate.candidate_head_sha,
      target_base_commit_sha: candidate.target_base_commit_sha, diff_sha256: staleDiff ? "0".repeat(64) : candidate.diff_sha256,
      offset_chars: req.offset_chars, limit_chars: 60000, total_chars: Array.from(patch).length, has_more: req.offset_chars === 0,
      next_offset: req.offset_chars === 0 ? split : null, diff_chunk: txt, diff_stat: "", files_changed: [], protected_paths_touched: [] } };
  });
  ipcMain.handle("nice:list-missions", () => ({ ok: true, missions: [summary] }));
  ipcMain.handle("nice:get-mission-detail", () => ({ ok: true, mission: detail }));
  // Split a Markdown marker across pages as a streaming provider would.
  const speech = [
    "1. **拆分核心运动学模块*",
    "*：实现速度控制\n2. **编写自动化测试**：使用 `node:test`\n\n我会把：\n- 海滨天空\n- 车轮\n\n" +
      "### 验证结果\n```js\nconst speed = 14;\n```\n\n[src/main.mjs](file:///D:/project/src/main.mjs)\n\n" +
      "<button>示例</button> ![示意图](https://example.invalid/pic)\n\n" +
      '{"summary":"测试通过","private":"hidden-protocol-field"}',
  ];
  ipcMain.handle("nice:get-model-speech", (_, mission, cursor) => {
    const index = Number(cursor);
    const chunks = index < speech.length ? [{ node_id: "write", native_model: "fixture", attempt_no: 1,
      ts: "2026-12-12T01:02:03Z", seq: String(index + 1), text: speech[index] }] : [];
    return { ok: true, page: { chunks, cursor: String(index + chunks.length), has_more: index + 1 < speech.length } };
  });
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
  for (const theme of ["dark", "light", "system"]) {
    await wait(() => js(`!document.querySelector('input[name=theme][value=${theme}]').disabled`), "theme ready");
    await js(`document.querySelector('input[name=theme][value=${theme}]').click()`);
    await wait(() => nativeTheme.themeSource === theme &&
      js(`document.querySelector('input[name=theme][value=${theme}]').checked`), "selected theme");
    if (theme !== "system") await wait(() => js(`getComputedStyle(document.documentElement).colorScheme === '${theme}'`), "theme CSS");
  }
  await js("document.querySelector('[data-workspace-action=create]').click()");
  await wait(() => js("!!document.querySelector('.wf-run-inspector')"), "bound fixture");
  const openDraft = async () => {
    await js("document.querySelector('[data-studio-action=compose]').click()");
    await wait(() => js("!!document.querySelector('.goal-textarea')?.checkVisibility()"), "new task");
  };
  const fillGoal = () => js(`{
    const t = document.querySelector('.goal-textarea');
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(t, 'demo');
    t.dispatchEvent(new Event('input', { bubbles: true }));
  }`);
  await openDraft();
  assert.equal(await js(`document.querySelector('select[id$="-plan-provider"]').value`), "deepseek_harness");
  await js("document.querySelector('.provider-status summary').click()");
  await wait(() => js("document.querySelector('.provider-status-panel').innerText.includes('auto-fixture')"), "automatic refresh");
  assert.equal(autoScans, 1);
  assert.match(await js("document.querySelector('.provider-status-panel').innerText"), /可用模型：2/);
  assert.equal(await js(`document.querySelector('select[id$="-plan-model"] option[value="deepseek-official/extra"]')?.disabled`), false);
  assert.equal(await js(`document.querySelector('select[id$="-plan-model"]').value`), dsh.native_model);
  assert.equal(scans, 0);
  assert.match(await js("document.querySelector('.provider-status-panel').innerText"), /OpenCode[\s\S]*登录：否/);
  await js("document.querySelector('.provider-status button').click()");
  await wait(() => js("document.querySelector('.provider-status-panel').innerText.includes('fixture-v2')"), "updated CLI status");
  assert.equal(scans, 1);
  await js("document.querySelector('.provider-status summary').click()");
  await js("document.querySelector('.gate-disclosure > summary').click()");
  assert.equal(await js("document.querySelector('.gate-toolbar input').checked"), false);
  assert.equal(await js("document.querySelector('.gate-body [role=status]')"), null);
  await fillGoal();
  const launch = () => js("document.querySelector('.goal-composer .btn-primary-pill').click()");
  await js("document.querySelector('.provider-status summary').click(); document.querySelector('.provider-status button').click()");
  await wait(() => !!finishRefresh && js("document.querySelector('.goal-composer .btn-primary-pill').innerText.includes('扫描后启动')"), "scan pending");
  await launch();
  await wait(() => js("document.querySelector('.goal-composer .btn-primary-pill').innerText.includes('取消等待')"), "launch queued");
  await launch();
  await wait(() => js("document.querySelector('.goal-composer .btn-primary-pill').innerText.includes('扫描后启动')"), "launch cancelled");
  await launch();
  await wait(() => js("document.querySelector('.goal-composer .btn-primary-pill').innerText.includes('取消等待')"), "queued again");
  assert.equal(autoScans, 1);
  assert.deepEqual(launches, []);
  finishRefresh();
  await wait(() => launches.length === 1 && js("!!document.querySelector('.wf-run-inspector')?.checkVisibility()"), "local launch completed");
  await openDraft();
  assert.equal(await js("document.querySelector('.goal-textarea').value"), "");
  await fillGoal();
  await js("document.querySelector('.gate-disclosure > summary').click()");
  await js("document.querySelector('.gate-toolbar input').click()");
  await wait(() => js("document.querySelector('.gate-body [role=status]')?.innerText.includes('防火墙')"), "strict hint");
  await launch(); await wait(() => js("document.querySelector('.error-banner')?.innerText.includes('GATE_ENVIRONMENT_NOT_READY')"), "strict rejection");
  assert.deepEqual(launches, ["local", "strict_offline"]);
  assert.equal(await js("document.querySelector('.goal-textarea').value"), "demo");
  await js("document.querySelector('.mission-list-item').click()");
  await wait(() => js("!!document.querySelector('.wf-run-inspector')?.checkVisibility()"), "return to running task");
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
  assert.equal(await js("document.querySelector('.wf-code-details').open"), false);
  assert.equal(await js("document.querySelector('.wf-test-details').open"), false);
  assert.equal(await js("!!document.querySelector('[aria-label=切换候选版本]')"), false);
  await js("document.querySelector('.wf-code-details summary').click()");
  await diffButton("加载 Diff");
  await wait(() => js("document.querySelector('.wf-diff-box')?.textContent.includes('first')"), "first page of full diff");
  await diffButton("加载更多 Diff");
  await wait(() => js("document.querySelector('.wf-diff-box')?.textContent.includes('last')"), "second page of full diff");
  assert.deepEqual(diffOffsets.slice(-2), [0, split]);
  assert.equal(await js("document.querySelector('.wf-diff-box').textContent"), patch);
  assert.equal(await js("document.querySelector('.patch-line.is-added').dataset.after"), "4");
  assert.equal(await js("document.querySelector('.patch-line.is-removed').dataset.before"), "4");
  assert.ok(await js("document.querySelector('.patch-files').innerText.includes('index.html')"));
  await js("document.querySelector('.patch-files button').click()");
  assert.equal(await js("document.activeElement.matches('.wf-diff-box')"), true);
  staleDiff = true;
  await diffButton("重新加载");
  await wait(() => js("!!document.querySelector('.candidate-diff [role=alert]')"), "reject mismatched Diff");
  assert.equal(await js("document.querySelector('.wf-diff-box')"), null);
  staleDiff = false;
  await diffButton("重试");
  await wait(() => js("document.querySelector('.wf-diff-box')?.textContent.includes('first')"), "retry after stale Diff");
  console.log("PROVIDER_UI_SMOKE_PASS");
  await js("document.querySelector('[role=tab][id$=wf-tab-node]').click()");
  await wait(() => js("document.querySelector('.wf-run-inspector').innerText.includes('继续流程')"), "explicit continue after L2");
  assert.equal(checkpoints.length, 0);
  await js(`{ const next = [...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='继续流程'); next.click(); next.click(); }`);
  await wait(() => checkpoints.length === 1, "continue only on explicit click");
  assert.deepEqual(checkpoints[0], { mission_handle: summary.mission_handle, node_id: "write", attempt_no: 1,
    owner_generation: 1, action: "continue" });
  assert.equal(launches.length, 2); assert.equal(retries.length, 1);
  const run = detail.workflow_run;
  const pushDetail = () => win.webContents.send("nice:workflow-event", { type: "mission_state_changed", detail });
  const openTab = tab => js(`document.querySelector('[role=tab][id$=wf-tab-${tab}]').click()`);

  for (const tab of ["node", "events"]) {
    await openTab(tab);
    await wait(() => js("document.querySelector('.wf-speech-text')?.innerText.includes('测试通过')"), "formatted model speech");
    assert.deepEqual(await js(`(() => {
      const body = document.querySelector('.wf-speech-text');
      return [body.querySelector("ol li strong")?.textContent, body.querySelector("li code")?.textContent,
        body.querySelectorAll("ul li").length, body.querySelector("h3")?.textContent,
        body.querySelector("pre code")?.textContent.trim(), body.querySelectorAll("button,a,img").length,
        body.textContent.includes("**"), body.textContent.includes("hidden-protocol-field"),
        body.textContent.includes("src/main.mjs"), body.textContent.includes("file:///")];
    })()`), ["拆分核心运动学模块", "node:test", 2, "验证结果", "const speed = 14;", 0, false, false, true, false]);
  }
  await openTab("node");

  // Cache the first attempt, then deliver a snapshot with an earlier attempt listed last.
  const reads = [];
  ipcMain.handle("nice:get-workflow-node-output", (_, req) => {
    reads.push([req.node_id, req.attempt_no]);
    const output = req.node_id + "-" + req.attempt_no;
    return { ok: true, chunk: { mission_id: summary.mission_id, node_id: req.node_id, attempt_no: req.attempt_no,
      offset: req.offset, total_chars: output.length, has_more: false, next_offset: null, output_text: output } };
  });
  const write = run.nodes[0];
  Object.assign(write, { status: "completed", error_code: null, error_message: null, output_truncated: true, output_text: "preview" });
  pushDetail();
  const hasOutput = text => js(`document.querySelector('.wf-run-inspector-output')?.textContent.includes('${text}')`);
  await wait(() => hasOutput("write-1"), "first attempt output");
  await js("document.querySelector('[data-workflow-node-id=write]').click()");
  const second = { ...spec, node_id: "second", title: "并行输出" };
  run.snapshot.nodes.push(second);
  run.nodes.unshift({ ...write, id: "nr2", attempt_no: 2 });
  run.nodes.push({ ...write, ...second, id: "nr3", attempt_no: 3 });
  pushDetail();
  await wait(() => hasOutput("write-2"), "reworked output");
  await openTab("terminals");
  await wait(() => js("document.querySelector('.wf-terminals-grid')?.innerText.includes('write-2')"), "cached rework in terminals");
  await js("document.querySelector('.wf-terminal-col:last-child button').click()");
  await wait(() => js("document.querySelector('.wf-terminals-grid')?.innerText.includes('second-3')"), "terminal output attempt");
  assert.deepEqual(reads, [["write", 1], ["write", 2], ["second", 3]]);

  const configs = [];
  ipcMain.handle("nice:configure-workflow-gates", (_, req) => {
    configs.push(req.gate_commands);
    return { ok: false, cancelled: true }; // Stop before running any command.
  });
  await openTab("candidates");
  await wait(() => js("document.querySelectorAll('.wf-candidates-panel .gate-arg-input').length === 4"), "individual arguments");
  await js("document.querySelector('.wf-test-details summary').click()");
  await diffButton("保存并运行测试");
  await wait(() => configs.length === 1 && js("!document.querySelector('.wf-candidates-panel .gate-arg-input').disabled"), "save unchanged");
  assert.deepEqual(configs[0], [["node", "--test", "test with spaces.cjs", ""]]);
  await js(`{
    const input = document.querySelectorAll('.wf-candidates-panel .gate-arg-input')[2];
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, ' 新 文件.cjs ');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }`);
  detail.summary.goal = "updated while editing gates";
  pushDetail();
  await wait(() => js("document.querySelector('.run-heading h1').textContent.includes('updated while editing gates')"), "background update");
  await js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))");
  await diffButton("保存并运行测试");
  await wait(() => configs.length === 2, "save edited");
  assert.deepEqual(configs[1], [["node", "--test", " 新 文件.cjs ", ""]]);

  const review = { ...spec, node_id: "review", title: "审阅", kind: "review", review_target: "candidate_diff" };
  const current = { ...candidate, candidate_id: "cand_new", version_no: 2, attempt_no: 2, candidate_head_sha: "d".repeat(40) };
  const receipt = c => ({ candidate_id: c.candidate_id, mission_id: c.mission_id, status: "valid",
    candidate_head_sha: c.candidate_head_sha, diff_sha256: c.diff_sha256, target_base_commit_sha: c.target_base_commit_sha,
    target_head_sha_at_review: c.target_base_commit_sha, verdict: "changes_requested", blocking_issues: ["fix " + c.candidate_id] });
  candidate.reviews = [receipt(candidate)];
  current.reviews = [receipt(current)];
  run.candidates.push(current);
  run.snapshot.nodes.push(review);
  run.nodes.push({ ...write, ...review, id: "nr4", status: "awaiting_human", attempt_no: 2, output_truncated: false,
    candidate_id: current.candidate_id, candidate_head_sha: current.candidate_head_sha });
  pushDetail();
  const panelHas = text => js(`document.querySelector('.wf-candidate-detail')?.innerText.includes('${text}')`);
  const rework = "按审阅意见打回修改";
  const switchVersion = index => js(`{
    const select = document.querySelector('[aria-label=切换候选版本]');
    select.selectedIndex = ${index};
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }`);
  await wait(() => panelHas("fix cand_new"), "latest version selected automatically");
  await switchVersion(0);
  await wait(() => panelHas("fix cand_exact"), "older candidate feedback");
  assert.equal(await panelHas(rework), false);
  await switchVersion(1);
  await wait(() => panelHas(rework), "matching review");
  current.reviews[0].diff_sha256 = "0".repeat(64);
  pushDetail();
  await wait(async () => !(await panelHas(rework)), "stale review hidden");
  current.reviews = [receipt(current)];
  pushDetail();
  await wait(() => panelHas(rework), "valid review restored");
  await diffButton(rework);
  await wait(() => checkpoints.length === 2, "rework matching candidate");
  assert.deepEqual(checkpoints[1], { mission_handle: summary.mission_handle, node_id: "review", attempt_no: 2,
    owner_generation: 1, action: "rework", comment: "fix cand_new" });
  const opened = [];
  ipcMain.handle("nice:open-workspace", (_, handle) => {
    opened.push(reg.getWorkspaceRoot(handle));
    return { ok: true };
  });
  const hasFolder = () => js("document.querySelector('.wf-run-actions').innerText.includes('打开工作目录')");
  assert.equal(await hasFolder(), false);
  Object.assign(run.nodes.at(-1), { error_code: "REVIEW_TIMEOUT", error_message: "审阅连续两次超时" });
  run.candidates.at(-1).reviews = [];
  detail.summary.pause_reason = "REVIEW_TIMEOUT";
  pushDetail();
  await openTab("node");
  await wait(() => js("document.querySelector('.wf-run-inspector')?.innerText.includes('立即查看并确认') || document.querySelector('.wf-run-inspector')?.innerText.includes('继续审阅')"), "review attention");
  assert.equal(await js("document.querySelector('.wf-run-actions').innerText.includes('继续运行')"), false);
  assert.ok(await js("document.querySelector('.wf-run-actions, .wf-run-inspector') && document.body.innerText.includes('继续审阅')"));
  await js("[...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='立即查看并确认')?.click()");
  await wait(() => js("document.querySelector('.wf-run-inspector')?.innerText.includes('继续审阅')"), "resume review");
  await js("[...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='继续审阅').click()");
  await wait(() => checkpoints.length === 3, "retry just the review node");
  assert.deepEqual(checkpoints[2], { mission_handle: summary.mission_handle, node_id: "review", attempt_no: 2,
    owner_generation: 1, action: "continue" });
  current.status = "merged";
  run.nodes.at(-1).status = "completed";
  run.status = detail.summary.status = "completed";
  detail.summary.pause_reason = "";
  pushDetail();
  await wait(hasFolder, "open workspace in overview");
  await openTab("candidates");
  await wait(() => panelHas("代码变更"), "merged candidate");
  assert.equal(await js("!!document.querySelector('.wf-test-details, .wf-review-details')"), false);
  await js("[...document.querySelectorAll('.wf-run-actions button')].find(b=>b.innerText.includes('打开工作目录')).click()");
  await wait(() => opened.length === 1, "open bound project directory");
  assert.deepEqual(opened, [scratch]);
  win.destroy();
}

app.whenReady().then(check).then(() => { console.log("L2_GATES_SMOKE_PASS"); app.exit(0); })
  .catch(e => { console.error(e); app.exit(1); });
app.once("quit", () => { try { fs.rmSync(scratch, { recursive: true, force: true }); } catch {} });
