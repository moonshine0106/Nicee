const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const os = require("node:os");
const { app, BrowserWindow, ipcMain } = require("electron");
const { WorkflowStateRegistry, executeTwoStageApprovalGate } = require("../dist-electron/electron/security");
const root = path.join(__dirname, "..");
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "nice-approval-renderer-"));
app.setPath("userData", scratch);

async function run() {
  const registry = new WorkflowStateRegistry();
  const workspace = registry.registerWorkspace(scratch, { repo_label: "fixture", repo_common_dir_sha256: "b".repeat(64),
    target_branch: "main", head_sha: "1".repeat(40), working_tree_clean: true, models_catalog: [],
    git_isolation_ok: true, warnings: [] });
  const summary = { mission_id: "msn_test", mission_handle: "m_1", workspace_handle: workspace.workspace_handle,
    goal: "offline popup regression", status: "running", current_stage: "implement", owner_generation: 1,
    pause_reason: null, target_branch: "main", created_at: "2026-01-01", updated_at: "2026-01-01" };
  const detail = approval => ({ summary, events: [], pending_approval: approval });
  const prompt = (n, command) => ({ approval_handle: "a_"+n, approval_id: "apr_"+n,
    mission_handle: summary.mission_handle, mission_id: summary.mission_id, owner_generation: 1, stage_id: "implement",
    provider: "antigravity", native_model: "fixture", operation_kind: "shell", operation_summary: command,
    operation_summary_sha256: String(n).repeat(64), command_preview: command, risk_level: "high", created_at: "2026-01-01" });
  const first = prompt(1, "Get-ChildItem -Force"), second = prompt(2, "node -v");
  let finishFirst, finishRead;
  const decisions = [];
  const native = [];
  ipcMain.handle("nice:get-app-meta", () => ({ theme: "system" }));
  ipcMain.handle("nice:list-presets", () => []);
  ipcMain.handle("nice:select-workspace-dialog", () => ({ workspace }));
  ipcMain.handle("nice:discover-models", () => ({ ok: true, discovery: { models_catalog: [], providers_status: [] } }));
  ipcMain.handle("nice:list-missions", () => ({ ok: true, missions: [registry.registerMissionSummary(summary)] }));
  ipcMain.handle("nice:get-mission-detail", async () => {
    const mission = registry.registerMissionDetail(detail(null));
    await new Promise(r => { finishRead = r; });
    return { ok: true, mission }; // older IPC reply, delivered after a newer push
  });
  ipcMain.handle("nice:resolve-approval", async (_, req) => executeTwoStageApprovalGate({
    req, registry,
    confirmNativeDialog: async p => { native.push(p.approval_id); return p.approval_id === first.approval_id; },
    dispatchToWorker: async p => {
      decisions.push([p.approval_id, p.decision]);
      if (p.approval_id === first.approval_id) await new Promise(r => { finishFirst = r; });
      registry.clearAnsweredApproval(req);
      return { ok: true };
    },
  }));
  const win = new BrowserWindow({ show: false, webPreferences: {
    preload: path.join(root, "dist-electron/electron/preload.js"), sandbox: true, contextIsolation: true } });
  win.webContents.on("console-message", (...args) => { if (args[1]?.level === "error") console.error(args[1].message); });
  const evaluate = js => win.webContents.executeJavaScript(js);
  const emit = event => win.webContents.send("nice:workflow-event", event);
  const show = p => {
    emit({ type: "mission_state_changed", detail: registry.registerMissionDetail(detail(p)) });
    emit({ type: "approval_requested", approval: registry.registerApprovalPrompt(p) });
  };
  const wait = async (fn, label) => {
    for (let n = 0; n < 160; n++) {
      if (await fn()) return;
      await new Promise(r => setTimeout(r, 25));
    }
    throw Error("Timed out: " + label + ": " + await evaluate("document.body.innerText.slice(-1000)"));
  };
  const visible = p => evaluate("document.querySelector('dialog.auth-dialog:modal')?.innerText.includes("+JSON.stringify(p.command_preview)+")");
  const click = value => evaluate("document.querySelector('dialog:modal button[value="+value+"]:enabled').click()");
  await win.loadFile(path.join(root, "dist/index.html"));
  await evaluate("document.querySelector('[data-workspace-action=create]').click()");
  await wait(() => Boolean(finishRead), "initial detail read");
  show(first);
  await wait(() => visible(first), "A visibly modal");
  finishRead();
  await evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))");
  assert.ok(await visible(first), "late bind read must not erase A");
  await click("confirm");
  await wait(() => Boolean(finishFirst), "A decision dispatched");
  show(second); // the worker gets ahead of the first desktop IPC acknowledgement
  await wait(() => visible(second), "B visibly modal with NO null snapshot between A and B");
  finishFirst();
  await wait(() => evaluate("document.activeElement.matches('dialog:modal button[value=deny]:enabled')"), "safe focus on B");
  assert.ok(await visible(second));
  await click("confirm"); // simulated native refusal: this must not authorize B or strand the dialog
  await wait(() => evaluate("!!document.querySelector('dialog:modal [role=alert]')"), "native cancellation shown");
  assert.ok(await visible(second));
  assert.deepEqual(decisions, [[first.approval_id, "approve"]]);
  await click("deny");
  await wait(() => evaluate("!document.querySelector('dialog:modal')"), "B answered explicitly");
  assert.deepEqual(native, [first.approval_id, second.approval_id]);
  assert.deepEqual(decisions, [[first.approval_id, "approve"], [second.approval_id, "deny"]]);

  await evaluate("document.querySelector('[data-workflow-action=edit]').click()");
  const third = prompt(3, "git status");
  show(third);
  await wait(() => visible(third), "approval still visible in editor");
  const unrelated = { ...third, approval_handle: "a_4", approval_id: "apr_4", mission_handle: "m_2", mission_id: "msn_2",
    command_preview: "unrelated" };
  emit({ type: "mission_state_changed", detail: { ...detail(unrelated), summary: { ...summary, mission_handle: "m_2",
    mission_id: "msn_2", workspace_handle: "w_other" } } });
  emit({ type: "approval_requested", approval: unrelated });
  // A response to this IPC occurs after the previous sends in the renderer's queue.
  await evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))");
  assert.ok(await visible(third));
  assert.equal(await visible(unrelated), false);
  assert.equal(decisions.length, 2);
  win.destroy();
}

app.whenReady().then(run).then(() => { console.log("APPROVAL_DIALOG_SMOKE_PASS"); app.exit(0); })
  .catch(err => { console.error(err); app.exit(1); });
app.once("quit", () => { try { fs.rmSync(scratch, { recursive:true, force:true }); } catch {} });
