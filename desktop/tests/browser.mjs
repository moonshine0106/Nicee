import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { copyFileSync, existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { build } from "vite";

const mode = process.env.NICE_TEST_HEADLESS_BROWSER;
const browser = [process.env.ProgramFiles, process.env["ProgramFiles(x86)"], process.env.LOCALAPPDATA]
  .filter(Boolean).flatMap(dir => ["Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"]
    .map(file => join(dir, file))).find(existsSync);
const skip = mode === "0" || (!browser && mode !== "1");
test("React controls with the packaged bridge and a simulated host", { skip }, async () => {
  assert.ok(browser, "Install Chrome or Edge to run the desktop interaction checks");
  const dir = mkdtempSync(join(tmpdir(), "nice-studio-test-"));
  try {
    await build({
      configFile: false, logLevel: "error", define: { "process.env.NODE_ENV": '"production"' },
      build: { outDir: dir, copyPublicDir: false, emptyOutDir: false,
        lib: { entry: "tests/studio.browser.tsx", name: "StudioTest", fileName: () => "studio.js", formats: ["iife"] } },
    });
    for (const file of ["host.js", "project.js", "bridge.js"]) copyFileSync("../ui/" + file, join(dir, file));
    const page = join(dir, "test.html");
    writeFileSync(page, `<!doctype html><meta charset="utf-8"><div id="root"></div>
      <script>window.mygo = {}</script><script src="host.js"></script><script src="project.js"></script>
      <script src="bridge.js"></script><script src="studio.js"></script>`);
    const result = execFileSync(browser, [
      "--headless=new", "--disable-gpu", "--disable-background-networking", "--disable-extensions",
      "--no-first-run", "--no-default-browser-check", "--disable-sync", "--user-data-dir=" + join(dir, "profile"),
      "--virtual-time-budget=5000", "--dump-dom", pathToFileURL(page).href,
    ], { windowsHide: true, encoding: "utf8", timeout: 30000, stdio: ["ignore", "pipe", "pipe"] });
    assert.match(result, /<body>studio-ok<\/body>/, result.slice(-800));
  } finally {
    rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
  }
});
