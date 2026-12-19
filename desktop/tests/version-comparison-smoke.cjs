// Actual renderer and preload, with all desktop actions answered by offline fixtures.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { app, BrowserWindow, ipcMain, nativeImage } = require("electron");
const { DEFAULT_BUILT_IN_PRESET } = require("../dist-electron/electron/security.js");

const profile = process.argv[2];
assert.ok(profile, "Pass an isolated temporary directory for the Electron profile");
fs.mkdirSync(profile, { recursive: true });
app.setPath("userData", profile);

const workspace = { workspace_handle: "w_compare", repo_label: "Fixture", repo_common_dir_sha256: "d".repeat(64),
  target_branch: "main", head_sha: "1".repeat(40), working_tree_clean: true, models_catalog: [],
  providers_status: [], git_isolation_ok: true, warnings: [] };
const write = { node_id: "write", title: "实现", kind: "execute", model: DEFAULT_BUILT_IN_PRESET.stage_models.implement,
  execution_mode: "modify_code", instructions: "", position: { x: 80, y: 80 } };
function criterion(id, requirement, status = "passed", policy = "keep") {
  return { id, requirement, status, policy, source: "plan", evidence: "离线验收记录", verification: "fixture" };
}
function candidate(missionId, id, hex, version, acceptance) {
  return { mission_id: missionId, candidate_id: id, node_id: "write", attempt_no: version, version_no: version,
    status: version === 1 ? "superseded" : "active", candidate_head_sha: hex.repeat(40),
    target_base_commit_sha: workspace.head_sha, worktree_start_commit_sha: workspace.head_sha,
    diff_sha256: hex.repeat(64), web: { status: "passed", screenshot: true, image_sha256: hex.repeat(64), errors: [] },
    branch_name: "candidate", files_changed: ["index.html"], protected_paths_touched: [], gates_passed: true,
    reviews: [], gates: [], merge_authorizations: [], parent_candidate_ids: [], acceptance };
}
function mission(id, goal, day, candidates, parent) {
  const created = `2026-11-${day}T00:00:00Z`;
  const summary = { mission_id: id, mission_handle: `m_${id}`, workspace_handle: workspace.workspace_handle, goal,
    owner_generation: 1, workflow_is_dag: true, status: "completed", target_branch: "main", current_stage: "implement",
    parent_mission_id: parent, created_at: created, updated_at: created };
  const run = { mission_id: id, parent_mission_id: parent, status: "completed", target_branch: "main",
    base_commit_sha: workspace.head_sha, snapshot_sha256: "b".repeat(64), candidates,
    snapshot: { format_version: 2, delivery_mode: "candidate", nodes: [write], edges: [] },
    nodes: [], created_at: created, updated_at: created };
  return { summary, workflow_run: run, events: [], pending_approval: null };
}

