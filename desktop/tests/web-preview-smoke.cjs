const { app, BrowserWindow } = require("electron");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const readline = require("node:readline");
const { checkWebPreview, openWebPreview, encodeWebScreenshot } = require(path.join(
  process.env.NICE_WEB_PREVIEW_BUILD_DIR || path.join(__dirname, "../dist-electron"), "electron/webPreview.js"
));
const { checkInteractions } = require("./web-preview-interaction.cjs");

if (process.argv[4]) app.setPath("userData", process.argv[4]);
app.on("window-all-closed", () => {});
async function run() {
  const encodings = [];
  const fallback = encodeWebScreenshot({
    resize({ width }) {
      return { toJPEG(quality) {
        encodings.push([width, quality]);
        return Buffer.alloc(width > 800 ? 600001 : 600000);
      } };
    },
  });
  assert.equal(Buffer.from(fallback, "base64").length, 600000);
  assert.deepEqual(encodings, [[1000, 90], [1000, 78], [800, 75]]);
  const worker = spawn(process.argv[2], ["-X", "utf8", "-m", "tests.fakes.web_preview"], {
    cwd: path.resolve(__dirname, "../.."), windowsHide: true, stdio: ["pipe", "pipe", "inherit"],
  });
  const exited = once(worker, "exit");
  const lines = readline.createInterface({ input: worker.stdout })[Symbol.asyncIterator]();
  const read = async () => JSON.parse((await lines.next()).value);
  try {
    for (const expected of [/空白/, /主体/, /动画变化/, /ride failed/, null]) {
      const access = await read();
      assert.equal((await fetch(access.url)).status, 403);
      const result = await checkWebPreview(access);
      worker.stdin.write(JSON.stringify({ ...result, request: access.request }) + "\n");
      const report = await read();
      console.log(JSON.stringify(report));
      assert.equal(report.screenshot, true);
      assert.equal(report.status, expected ? "failed" : "passed");
      if (expected) assert.match(report.errors.join(" "), expected);
      if (report.entry === "broken.html") assert.match(report.errors.join(" "), /missing.png/);
      if (!expected) {
        const image = Buffer.from(result.image, "base64");
        assert.ok(image.length <= 600000);
        assert.equal(require("electron").nativeImage.createFromBuffer(image).getSize().width, 1000);
        assert.match(report.verified.join(" "), /滑块值可调/);
        assert.match(report.verified.join(" "), /两帧有变化/);
        assert.match(report.unverified.join(" "), /主体身份/);
        if (process.argv[3]) fs.writeFileSync(process.argv[3], Buffer.from(result.image, "base64"));
      }
      assert.equal(BrowserWindow.getAllWindows().length, 0);
    }
    const ride = await read();
    assert.equal(ride.speed, true);
    const result = await checkWebPreview(ride);
    worker.stdin.write(JSON.stringify({ ...result, request: ride.request }) + "\n");
    const speed = await read();
    assert.equal(speed.status, "passed", JSON.stringify(speed));
    assert.equal(speed.interactions[0].kind, "speed");
    assert.equal(speed.interactions[0].status, "passed", JSON.stringify(speed));
    assert.equal(speed.image_sha256, require("node:crypto").createHash("sha256").update(Buffer.from(result.image, "base64")).digest("hex"));
    console.log("RIDE_SPEED_PASS", JSON.stringify(speed.interactions[0]));
    const inherited = await read();
    assert.equal(inherited.speed, true);
    assert.equal(inherited.playback, false);
    const retest = await checkWebPreview(inherited);
    worker.stdin.write(JSON.stringify({ ...retest, request: inherited.request }) + "\n");
    const verified = await read();
    assert.equal(verified.status, "passed", JSON.stringify(verified));
    assert.ok(verified.interactions.some(item => item.kind === "speed" && item.status === "passed"));
    assert.ok(!verified.interactions.some(item => item.kind === "playback"));
    console.log("INHERITED_SPEED_PASS");
    const access = await read();
    await openWebPreview(access, () => worker.stdin.end("close\n"));
    const [win] = BrowserWindow.getAllWindows();
    assert.equal(await win.webContents.executeJavaScript("typeof require + typeof window.niceDesktop"), "undefinedundefined");
    assert.equal(await win.webContents.executeJavaScript(
      "const el=document.querySelector('input');el.value=5; el.dispatchEvent(new Event('input'));document.querySelector('output').value"
    ), "5 倍");
    win.destroy();
    assert.equal((await exited)[0], 0);
    await assert.rejects(fetch(access.url));
    await checkInteractions();
    console.log("WEB_PREVIEW_SMOKE_PASS");
  } finally {
    worker.stdin.end();
  }
}
app.whenReady().then(run).then(() => app.exit(0), error => { console.error(error); app.exit(1); });
