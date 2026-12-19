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

  let notes = {}, attached;
  ipcMain.handle("nice:project-notes", (_, handle, update) => {
    assert.equal(handle, workspace.workspace_handle);
    if (update) notes = update;
    return { ok: true, notes };
  });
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
    const version = detail.workflow_run.candidates.find(c => c.candidate_id === req.candidate_id);
    assert.ok(version);
    diffOffsets.push(req.offset_chars);
    const txt = req.offset_chars === 0 ? patch.slice(0, split) : patch.slice(split);
    return { ok: true, page: { candidate_id: version.candidate_id, candidate_head_sha: version.candidate_head_sha,
      target_base_commit_sha: version.target_base_commit_sha, diff_sha256: staleDiff ? "0".repeat(64) : version.diff_sha256,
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
    const chunks = speech.slice(index, index + 1).map(value => typeof value === "string"
      ? { node_id: "write", native_model: "fixture", attempt_no: 1, ts: "2026-12-12T01:02:03Z",
          seq: String(index + 1), text: value } : value);
    return { ok: true, page: { chunks, cursor: String(index + chunks.length), has_more: index + 1 < speech.length } };
  });
  ipcMain.handle("nice:launch-mission", (_, req) => {
    const valid = validateLaunchMissionRequest(req, reg);
    attached = valid.attachments;
    assert.equal(validateLaunchMissionRequest({ ...req, attachments: [{ name: "../other" }] }, reg).ok, false);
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
    offscreen: true, backgroundThrottling: false,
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
  const modelClick = selector => js(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const closeModels = async () => {
    await modelClick('.mc-header form button');
    await wait(() => js("!document.querySelector('.model-center')"), "model center closed");
  };
  const searchModels = text => js(`{
    const input = document.querySelector('.mc-search input');
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,${JSON.stringify(text)});
    input.dispatchEvent(new Event('input', {bubbles:true}));
  }`);
  await modelClick('.model-center-trigger');
  await wait(() => js("document.querySelector('.mc-detail')?.innerText.includes('auto-fixture')"), "automatic refresh");
  assert.equal(autoScans, 1);
  assert.match(await js("document.querySelector('.mc-facts').innerText"), /2 个可用模型/);
  await searchModels("extra HIGH");
  assert.equal(await js("document.querySelectorAll('.mc-catalog li').length"), 1);
  await searchModels("no-such-model");
  assert.ok(await js("!!document.querySelector('.mc-empty')"));
  await js("document.querySelector('.mc-search input').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,isComposing:true}))");
  assert.equal(await js("document.querySelector('.mc-search input').value"), "no-such-model");
  await modelClick('[aria-label=清空搜索]');
  assert.equal(await js("document.querySelectorAll('.mc-catalog li').length"), 2);
  await modelClick('[data-provider=opencode]');
  assert.match(await js("document.querySelector('.mc-detail').innerText"), /未登录[\s\S]*\/connect/);
  assert.equal(await js("!!document.querySelector('.mc-assign')"), false);
  await modelClick('.mc-stages-link');
  assert.equal(await js(`document.querySelector('#mc-plan-model option[value="deepseek-official/extra"]')?.disabled`), false);
  assert.equal(await js("document.querySelector('#mc-plan-model').value"), dsh.native_model);
  assert.equal(scans, 0);
  await modelClick('[data-provider=deepseek_harness]');
  await modelClick('.mc-catalog li:last-child .mc-assign');
  await wait(() => js("!!document.querySelector(':popover-open [data-menu-item]')"), "assign model to stage");
  await modelClick(':popover-open [data-menu-item]');
  await wait(() => js("document.querySelector('#mc-plan-model')?.value==='deepseek-official/extra'"), "pending selection");
  await modelClick('.mc-footer form button');
  await wait(() => js("!document.querySelector('.model-center')"), "discard changes");
  await modelClick('.draft-stage');
  await wait(() => js("document.querySelector('#mc-plan-model')?.value==='deepseek-official/fixture'"), "draft unchanged");
  await js(`{const s=document.querySelector('#mc-plan-model');s.value='__custom__';s.dispatchEvent(new Event('change',{bubbles:true}))}`);
  assert.equal(await js("document.querySelector('.mc-footer .btn-primary-pill').disabled"), true);
  await closeModels();
  await modelClick('.model-center-trigger');
  await modelClick('.mc-rescan');
  await wait(() => js("document.querySelector('.mc-detail')?.innerText.includes('fixture-v2')"), "updated CLI status");
  assert.equal(scans, 1);
  await closeModels();
  await js("document.querySelector('.gate-disclosure > summary').click()");
  assert.equal(await js("document.querySelector('.gate-toolbar input').checked"), false);
  assert.equal(await js("Array.from(document.querySelectorAll('.field-error-text[hidden]')).some(e => e.checkVisibility())"), false);
  assert.equal(await js("document.documentElement.scrollHeight"), await js("window.innerHeight"));
  assert.equal(await js("document.querySelector('.gate-body [role=status]')"), null);
  await js("document.querySelector('.project-notes summary').click()");
  await wait(() => js("!!document.querySelector('.project-notes textarea:enabled')"), "load notes");
  await js(`{
    const t = document.querySelector('.project-notes textarea');
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(t, '只用中文');
    t.dispatchEvent(new Event('input', { bubbles: true }));
  }`);
  await js("document.querySelector('.project-notes button').click()");
  await wait(() => notes.preferences === "只用中文", "save project notes");
  await js("document.querySelector('.project-notes summary').click()");
  await js(`(async () => {
    const dt = new DataTransfer(), canvas = document.createElement('canvas');
    const blob = await new Promise(resolve => canvas.toBlob(resolve));
    dt.items.add(new File([blob], '截图.png', {type:'image/png'}));
    document.querySelector('.goal-textarea').dispatchEvent(new ClipboardEvent('paste',
      {clipboardData:dt, bubbles:true, cancelable:true}));
  })()`);
  await wait(() => js("!!document.querySelector('.wish-files img')?.naturalWidth"), "paste screenshot");
  await js(`{
    const dt = new DataTransfer();
    dt.items.add(new File(['中文内容'], '说明.txt', {type:'text/plain'}));
    document.querySelector('.goal-textarea').dispatchEvent(new DragEvent('drop',
      {dataTransfer:dt, bubbles:true, cancelable:true}));
  }`);
  await wait(() => js("document.querySelectorAll('.wish-files button').length === 2"), "drop text file");
  await fillGoal();
  const launch = () => js("document.querySelector('.goal-composer .btn-primary-pill').click()");
  await modelClick('.model-center-trigger');
  await modelClick('.mc-rescan');
  await wait(() => js("document.querySelector('.mc-rescan').disabled"), "manual scan isolated");
  await closeModels();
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
  assert.equal(attached[0].mime, "image/jpeg");
  assert.equal(Buffer.from(attached[1].data, "base64").toString(), "中文内容");
  await openDraft();
  assert.equal(await js("document.querySelector('.goal-textarea').value"), "");
  assert.equal(await js("document.querySelectorAll('.wish-files button').length"), 0);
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
  const rework = "再修一次";
  const switchVersion = index => js(`{
    const select = document.querySelector('[aria-label=切换候选版本]');
    select.selectedIndex = ${index};
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }`);
  await wait(() => panelHas("fix cand_new"), "latest version selected automatically");
  await switchVersion(0);
  await wait(() => panelHas("fix cand_exact"), "older candidate feedback");
  assert.equal(await panelHas(rework), false);
  assert.equal(await js("!!document.querySelector('.wf-candidate-detail .acceptance-checklist')"), false);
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
  const hasFolder = () => js("document.body.innerText.includes('打开工作目录')");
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
  Object.assign(run.nodes.at(-1), { error_code: "REVIEW_UNVERIFIED", error_message: "关键要求仍未核实" });
  detail.summary.pause_reason = "REVIEW_UNVERIFIED";
  pushDetail();
  await wait(() => js("document.querySelector('.wf-run-inspector')?.innerText.includes('重新审阅并补证')"), "missing evidence");
  assert.equal(checkpoints.length, 3);
  await js("[...document.querySelectorAll('.wf-run-inspector button')].find(b=>b.innerText==='重新审阅并补证').click()");
  await wait(() => checkpoints.length === 4, "recheck only the current candidate");
  assert.deepEqual(checkpoints[3], checkpoints[2]);
  current.reviews = [receipt(current)];
  current.acceptance = [{ id: "theme", requirement: "刷新后保留主题", status: "failed", source: "review",
    evidence: "刷新后恢复浅色", verification: "切换主题后刷新页面" }];
  Object.assign(run.nodes.at(-1), { error_code: "REVIEW_NEEDS_HUMAN", error_message: "需要修改" });
  pushDetail();
  await openTab("candidates");
  await wait(() => js("!!document.querySelector('.wf-candidate-detail .evidence-repair button')"), "repair current criterion");
  await js("document.querySelector('.wf-candidate-detail .acceptance-checklist summary').click()");
  assert.equal(checkpoints.length, 4);
  await js("document.querySelector('.wf-candidate-detail .evidence-repair button').click()");
  await wait(() => checkpoints.length === 5, "repair just the chosen item");
  assert.equal(checkpoints[4].action, "rework");
  assert.equal(checkpoints[4].node_id, "review");
  assert.match(checkpoints[4].comment, /刷新后保留主题/);
  delete current.acceptance;
  await openTab("node");
  run.nodes.at(-1).status = "completed";
  run.status = detail.summary.status = "completed";
  run.target_branch = "main";
  detail.summary.pause_reason = "";
  const deliveryHas = text => js("document.querySelector('.delivery-summary')?.innerText.includes(" + JSON.stringify(text) + ")");
  Object.assign(current, { status: "ready_to_merge", ready_to_merge: true,
    reviews: [{ ...receipt(current), verdict: "approved" }] });
  pushDetail();
  await wait(() => deliveryHas("等待确认合并到 main"), "completed does not mean merged");
  assert.equal(await hasFolder(), false);
  current.has_inflight_merge = true;
  pushDetail();
  await wait(() => deliveryHas("合并结果待核对"), "inflight before ready");
  assert.equal(await js("!!document.querySelector('.delivery-actions')"), false);
  Object.assign(current, { status: "merged", ready_to_merge: false, has_inflight_merge: false, merge_authorizations: [{
    status: "merged", candidate_id: current.candidate_id, reviewed_candidate_sha: current.candidate_head_sha,
    merged_commit_sha: "b".repeat(40), worktree_sync_status: "needs_human_sync",
  }] });
  pushDetail();
  await wait(hasFolder, "open workspace in overview");
  assert.ok(await deliveryHas("已合并到 main"));
  assert.ok(await deliveryHas("合并提交 bbbbbbbb"));
  assert.ok(await deliveryHas("工作目录需要手动同步"));
  const beforeDiff = diffOffsets.length;
  await js("document.querySelector('.delivery-actions button:last-child').click()");
  await wait(() => js("document.querySelector('.wf-code-details')?.open && document.querySelector('.wf-diff-box')?.innerText.includes('first')"), "inspect delivery diff");
  assert.equal(diffOffsets.length, beforeDiff + 1);
  assert.equal(await js("document.querySelector('[aria-label=切换候选版本]').value"), current.candidate_id);
  await wait(() => panelHas("代码变更"), "merged candidate");
  assert.equal(await js("!!document.querySelector('.wf-test-details, .wf-review-details')"), false);
  await js("[...document.querySelectorAll('.wf-run-actions button')].find(b=>b.innerText.includes('打开工作目录')).click()");
  await wait(() => opened.length === 1, "open bound project directory");
  assert.deepEqual(opened, [scratch]);

  // The finished page must expose the preview and both actions without opening a candidate tab.
  const webActions = [];
  let refreshedScreenshot = false;
  ipcMain.handle("nice:web-result", (_, handle, id, action) => {
    webActions.push([handle, id, action]);
    if (action === "image") {
      if (id === "missing_b") return { ok: false };
      const width = id === "cand_variant_b" ? 6 : refreshedScreenshot && id === current.candidate_id ? 5 : 4;
      return { ok: true, image: require("electron").nativeImage
        .createFromBitmap(Buffer.alloc(width * 16, 255), { width, height: 4 }).toJPEG(80).toString("base64") };
    }
    return { ok: true };
  });
  current.acceptance = [
    { id: "speed", requirement: "速度随滑块改变", status: "passed", source: "web",
      evidence: "低速和高速帧推进量不同。\n低速 1，高速 4。", verification: "分别拖到低速和高速，观察固定时长。" },
    { id: "appearance", requirement: "保留头盔外观", status: "unverified", source: "review",
      evidence: "代码中保留了头盔，但外观需人工核对。", verification: "看截图里的主体。" },
    { id: "theme", requirement: "主题可切换", status: "failed", source: "web",
      evidence: "切换前后背景色相同。", verification: "点击主题按钮。" },
  ];
  current.web = { status: "failed", method: "loopback", entry: "index.html", errors: ["主题实测 · 背景没有变化"], screenshot: true,
    image_sha256: "1".repeat(64), verified: ["两帧有变化"], unverified: ["头盔"], interactions: [
      { kind: "speed", label: "动画调速", status: "passed", action: "将滑块从最低拖到最高",
        before: "每秒前进 1 格", after: "每秒前进 4 格", detail: "推进量增大" },
      { kind: "theme", label: "主题实测", status: "failed", action: "点击主题切换",
        before: "白色", after: "白色", detail: "背景没有变化" },
    ] };
  await switchVersion(0);
  await openTab("node");
  pushDetail();
  await wait(() => js("document.querySelector('.web-result img')?.naturalWidth === 4"), "finished web preview");
  let billRequests = 0;
  ipcMain.handle("nice:project-bill", (_, handle) => {
    assert.equal(handle, summary.mission_handle);
    billRequests++;
    const row = { calls: 1, measured: 1, estimated: 0, measured_tokens: 500, estimated_tokens: null,
      timed: 1, duration_s: 3 };
    return { ok: true, bill: { mission_id: run.mission_id, current: row,
      lineage: {...row, tasks: 2, covered: 1}, project: {...row, tasks: 3, covered: 2,
        measured_tokens: 15480, estimated_tokens: 2030, calls: 3, estimated: 1},
      providers: [{...row, provider: "codex"}], planning_calls: 0 } };
  });
  assert.equal(billRequests, 0);
  await js("document.querySelector('.run-bill > summary').click()");
  await wait(() => js("document.querySelector('.project-bill')?.innerText.includes('15,480')"), "project ledger");
  assert.match(await js("document.querySelector('.project-bill').innerText"), /2,030[\s\S]*1 次用量未知/);
  await js("document.querySelector('.project-bill button').click()");
  await wait(() => billRequests === 2, "refresh ledger");
  await js("document.querySelector('.run-bill > summary').click()");
  assert.match(await js("document.querySelector('.web-result').innerText"), /两帧有变化[\s\S]*未验证[\s\S]*头盔/);
  const checklist = () => js("document.querySelector('.acceptance-checklist')?.innerText");
  assert.match(await checklist(), /版本 2 · dddddddd/);
  assert.match(await checklist(), /通过 1\s+未通过 1\s+待验证 1/);
  assert.match(await checklist(), /保留头盔外观\s+模型审阅\s+待验证/);
  await js("document.querySelector('.acceptance-checklist summary').click()");
  assert.match(await checklist(), /浏览器实测[^]*低速 1，高速 4。[^]*分别拖到低速和高速/);
  const interactions = () => js("document.querySelector('.web-interaction-evidence')?.innerText");
  await js("document.querySelector('.web-interaction-evidence summary').click()");
  assert.match(await interactions(), /将滑块从最低拖到最高[^]*每秒前进 1 格[^]*每秒前进 4 格[^]*推进量增大/);
  assert.match(await interactions(), /主题实测\s+未通过/);
  assert.doesNotMatch(await js("document.querySelector('.web-result').innerText"), /主题实测 · 背景没有变化/);
  const openShot = async index => {
    await js("document.querySelectorAll('.web-thumbnail')[" + index + "].focus(); document.activeElement.click()");
    await wait(() => js("!!document.querySelector('.screenshot-dialog[open] img')"), "open screenshot");
  };
  const closeShot = async () => {
    await js("document.querySelector('.screenshot-dialog[open] [aria-label=关闭截图]').click()");
    await wait(() => js("!document.querySelector('.screenshot-dialog[open]')"), "close screenshot");
  };
  await openShot(0);
  assert.equal(await js("!!document.querySelector('.screenshot-switch')"), false);
  await js("document.querySelector('.screenshot-stage img').click()");
  await wait(() => js("document.querySelector('.screenshot-stage').dataset.zoom === 'true'"), "zoom in");
  await closeShot();
  assert.ok(await js("document.activeElement.matches('.web-thumbnail')"));
  for (const label of ["运行作品", "打开目录"]) {
    await js(`[...document.querySelectorAll('.web-result button')].find(b=>b.innerText.includes('${label}')).click()`);
    await wait(() => js("!!document.querySelector('.web-result button:enabled')"), label);
  }
  assert.deepEqual(webActions, ["image", "open", "folder"].map(action => [summary.mission_handle, current.candidate_id, action]));
  refreshedScreenshot = true;
  current.web.image_sha256 = "2".repeat(64);
  pushDetail();
  await wait(() => js("document.querySelector('.web-result img')?.naturalWidth === 5"), "same candidate with refreshed screenshot");
  await openTab("candidates");
  await switchVersion(1);
  await wait(() => panelHas("动画调速"), "current web evidence in candidate panel");
  await switchVersion(0);
  await wait(() => js("document.querySelector('[aria-label=切换候选版本]')?.value === 'cand_exact'"), "legacy history without receipt");
  assert.equal(await js("!!document.querySelector('.wf-candidate-detail .acceptance-checklist')"), false);
  assert.equal(await panelHas("动画调速"), false);
  assert.equal(await js("!!document.querySelector('.web-thumbnail')"), false);
  await openTab("node");
  current.acceptance = [
    {id:"speed", requirement:"保留调速", status:"failed", previous_status:"passed", policy:"keep", regression:true,
      source:"review", evidence:"滑块失效", verification:"比较速度"},
    {id:"legacy", requirement:"旧标题", status:"unverified", policy:"retired", source:"user"},
  ];
  pushDetail();
  await wait(() => js("!!document.querySelector('.iteration-regression')"), "regression warning");
  assert.match(await checklist(), /未通过 1\s+待验证 0/);
  assert.match(await checklist(), /已废弃 · 1 项/);
  const wishes = [];
  const previewCalls = [];
  ipcMain.handle("nice:preview-iteration", (_, handle, generation, request, input) => {
    previewCalls.push(input);
    return { ok: true, preview: { target_branch: "main", target_sha: "1".repeat(40), source: input.source,
      token: "e".repeat(64), recommended: "feature", reason: "先规划，再实现与独立审阅。",
      options: [{id:"feature",label:"常规改动",description:"测试后独立审阅",calls:3,delivery_mode:"confirm"},
        {id:"deep",label:"完整四阶段",description:"包含方案审阅",calls:4,delivery_mode:"confirm"}],
      requirements: [{id:"acceptance-speed",requirement:"支持调速",previous_status:"passed",
        policy:input.policies["acceptance-speed"] || "keep"}] } };
  });
  ipcMain.handle("nice:submit-wish", (_, ...args) => {
    wishes.push(args);
    return { ok: false, error: { message: "回显测试" } };
  });
  async function sendWish(label) {
    await wait(() => js("document.querySelector('.wish-form button')?.innerText === '" + label + "'"), label);
    await js("(() => {const input = document.querySelector('.wish-form input');" +
      "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'增加夜景');" +
      "input.dispatchEvent(new Event('input',{bubbles:true}));})()");
    await wait(() => js("!!document.querySelector('.wish-form button[type=submit]:enabled')"), "submit enabled");
    await js("document.querySelector('.wish-form button').click()");
    await wait(() => js("document.querySelector('.wish-form')?.innerText.includes('回显测试')"), "wish submitted");
  }
  await sendWish("继续许愿");
  assert.equal(wishes[0][4].route, "auto");
  assert.equal(wishes[0][4].source, null);
  assert.equal(wishes[0][4].token, "e".repeat(64));
  run.status = detail.summary.status = "running";
  run.change_targets = ["write"];
  run.requirements = [{ seq: 1, node_id: "write", attempt_no: 4, request: "保留速度" }];
  pushDetail();
  await sendWish("追加要求");
  assert.deepEqual(wishes.map(args => args.slice(0,4)), [[summary.mission_handle, 1, "增加夜景", null], [summary.mission_handle, 1, "增加夜景", "write"]]);
  assert.equal(wishes[1].length, 4);
  assert.ok(await js("document.body.innerText.includes('保留速度')"));
  const { missionNotice } = require("../dist-electron/electron/missionNotice");
  assert.equal(missionNotice(detail), null);
  run.status = summary.status = "completed";
  run.candidates = [];
  assert.equal(missionNotice(detail).key, "completed");
  const prevGraph = run.snapshot;
  run.snapshot = { format_version: 2, nodes: [spec], edges: [] };
  run.nodes = [{ ...write, status: "completed", output_text: "最终**答复**", output_truncated: false }];
  pushDetail();
  await wait(() => js("document.querySelector('.delivery-answer strong')?.textContent === '答复'"), "render answer without candidates");
  assert.equal(await js("!!document.querySelector('.delivery-actions')"), false);
  const plan = { ...spec, node_id: "plan", kind: "plan", title: "计划", execution_mode: undefined };
  run.snapshot = { format_version: 2, nodes: [plan], edges: [] };
  run.nodes = [
    { ...run.nodes[0], ...plan, attempt_no: 1, output_json: { acceptance_criteria: ["已被替换的旧要求"] } },
    { ...run.nodes[0], ...plan, attempt_no: 2, output_json: { acceptance_criteria: ["保留键盘操作", "保留键盘操作", 42] } },
  ];
  pushDetail();
  await wait(async () => (await checklist())?.includes("保留键盘操作"), "plan criteria before a candidate exists");
  assert.match(await checklist(), /待验证 1\s+保留键盘操作\s+任务计划\s+待验证/);
  assert.doesNotMatch(await checklist(), /已被替换|42/);
  run.snapshot = prevGraph;
  run.status = summary.status = "queued";
  run.dependency = { mission_id: "parent", title: "上一项", status: "running" };
  assert.equal(missionNotice(detail), null);
  run.dependency.status = "failed";
  assert.equal(missionNotice(detail).key, "blocked:parent");
  pushDetail();
  await wait(() => js("document.body.innerText.includes('从当前版本继续')"), "queue decision");
  // Use the real template and require an explicit selection before showing a merge action.
  const { createWorkflowFromTemplate } = require("../dist-electron/src/shared/workflowGraph");
  run.snapshot = createWorkflowFromTemplate("competition", DEFAULT_BUILT_IN_PRESET.stage_models);
  run.status = summary.status = "completed";
  delete run.dependency;
  run.nodes = run.snapshot.nodes.map(n => ({ ...n, id: n.node_id, mission_id: summary.mission_id,
    attempt_no: 1, status: "completed", output_text: "", output_json: {}, input_sources: [] }));
  run.candidates = ["variant_a", "variant_b"].map(id => ({ ...current, node_id: id, candidate_id: "cand_" + id,
    ready_to_merge: true, status: "ready_to_merge", reviews: [{ ...receipt(current), verdict: "approved" }],
    acceptance: [{ ...current.acceptance[0], requirement: `${id} 调速` }],
    web: { ...current.web, interactions: [{ ...current.web.interactions[0], label: `${id} 实测` }] } }));
  pushDetail();
  await wait(() => js("document.querySelectorAll('.variant-card img').length === 2"), "both variant previews");
  assert.deepEqual(webActions.slice(-2).map(row => row[1]).sort(), ["cand_variant_a", "cand_variant_b"]);
  assert.deepEqual(await js("[...document.querySelectorAll('.variant-card .evidence-label')].map(e => e.textContent)"),
    ["variant_a 实测", "variant_a 调速", "variant_b 实测", "variant_b 调速"]);
  // Browsing both screenshots must not select a candidate, fetch again, or run either version.
  const beforeGallery = webActions.length;
  await openShot(1);
  const shotWidth = width => js("document.querySelector('.screenshot-stage img')?.naturalWidth === " + width);
  await wait(() => shotWidth(6), "preview B");
  await js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowLeft', bubbles:true}))");
  await wait(() => shotWidth(4), "preview A");
  await js("document.querySelectorAll('.screenshot-switch button')[1].click()");
  await wait(() => shotWidth(6), "back to B");
  await closeShot();
  // Reopen the same thumbnail before the native dialog's queued close event arrives.
  await openShot(1);
  await wait(() => shotWidth(6), "reopen B");
  await js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}))");
  await wait(() => js("!document.querySelector('.screenshot-dialog[open]')"), "escape screenshot");
  assert.equal(webActions.length, beforeGallery);
  assert.equal(await js("!!document.querySelector('.variant-card[data-selected=true], .wf-candidate-detail')"), false);
  await js("document.querySelector('.version-history summary').click()");
  assert.equal(await js("document.querySelectorAll('.version-link').length"), 2);
  await js("document.querySelectorAll('.variant-card > button:not([aria-pressed])')[1].click()");
  await wait(() => js("document.querySelector('[aria-label=续改起点]')?.value==='cand_variant_b'"), "continue from B");
  await js("(() => {const input = document.querySelector('.wish-form input');" +
    "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'增加夜景');" +
    "input.dispatchEvent(new Event('input',{bubbles:true}));})()");
  await wait(() => js("document.querySelector('.iteration-plan')?.innerText.includes('预计 3 次')"), "preview route");
  await js("document.querySelector('.iteration-requirements summary').click()");
  await js("(() => {const s=document.querySelector('.iteration-requirements select');s.value='flexible';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await wait(() => js("!!document.querySelector('.iteration-plan') && document.querySelector('.iteration-requirements select').value==='flexible'"), "retention");
  await js("(() => {const s=document.querySelector('[aria-label=续改流程]');s.value='deep';s.dispatchEvent(new Event('change',{bubbles:true}));})()");
  await wait(() => js("document.querySelector('.iteration-plan')?.innerText.includes('预计 4 次')"), "override route");
  assert.equal(wishes.length, 2);
  await js("document.querySelector('.wish-form button[type=submit]').click()");
  await wait(() => wishes.length === 3, "launch iteration");
  assert.equal(wishes[2][4].source.candidate_id, "cand_variant_b");
  assert.equal(wishes[2][4].policies["acceptance-speed"], "flexible");
  assert.equal(wishes[2][4].route, "deep");
  assert.equal(previewCalls.at(-1).source.candidate_id, "cand_variant_b");
  assert.equal(await js("!!document.querySelector('.variant-card[data-selected=true]')"), false);
  await js("document.querySelectorAll('.variant-card > button[aria-pressed]')[1].click()");
  await wait(() => panelHas("确认合并方案 B"), "select B");
  assert.ok(await panelHas("variant_b 调速"));
  assert.ok(await panelHas("variant_b 实测"));
  assert.equal(await panelHas("variant_a 实测"), false);
  await js("document.querySelectorAll('.variant-card > button[aria-pressed]')[0].click()");
  await wait(() => panelHas("确认合并方案 A"), "switch to A");
  // A retry may restart version numbering. Inspecting B must not change the recorded winner.
  Object.assign(run.candidates[0], { status: "merged", ready_to_merge: false });
  Object.assign(run.candidates[1], { status: "superseded", ready_to_merge: false });
  run.candidates.push({ ...run.candidates[1], candidate_id: "old_b", attempt_no: 1, version_no: 99,
    candidate_head_sha: "f".repeat(40) });
  pushDetail();
  await wait(() => js("document.body.innerText.includes('查看方案 B')"), "merged variants");
  assert.equal(await js("document.querySelectorAll('.variant-card > p > code')[1].textContent"), "dddddddd");
  await js("document.querySelectorAll('.variant-card > button[aria-pressed]')[1].click()");
  await wait(() => js("document.querySelectorAll('.variant-card > button[aria-pressed]')[1].getAttribute('aria-pressed') === 'true'"), "inspect B");
  assert.equal(await js("document.querySelector('.variant-card[data-selected=true] h3').innerText"), "方案 B · 未选用");
  assert.equal(await js("document.querySelector('.variant-card h3').innerText"), "方案 A · 已合并");
  assert.equal(await panelHas("确认合并"), false);
  await openTab("node");
  await wait(() => deliveryHas("方案 A 已合并到 main"), "winner independent from inspected B");
  // Drop the previous screenshot immediately when the active revision changes.
  await openShot(1);
  run.candidates[1] = { ...run.candidates[1], candidate_id: "missing_b", candidate_head_sha: "e".repeat(40) };
  pushDetail();
  await wait(() => js("document.body.innerText.includes('截图不可用')"), "missing screenshot");
  assert.equal(await js("document.querySelectorAll('.web-thumbnail').length"), 1);
  assert.equal(await js("!!document.querySelector('.screenshot-dialog[open]')"), false);
  await openShot(0);
  assert.equal(await js("!!document.querySelector('.screenshot-switch')"), false);
  await closeShot();

  // Follow live work without replacing a pinned inspection or counting an old attempt twice.
  run.status = summary.status = "running";
  run.snapshot = { format_version: 2, nodes: [spec, second], edges: [] };
  run.candidates = [];
  run.requirements = [];
  run.change_targets = [];
  const approvalsBeforeInspection = checkpoints.length;
  const active = { ...write, status: "running", output_truncated: false, candidate_id: null, id: "live",
    started_at: "2026-01-01T10:01:00Z", ended_at: null, attempt_no: 2 };
  run.nodes = [active, { ...active, ...second, id: "parallel" }, write,
    { ...write, id: "obsolete", node_id: "removed", output_truncated: false }];
  pushDetail();
  await openTab("node");
  await wait(() => js("document.querySelector('.run-parallel')?.textContent.includes('2')"), "parallel progress");
  assert.equal(await js("document.querySelector('.wf-run-meta progress').value"), 0);
  const selectedStep = () => js("document.querySelector('.run-step[aria-pressed=true]')?.dataset.workflowNodeId");
  await js("document.querySelector('.run-step[data-workflow-node-id=write]').click()");
  Object.assign(active, { status: "completed", ended_at: "2026-01-01T10:02:03Z" });
  pushDetail();
  await wait(() => js("document.querySelector('.wf-run-meta progress').value === 1"), "count latest attempt");
  assert.equal(await selectedStep(), "write");
  assert.equal(await js("document.querySelector('.run-step .run-duration').innerText"), "01:03");
  await js("document.querySelector('.run-map-toggle').click()");
  await wait(() => js("!!document.querySelector('.wf-run-canvas-wrap [data-workflow-node-id=write]')"), "show dependencies");
  await js("document.querySelector('.run-map-toggle').click()");
  await wait(async () => (await selectedStep()) === "write", "keep pinned node");
  await js("document.querySelector('.run-follow').click()");
  await wait(async () => (await selectedStep()) === "second", "resume following");
  await wait(() => js("!!document.querySelector('.wf-speech-row[data-node=write]')"), "show all speech");
  await js("document.querySelector('.speech-filter').click()");
  await wait(() => js("document.querySelector('.wf-run-events').innerText.includes('此节点暂无发言')"), "filter speech");
  Object.assign(active, { status: "awaiting_human" });
  pushDetail();
  await wait(async () => (await selectedStep()) === "write", "prioritize pending decision");
  await wait(() => js("!!document.querySelector('.wf-speech-row[data-node=write]')"), "follow selected speaker");
  assert.equal(checkpoints.length, approvalsBeforeInspection, "selecting a paused node must not approve it");

  // Copy only rendered prose. Stub clipboard writes inside the isolated smoke renderer.
  await js(`Object.defineProperty(navigator, "clipboard", {configurable: true,
    value: {writeText: async text => {window.copiedSpeech = text;}}}); true`);
  await wait(() => js("!!document.querySelector('.speech-expand[aria-expanded=false]')"), "long turn folded");
  await js("document.querySelector('.speech-copy').click()");
  await wait(() => js("window.copiedSpeech?.includes('测试通过')"), "copy folded tail");
  assert.equal(await js("/hidden-protocol-field|file:|example.invalid|\\*\\*/.test(window.copiedSpeech)"), false);
  await js("document.querySelector('.speech-expand').click()");
  await wait(() => js("!!document.querySelector('.speech-expand[aria-expanded=true]')"), "expand turn");
  await js("navigator.clipboard.writeText = async () => {throw Error('denied')}; document.querySelector('.speech-copy').click()");
  await wait(() => js("document.querySelector('.speech-copy').innerText.includes('复制失败')"), "copy denial");
  await js("document.querySelector('.speech-filter').click()");

  // Interleave two attempts and verify that following jumps to the turn receiving text, even above the tail.
  const appendSpeech = (node, text) => {
    speech.push({ node_id: node, native_model: "fixture", attempt_no: 2,
      ts: new Date().toISOString(), seq: String(speech.length + 1), text });
    run.updated_at = new Date(1767200000000 + speech.length * 1000).toISOString();
    pushDetail();
  };
  Object.assign(active, { status: "running", ended_at: null, native_model: "fixture" });
  run.nodes[1].native_model = "fixture";
  await openTab("events");
  appendSpeech("write", "第二轮写入");
  appendSpeech("second", "并行记录。\n\n".repeat(36));
  await wait(() => js("document.querySelectorAll('.speech-live').length === 2"), "two running speakers");
  const showingLatest = () => js(`(() => {
    const rail = document.querySelector('.wf-run-events');
    const turn = rail.querySelector('[data-latest=true]');
    const end = turn.offsetTop + turn.offsetHeight - rail.scrollTop;
    return end > 0 && end <= rail.clientHeight + 1;
  })()`);
  await wait(showingLatest, "follow second speaker");
  appendSpeech("write", "，补充检查。");
  await wait(() => js("document.querySelector('[data-latest=true] .wf-speech-text')?.innerText.includes('补充检查')"), "update earlier turn");
  await wait(showingLatest, "follow earlier turn");
  assert.equal(await js("!!document.querySelector('.activity-head button')"), false);
  await js("document.querySelector('.wf-run-events').scrollTop = 100");
  await wait(() => js("!!document.querySelector('.activity-head button')"), "read history");
  appendSpeech("second", "新增记录");
  await wait(() => js("document.querySelector('.activity-head button')?.innerText.includes('有新发言')"), "update notice");
  assert.equal(await js("document.querySelector('.wf-run-events').scrollTop"), 100);
  await js("document.querySelector('.activity-head button').click()");
  await wait(showingLatest, "return to current speaker");
  await js(`{ const select = document.querySelector('.speech-speakers'); select.value = 'write';
    select.dispatchEvent(new Event('change',{bubbles:true})); }`);
  await wait(() => js("document.querySelectorAll('.wf-speech-row').length === 2"), "filter preserves retries");
  assert.equal(await js("document.querySelectorAll('.speech-live').length"), 1);
  assert.equal(await js("!!document.querySelector('.speech-expand')"), false);
  // History is a view of the bound workspace. Searching and pinning never switch the task.
  const other = { ...summary, mission_id: "msn_other", mission_handle: "m_other", goal: "夜间阅读修复",
    target_branch: "book/ui", status: "paused_for_human", pause_reason: "CHECKPOINT_AWAITING_HUMAN" };
  win.webContents.send("nice:workflow-event", { type: "mission_state_changed",
    detail: { summary: other, events: [], pending_approval: null } });
  await wait(() => js("document.querySelectorAll('.history-entry').length === 2"), "history updated");
  const searchHistory = text => js(`{
    const input = document.querySelector('.history-search input');
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,${JSON.stringify(text)});
    input.dispatchEvent(new Event('input', {bubbles:true}));
  }`);
  await js("window.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true}))");
  assert.equal(await js("document.activeElement.matches('.history-search input')"), true);
  await searchHistory("夜间 book/UI");
  await wait(() => js("document.querySelectorAll('.history-entry').length===1 && !!document.querySelector('.history-return')"), "query scoped to history");
  await js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,isComposing:true}))");
  assert.equal(await js("document.activeElement.value"), "夜间 book/UI");
  await js("document.querySelector('.history-pin').click()");
  await wait(() => js("document.querySelector('.history-group').innerText==='已置顶'"), "pin history");
  const pinKey = "nice.history.pins.v1." + workspace.repo_common_dir_sha256;
  assert.deepEqual(await js("JSON.parse(localStorage.getItem(" + JSON.stringify(pinKey) + "))"), ["msn_other"]);
  await searchHistory("none-match");
  await wait(() => js("!!document.querySelector('.history-no-results')"), "empty results");
  assert.ok(await js("document.querySelector('.attention-inbox').innerText.includes('夜间阅读修复')"));
  await js("document.querySelector('.history-return').click()");
  await wait(async () => (await js("document.querySelector('.mission-list-item[aria-current=page] .mission-list-goal')?.textContent")) === summary.goal, "original selection kept");
  assert.ok(await js("document.querySelector('.mission-list-item').innerText.includes('夜间阅读修复')"));
  await js(`{ const select = document.querySelector('.history-filter select'); select.value = 'attention';
    select.dispatchEvent(new Event('change',{bubbles:true})); }`);
  await wait(() => js("document.querySelectorAll('.history-entry').length===1"), "only pending decisions");
  await js("document.querySelector('.history-search input').focus();document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}))");
  assert.ok(await js("document.activeElement.matches('.mission-list-item')"));
  await js("document.querySelector('.workspace-toggle').click()");
  await wait(() => js("!!document.querySelector('.sidebar-actions button')"), "workspace actions");
  const originalWorkspace = { ...workspace };
  Object.assign(workspace, { workspace_handle: 'w_history', repo_common_dir_sha256: 'b'.repeat(64), repo_label: 'Second' });
  await js("document.querySelector('.sidebar-actions button:last-child').click()");
  await wait(() => js("document.querySelector('.repo-name')?.innerText==='Second' && !!document.querySelector('.history-empty')"), "other workspace has no matching tasks");
  Object.assign(workspace, originalWorkspace);
  await js("document.querySelector('.workspace-toggle').click()");
  await wait(() => js("!!document.querySelector('.sidebar-actions button')"), "reopen workspace actions");
  await js("document.querySelector('.sidebar-actions button:last-child').click()");
  await wait(() => js("document.querySelector('.history-filter select')?.value==='all'"), "reset filters on workspace switch");
  win.webContents.send("nice:workflow-event", { type: "mission_state_changed",
    detail: { summary: other, events: [], pending_approval: null } });
  await wait(() => js("document.querySelector('.history-group')?.innerText==='已置顶'"), "restore repo pins");
  await js("document.querySelector('.history-pin').click()");
  await wait(() => js("!document.querySelector('.history-pin[aria-pressed=true]')"), "unpin history");
  assert.equal(await js("localStorage.getItem(" + JSON.stringify(pinKey) + ")"), null);
  // Workflow edits stay in the renderer until an explicit save.
  const savedWorkflows = [];
  ipcMain.handle("nice:save-preset", (_, req) => {
    savedWorkflows.push(req);
    return { ok: true, preset: { ...req, preset_id: "editor-copy" } };
  });
  const editorClick = selector => js(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const editorCount = (nodes, edges) => wait(() => js(`document.querySelectorAll('.wf-node').length===${nodes} &&
    document.querySelectorAll('.wf-edge-group').length===${edges}`), "editor graph " + nodes + "/" + edges);
  const editorKey = key => js(`window.dispatchEvent(new KeyboardEvent('keydown',{key:'${key}',ctrlKey:true}))`);
  await editorClick('[data-workflow-action=edit]');
  await editorCount(4, 3);
  await modelClick('.model-center-trigger');
  await wait(() => js("!!document.querySelector('.model-center:modal')"), "inspect providers from workflow");
  assert.equal(await js("!!document.querySelector('.mc-stages-link,.mc-assign')"), false);
  await closeModels();
  await editorClick('.wf-node[data-kind=plan] .is-output');
  await editorClick('.wf-node[data-kind=execute] .is-input');
  await editorCount(4, 4);
  await editorKey("z");
  await editorCount(4, 3);
  await js(`{
    const field = document.querySelector('.wf-inspector [id$=-title]');
    field.focus();
    for (const value of ["测试", "测试名称"]) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(field, value);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    field.dispatchEvent(new KeyboardEvent("keydown", { key: "z", ctrlKey: true, bubbles: true }));
  }`);
  assert.equal(await js("document.querySelector('.wf-node.is-selected .wf-node-title').textContent"), "测试名称");
  await editorClick('.wf-undo button:first-child');
  await wait(() => js("!document.querySelector('.wf-dirty')"), "one undo per typing session");
  await editorClick('.wf-neighbor');
  await wait(() => js("!!document.querySelector('.wf-inspector[data-kind=review]')"), "jump to downstream");
  await editorClick('[aria-label="删除节点"]');
  await editorCount(3, 1);
  await editorKey("z");
  await editorCount(4, 3);
  assert.equal(await js("document.querySelector('.wf-inspector [id$=-rework-target]').value"), "node_plan");
  await editorKey("y");
  await editorCount(3, 1);
  await editorClick('.wf-undo button:first-child');
  await editorCount(4, 3);
  await editorClick('[aria-label="复制节点"]');
  await editorCount(5, 3);
  assert.ok(await js("document.querySelector('.wf-node.is-selected .wf-node-title').textContent.endsWith('副本')"));
  assert.ok(await js("document.querySelector('.wf-undo button:last-child').disabled"));
  await editorClick('.wf-toggle');
  assert.equal(await js("document.querySelector('.wf-inspector').checkVisibility()"), false);
  await editorClick('.wf-toggle');
  await editorClick('.wf-editor-bar-right [aria-haspopup=menu]');
  await wait(() => js("!!document.querySelector(':popover-open [data-menu-item]')"), "templates");
  await editorClick(':popover-open [data-menu-item]');
  await editorCount(0, 0);
  await editorClick('.wf-palette-item[data-kind=execute]');
  await editorCount(1, 0);
  await editorClick('[aria-label="返回工坊"]');
  await wait(() => js("!!document.querySelector('.wf-leave-dialog:modal')"), "unsaved warning");
  await editorClick('.wf-leave-dialog [type=submit]');
  await wait(() => js("!document.querySelector('dialog:modal')"), "continue editing");
  assert.equal(savedWorkflows.length, 0);
  await editorKey("z");
  await editorCount(0, 0);
  await editorKey("z");
  await editorCount(5, 3);
  await editorKey("z");
  await editorCount(4, 3);
  assert.equal(await js("!!document.querySelector('.wf-dirty')"), false);
  await editorClick('.wf-inspector .wf-checkpoint input');
  await editorClick('.wf-editor-bar-right .btn-primary-pill');
  await wait(() => js("!document.querySelector('.wf-editor-shell')"), "workflow saved");
  assert.equal(savedWorkflows.length, 1);
  assert.equal(savedWorkflows[0].preset_id, undefined);
  assert.equal(savedWorkflows[0].workflow.nodes[1].pause_after_complete, true);
  assert.equal(savedWorkflows[0].workflow.edges.length, 3);
  await openDraft();
  await modelClick('.draft-stage');
  await wait(() => js("!!document.querySelector('#mc-plan-model:enabled')"), "saved workflow models");
  await js(`{
    for (const id of ["plan", "plan_review"]) {
      const s = document.querySelector('#mc-'+id+'-model');
      s.value = "__custom__"; s.dispatchEvent(new Event("change", {bubbles:true}));
    }
  }`);
  await wait(() => js("document.querySelectorAll('.mc-custom').length===2"), "two custom stages");
  await js(`document.querySelectorAll('.mc-custom').forEach((input, i) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'local/demo-'+i);
    input.dispatchEvent(new Event("input", {bubbles:true}));
  })`);
  await modelClick('.mc-footer .btn-primary-pill');
  await wait(() => js("!document.querySelector('.model-center')"), "apply to current draft");
  assert.deepEqual(await js("[...document.querySelectorAll('.draft-stage small')].slice(0,2).map(s => s.textContent)"),
    ["local/demo-0", "local/demo-1"]);
  assert.equal(savedWorkflows.length, 1);
  win.destroy();
}

app.whenReady().then(check).then(() => { console.log("L2_GATES_SMOKE_PASS"); app.exit(0); })
  .catch(e => { console.error(e); app.exit(1); });
app.once("quit", () => { try { fs.rmSync(scratch, { recursive: true, force: true }); } catch {} });