async function run() {
  const left = candidate("old", "old-v1", "a", 1, [criterion("keep", "空格键暂停"), criterion("day", "背景是白天"),
    criterion("retired", "显示帮助文字")]);
  const other = candidate("old", "old-v2", "b", 2, [criterion("keep", "空格键暂停")]);
  const right = candidate("current", "current-v2", "c", 2, [criterion("keep", "空格键暂停", "failed"),
    criterion("day", "背景是白天", "failed", "flexible"), criterion("night", "背景是夜晚"),
    criterion("new", "增加路灯"), criterion("retired", "显示帮助文字", "unverified", "retired")]);
  const history = mission("old", "历史候选任务", "15", [left, other]);
  const current = mission("current", "当前续改任务", "18", [right], "old");
  Object.assign(current.summary, { source_sha: left.candidate_head_sha, source_version: 1, source_node: "write" });
  const origin = { candidate_id: left.candidate_id, candidate_head_sha: left.candidate_head_sha };
  current.workflow_run.iteration = { source: { ...origin, mission_id: "old", node_id: "write", version_no: 1 },
    label: "常规改动", requirements: [], new_requirements: [{ requirement: "背景是夜晚", replaces_id: "day" }] };
  const unrelated = mission("unrelated", "同分支独立任务", "14", []);
  const branch = mission("branch", "其他分支任务", "13", []);
  branch.summary.target_branch = "other";
  const child = mission("next", "已从旧版启动的任务", "19", [], "old");

  const reads = [], images = [], fileReads = [], previews = [], submissions = [];
  const jpeg = nativeImage.createFromBitmap(Buffer.from([210, 90, 20, 255]), { width: 1, height: 1 }).toJPEG(80);
  ipcMain.handle("nice:get-app-meta", () => ({ theme: "system" }));
  ipcMain.handle("nice:list-presets", () => [DEFAULT_BUILT_IN_PRESET]);
  ipcMain.handle("nice:project-notes", () => ({ ok: true, notes: {} }));
  ipcMain.handle("nice:get-model-speech", (_, _handle, cursor) => ({ ok: true, page: { chunks: [], cursor, has_more: false } }));
  ipcMain.handle("nice:select-workspace-dialog", () => ({ workspace }));
  ipcMain.handle("nice:list-missions", () => ({ ok: true, missions: [current, history, unrelated, branch].map(item => item.summary) }));
  ipcMain.handle("nice:get-mission-detail", (_, handle) => {
    reads.push(handle);
    const mission = [current, history, unrelated].find(item => item.summary.mission_handle === handle);
    assert.ok(mission);
    return { ok: true, mission };
  });
  ipcMain.handle("nice:web-result", (_, handle, id, action, expectedHead) => {
    assert.equal(action, "image");
    images.push({ handle, id, expectedHead });
    return { ok: true, image: jpeg.toString("base64") };
  });
  ipcMain.handle("nice:version-file-changes", (_, left, right) => {
    fileReads.push([left, right]);
    return { ok: true, changes: [{ path: "添加的文件.js", status: "A" }, { path: "old.html", status: "D" },
      { path: "index.html", status: "M" }], truncated: false };
  });
  ipcMain.handle("nice:preview-iteration", (_, handle, generation, request, input) => {
    previews.push({ handle, generation, request, input });
    return { ok: true, preview: { token: "e".repeat(64), requirements: [], recommended: "fix", options: [
      { id: "fix", label: "明确修复", calls: 2, delivery_mode: "candidate" },
    ] } };
  });
  ipcMain.handle("nice:submit-wish", (_, handle, generation, request, node, choice) => {
    submissions.push({ handle, generation, request, node, choice });
    return { ok: true, mission: child };
  });

  const window = new BrowserWindow({ show: false, width: 1160, height: 820, webPreferences: {
    offscreen: true, backgroundThrottling: false, preload: path.resolve(__dirname, "../dist-electron/electron/preload.js"),
    sandbox: true, contextIsolation: true,
  } });
  const js = code => window.webContents.executeJavaScript(code);
  const click = selector => js(`document.querySelector(${JSON.stringify(selector)}).click()`);
  async function wait(code, label) {
    for (let attempt = 0; attempt < 120; attempt++) {
      if (await js(code)) return;
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    throw new Error(`${label}: ${await js("document.body.innerText.slice(-2300)")}`);
  }
  try {
    await window.loadFile(path.resolve(__dirname, "../dist/index.html"));
    await click("[data-workspace-action=create]");
    await wait("document.querySelector('.run-heading h1')?.textContent === '当前续改任务'", "current task");
    assert.deepEqual(reads, ["m_current"]);
    await click(".version-history > summary");
    await click(".version-compare-entry > button");
    await wait("document.querySelectorAll('.version-compare-shot img').length === 2", "two saved screenshots");
    await wait("document.querySelectorAll('.version-compare-files li').length === 3", "direct commit file changes");
    assert.deepEqual(reads, ["m_current", "m_old"]);
    assert.deepEqual(fileReads[0], [{ mission_handle: "m_old", ...origin },
      { mission_handle: "m_current", candidate_id: right.candidate_id, candidate_head_sha: right.candidate_head_sha }]);
    assert.deepEqual(new Set(images.filter(image => image.expectedHead).map(image => image.expectedHead)),
      new Set([left.candidate_head_sha, right.candidate_head_sha]));
    assert.match(await js("document.querySelector('.version-compare-side select').innerText"), /同分支独立任务/);
    assert.doesNotMatch(await js("document.querySelector('.version-compare-side select').innerText"), /其他分支任务/);
    assert.match(await js("document.querySelector('[aria-label=需求变化]').innerText"), /功能退化[\s\S]*修改[\s\S]*背景是夜晚[\s\S]*移除[\s\S]*新增/);
    assert.match(await js("document.querySelector('[aria-label=提交间变化的文件]').innerText"), /添加的文件\.js/);
    assert.equal(await js("getComputedStyle(document.querySelector('.version-compare-grid')).gridTemplateColumns.split(' ').length"), 2);
    assert.equal(await js("document.querySelector('.run-heading h1').textContent"), "当前续改任务");
    assert.deepEqual(previews, []);
    assert.deepEqual(submissions, []);

    const choose = (label, value) => js(`{
      const select = Array.from(document.querySelectorAll('.version-compare select'))
        .find(element => element.getAttribute('aria-label') === ${JSON.stringify(label)});
      select.value = ${JSON.stringify(value)};
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }`);
    await choose("基准版本任务", "m_unrelated");
    await wait("document.querySelector('[aria-label=基准版本候选版本]')?.disabled && " +
      "document.querySelector('.version-compare').innerText.includes('暂无候选版本')", "independent task selection");
    assert.equal(reads.at(-1), "m_unrelated");
    await choose("基准版本任务", "m_old");
    await wait("document.querySelector('[aria-label=基准版本候选版本]')?.options.length === 2", "historical choices");
    await choose("基准版本候选版本", JSON.stringify([other.candidate_id, other.candidate_head_sha]));
    await wait("document.querySelectorAll('.version-compare-files li').length === 3", "alternate version files");
    assert.equal(fileReads.at(-1)[0].candidate_id, other.candidate_id);
    await choose("基准版本候选版本", JSON.stringify([left.candidate_id, left.candidate_head_sha]));
    await wait("document.querySelectorAll('.version-compare-files li').length === 3", "original version files");
    assert.equal(fileReads.at(-1)[0].candidate_id, left.candidate_id);
    assert.equal(await js("document.querySelector('.run-heading h1').textContent"), "当前续改任务");

    await click(".version-compare-side button.btn-secondary");
    assert.equal(await js("document.querySelector('.run-heading h1').textContent"), "当前续改任务");
    assert.match(await js("document.querySelector('.iteration-form select').selectedOptions[0].textContent"), /aaaaaaaa/);
    assert.deepEqual(previews, []);
    await js(`{
      const input = document.querySelector('.iteration-form input[aria-label="修改要求"]');
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '微调旧版本');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }`);
    await wait("document.querySelector('.iteration-form button[type=submit]')?.disabled === false", "historical version preview");
    assert.deepEqual(previews, [{ handle: "m_old", generation: 1, request: "微调旧版本", input: { source: origin, policies: {} } }]);
    assert.deepEqual(submissions, []);
    await click(".iteration-form button[type=submit]");
    await wait("document.querySelector('.run-heading h1')?.textContent === '已从旧版启动的任务'", "explicit continuation");
    assert.equal(submissions.length, 1);
    assert.equal(submissions[0].handle, "m_old");
    assert.deepEqual(submissions[0].choice.source, origin);
    console.log("VERSION_COMPARISON_SMOKE_PASS");
  } finally {
    window.destroy();
  }
}

app.whenReady().then(run).then(() => app.exit(0), error => { console.error(error); app.exit(1); });
