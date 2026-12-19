import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { resolveTrustedPythonExecutable } from "../electron/workflowClient";

const DESKTOP_ROOT = path.resolve(__dirname, "..", "..");
const REPO_ROOT = path.resolve(DESKTOP_ROOT, "..");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const electronBin = require("electron") as unknown as string;

function main(): void {
  const packagedExe = process.argv[2] ? path.resolve(process.argv[2]) : null;
  const py = resolveTrustedPythonExecutable();
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "nice_electron_smoke_"));
  const workerDb = path.join(tmp, "worker_m2.db");
  const smokeRepo = path.join(tmp, "新项目 测试");

  const testMockMission = !packagedExe && fs.existsSync(path.join(REPO_ROOT, "nice", "desktop_workflow_worker.py"));

  try {
    if (testMockMission) {
      fs.mkdirSync(smokeRepo);
      execFileSync(py, ["-m", "tests.fakes.model_speech_history", workerDb, smokeRepo], { cwd: REPO_ROOT });
    }

    const electronArgs = packagedExe ? [] : [DESKTOP_ROOT];
    if (testMockMission) {
      electronArgs.push("--smoke-unsafe-test", "--unsafe-test-db", workerDb);
    }

    const res = spawnSync(packagedExe ?? electronBin, electronArgs, {
      cwd: packagedExe ? tmp : DESKTOP_ROOT,
      encoding: "utf8",
      timeout: 45000,
      env: {
        ...process.env,
        NICE_DESKTOP_SMOKE_TEST: "1",
        NICE_DESKTOP_SMOKE_HEADLESS: "1",
        ...(testMockMission
          ? {
              NICE_DESKTOP_SMOKE_M2: "1",
              NICE_DESKTOP_SMOKE_MODEL_SPEECH: "1",
              NICE_DESKTOP_SMOKE_WORKSPACE: smokeRepo,
              NICE_DESKTOP_SMOKE_AUTO_CONFIRM: "1",
              NICE_DESKTOP_SMOKE_PRESET_DIR: tmp,
            }
          : {}),
        NICE_DESKTOP_PYTHON: packagedExe ? path.join(tmp, "missing", "python.exe") : py,
        ...(packagedExe ? { APPDATA: tmp, LOCALAPPDATA: tmp } : {}),
      },
    });

    assert.equal(res.status, 0, `Electron smoke failed: status=${res.status}\nstdout=${res.stdout}\nstderr=${res.stderr}`);
    const match = res.stdout.match(/SMOKE_RESULT:(.+)/);
    assert.ok(match, `Missing SMOKE_RESULT in stdout:\n${res.stdout}`);
    const parsed = JSON.parse(match[1]);

    assert.equal(parsed.origin, "nice-app://app");
    assert.equal(parsed.hasBridge, true);
    assert.equal(parsed.fetchBlockedByCspOrProtocol, true);
    assert.equal(parsed.iframeRejected, true);
    assert.equal(parsed.studioRendered, true);
    assert.ok(Number(parsed.presetsCount) >= 1);
    assert.equal(parsed.hasShortcutChrome, false);
    assert.equal(parsed.workbenchFillsWindow, true);
    assert.equal(parsed.workerPong, true);
    assert.equal(parsed.workerProtocol, 2);

    let m2Parsed: unknown = null;
    if (testMockMission) {
      const m2Match = res.stdout.match(/SMOKE_M2_RESULT:(.+)/);
      assert.ok(m2Match, `Missing SMOKE_M2_RESULT in stdout:\n${res.stdout}`);
      m2Parsed = JSON.parse(m2Match[1]);
      const m2Obj = m2Parsed as Record<string, unknown>;
      assert.ok(Number(m2Obj.presetsCount) >= 1);
      assert.equal(m2Obj.createAgainError, "PROJECT_FOLDER_NOT_EMPTY");
      assert.match(String(m2Obj.workspaceHandle ?? ""), /^w_/);
      assert.equal(m2Obj.speechRendered, true);
      assert.equal(m2Obj.launchOk, true);
      assert.equal(m2Obj.approvalOk, true);
      assert.equal(m2Obj.staleRejectedCode, "STALE_GENERATION");
      assert.equal(m2Obj.tamperedReceiptRejectedCode, "HASH_MISMATCH");
      assert.equal(m2Obj.mergeOk, true);
      assert.equal(m2Obj.finalStatus, "completed");
      assert.equal(fs.existsSync(path.join(smokeRepo, "mock_node_implement.txt")), true);
      const persisted = JSON.parse(fs.readFileSync(path.join(tmp, "mission-presets.json"), "utf8"));
      assert.equal(persisted.presets.find((preset: { name: string }) => preset.name === "新建预设冒烟测试")
        ?.stage_models.plan.reasoning_level, "medium");
      const git = (...args: string[]) => execFileSync("git", args, { cwd: smokeRepo, encoding: "utf8" }).trim();
      const firstCommit = git("rev-list", "--max-parents=0", "HEAD");
      assert.match(firstCommit, /^[0-9a-f]{40}$/);
      assert.equal(git("ls-tree", firstCommit), "");
      assert.equal(git("remote"), "");
    }

    if (!packagedExe) {
      const approvalSmoke = execFileSync(electronBin, [path.join(DESKTOP_ROOT, "tests", "approval-dialog-smoke.cjs")],
        { cwd: DESKTOP_ROOT, encoding: "utf8", timeout: 30000 });
      assert.match(approvalSmoke, /APPROVAL_DIALOG_SMOKE_PASS/);
      const l2Smoke = execFileSync(electronBin, [path.join(DESKTOP_ROOT, "tests", "l2-gates-smoke.cjs")],
        { cwd: DESKTOP_ROOT, encoding: "utf8", timeout: 30000 });
      assert.match(l2Smoke, /L2_GATES_SMOKE_PASS/);
      assert.match(l2Smoke, /PROVIDER_UI_SMOKE_PASS/);
      const comparisonSmoke = execFileSync(electronBin,
        [path.join(DESKTOP_ROOT, "tests", "version-comparison-smoke.cjs"), path.join(tmp, "comparison")],
        { cwd: DESKTOP_ROOT, encoding: "utf8", timeout: 30000 });
      assert.match(comparisonSmoke, /VERSION_COMPARISON_SMOKE_PASS/);
      const webSmoke = execFileSync(electronBin, [path.join(DESKTOP_ROOT, "tests", "web-preview-smoke.cjs"), py, "", tmp],
        { cwd: DESKTOP_ROOT, encoding: "utf8", timeout: 70000 });
      assert.match(webSmoke, /RIDE_SPEED_PASS/);
      assert.match(webSmoke, /INHERITED_SPEED_PASS/);
      assert.match(webSmoke, /WEB_PREVIEW_INTERACTION_PASS/);
      assert.match(webSmoke, /WEB_PREVIEW_SMOKE_PASS/);
    }
    console.log("ELECTRON_SMOKE_PASS:", JSON.stringify({ studio: parsed, m2: m2Parsed, packaged: Boolean(packagedExe) }));
  } finally {
    // Immediate unlink on Windows proves Job launcher retains no file lock!
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 });
  }
}

main();
