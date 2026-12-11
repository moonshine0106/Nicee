import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  APP_ORIGIN,
  isTrustedNavigationUrl,
  PRODUCTION_CSP,
  resolveSafeDistFile,
  validateIpcSender,
} from "../electron/security";
import { resolveTrustedPythonExecutable } from "../electron/workflowClient";
import { compareDecimalSeq } from "../src/shared/types";

const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");

test("resolveSafeDistFile confines nice-app:// paths strictly inside distRoot and enforces safe types", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "nice_dist_sec_"));
  try {
    fs.mkdirSync(path.join(tmp, "assets"), { recursive: true });
    fs.writeFileSync(path.join(tmp, "index.html"), "<html></html>", "utf8");
    fs.writeFileSync(path.join(tmp, "assets", "app.js"), "console.log(1);", "utf8");
    fs.writeFileSync(path.join(tmp, "assets", "bad.exe"), "MZ", "utf8");

    const okIndex = resolveSafeDistFile(tmp, "nice-app://app/");
    assert.equal(okIndex.ok, true);
    if (okIndex.ok) {
      assert.equal(okIndex.mimeType, "text/html; charset=utf-8");
    }

    const okJs = resolveSafeDistFile(tmp, "nice-app://app/assets/app.js");
    assert.equal(okJs.ok, true);

    assert.equal(resolveSafeDistFile(tmp, "nice-app://app/../../etc/passwd").ok, false);
    assert.equal(resolveSafeDistFile(tmp, "nice-app://app/%2e%2e/secret.txt").ok, false);
    assert.equal(resolveSafeDistFile(tmp, "nice-app://evil/index.html").ok, false);
    assert.equal(resolveSafeDistFile(tmp, "file:///index.html").ok, false);
    assert.equal(resolveSafeDistFile(tmp, "nice-app://app/assets/bad.exe").ok, false);

    assert.match(PRODUCTION_CSP, /connect-src 'none'/);
    assert.match(PRODUCTION_CSP, /object-src 'none'/);
    assert.match(PRODUCTION_CSP, /frame-ancestors 'none'/);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("validateIpcSender and isTrustedNavigationUrl reject wrong nice-app host, subframes, foreign senders, and untrusted URLs", () => {
  assert.equal(isTrustedNavigationUrl("nice-app://app/index.html", APP_ORIGIN), true);
  // Regression for Node URL.origin returning "null" for custom protocols: wrong host MUST be rejected!
  assert.equal(isTrustedNavigationUrl("nice-app://evil/index.html", APP_ORIGIN), false);
  assert.equal(isTrustedNavigationUrl("nice-app://app:8080/index.html", APP_ORIGIN), false);

  const mainFrame = { url: `${APP_ORIGIN}index.html` };
  const subFrame = { url: "https://evil.example/frame.html" };
  const wrongHostFrame = { url: "nice-app://evil/index.html" };
  const fakeWindow = {
    isDestroyed: () => false,
    webContents: { mainFrame },
  };
  const ownerMap = new Map<unknown, typeof fakeWindow>([["win_sender", fakeWindow]]);
  const fromWC = (s: unknown) => ownerMap.get(s) ?? null;

  assert.equal(
    validateIpcSender({ sender: "win_sender", senderFrame: mainFrame }, fakeWindow, fromWC, APP_ORIGIN),
    true,
  );
  // Reject wrong host on custom scheme.
  assert.equal(
    validateIpcSender({ sender: "win_sender", senderFrame: wrongHostFrame }, fakeWindow, fromWC, APP_ORIGIN),
    false,
  );
  // Reject subframe even if sender matches mainWindow!
  assert.equal(
    validateIpcSender({ sender: "win_sender", senderFrame: subFrame }, fakeWindow, fromWC, APP_ORIGIN),
    false,
  );
  // Reject unknown webContents sender.
  assert.equal(
    validateIpcSender({ sender: "other_sender", senderFrame: mainFrame }, fakeWindow, fromWC, APP_ORIGIN),
    false,
  );
  // Reject untrusted mainFrame URL.
  assert.equal(
    validateIpcSender(
      { sender: "win_sender", senderFrame: { url: "file:///C:/evil.html" } },
      fakeWindow,
      { get: () => fakeWindow }.get,
      APP_ORIGIN,
    ),
    false,
  );
});

test("resolveTrustedPythonExecutable ignores inherited PATH hijack and requires controlled locations or explicit override", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "nice_py_hijack_"));
  const fakeDir = path.join(tmp, "evil_path");
  fs.mkdirSync(fakeDir, { recursive: true });
  const fakeExe = path.join(fakeDir, process.platform === "win32" ? "python.exe" : "python3");
  fs.writeFileSync(fakeExe, "not python", "utf8");

  const origPath = process.env.PATH;
  const origEnvPy = process.env.NICE_DESKTOP_PYTHON;
  try {
    delete process.env.NICE_DESKTOP_PYTHON;
    process.env.PATH = `${fakeDir}${path.delimiter}${origPath ?? ""}`;
    const resolved = resolveTrustedPythonExecutable(undefined, REPO_ROOT);
    assert.notEqual(path.resolve(resolved), path.resolve(fakeExe));
    assert.throws(() => resolveTrustedPythonExecutable("relative/python.exe"));
  } finally {
    process.env.PATH = origPath;
    if (origEnvPy !== undefined) process.env.NICE_DESKTOP_PYTHON = origEnvPy;
    else delete process.env.NICE_DESKTOP_PYTHON;
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("compareDecimalSeq compares >53-bit decimal sequence strings accurately", () => {
  assert.equal(compareDecimalSeq("9007199254740993", "9007199254740992"), 1);
  assert.equal(compareDecimalSeq("9007199254740992", "9007199254740993"), -1);
  assert.equal(compareDecimalSeq("100", "99"), 1);
  assert.equal(compareDecimalSeq("42", "42"), 0);
});
