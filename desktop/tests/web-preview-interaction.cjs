const { app, BrowserWindow } = require("electron");
const assert = require("node:assert/strict");
const http = require("node:http");
const { once } = require("node:events");
const path = require("node:path");
const { checkWebPreview } = require(path.join(
  process.env.NICE_WEB_PREVIEW_BUILD_DIR || path.join(__dirname, "../dist-electron"), "electron/webPreview.js"
));

function scene({ fixed = false, persisted = true, playing = true, opaque = false }) {
  return `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<style>
  html{background:#f4efd9;color:#163457}
  html.dark{background:#171b2c;color:#faeddb}
  body{font:16px system-ui;margin:28px} main{max-width:880px}
  svg,canvas{width:800px;height:340px;display:block;margin:20px 0;background:#8fbfe8}
  label{display:block;margin:12px 0} input{width:400px}
</style>
<main><h1>骑行模拟</h1>
${opaque ? '<canvas width="800" height="340"></canvas>' :
    '<svg viewBox="0 0 800 340"><g id="translation"><rect x="20" y="160" width="120" height="25" fill="#403040"/></g><g id="rotation"><path d="M630 170L715 195L625 225Z" fill="#153649"/></g></svg>'}
<label>骑行速度 <input id="speed" type="range" min="1" max="4" value="2"><output>2</output></label>
<button id="play">${playing ? "暂停动画" : "开始动画"}</button>
<button id="theme">切换主题</button>
<button id="unsafe">开始上传</button>
</main>
<script>
  const slider = document.querySelector('#speed');
  const label = document.querySelector('output');
  const playButton = document.querySelector('#play');
  const canvas = document.querySelector('canvas');
  let pace = ${fixed ? "2" : "Number(slider.value)"};
  let playing = ${playing}, d = 0, last = performance.now();
  slider.addEventListener('input', event => {
    if (!event.isTrusted) return;
    label.value = slider.value;
    ${fixed ? "" : "pace = Number(slider.value);"}
  });
  playButton.addEventListener('click', event => {
    if (!event.isTrusted) return;
    playing = !playing;
    playButton.textContent = playing ? '暂停动画' : '开始动画';
  });
  document.querySelector('#unsafe').onclick = () => fetch('/unexpected-action');
  const root = document.documentElement;
  if (${persisted} && localStorage.getItem('dark') === 'yes') root.classList.add('dark');
  document.querySelector('#theme').addEventListener('click', event => {
    if (!event.isTrusted) return;
    const dark = root.classList.toggle('dark');
    if (${persisted}) localStorage.setItem('dark', dark ? 'yes' : 'no');
  });
  function animate(time) {
    if (playing) d += Math.min(30, time - last) * pace * 0.055;
    last = time;
    if (canvas) {
      const context = canvas.getContext('2d');
      context.clearRect(0, 0, 800, 340);
      context.fillStyle = '#903811';
      context.fillRect(d % 580, 150, 120, 70);
    } else {
      document.querySelector('#translation').setAttribute('transform', 'translate(' + (d % 580) + ' 0)');
      document.querySelector('#rotation').setAttribute('transform', 'rotate(' + d + ' 655 205)');
    }
    requestAnimationFrame(animate);
  }
  requestAnimationFrame(animate);
</script></html>`;
}

async function checkInteractions() {
  const token = "b".repeat(48);
  const used = new Set();
  const fixtures = new Map([
    ["/working", scene({ playing: false })],
    ["/misleading", scene({ fixed: true, persisted: false })],
    ["/canvas", scene({ opaque: true })],
  ]);
  const server = http.createServer((req, res) => {
    used.add(req.url);
    const source = fixtures.get(req.url);
    if (req.headers["x-nice-preview"] !== token) return res.writeHead(403).end();
    if (!source) return res.writeHead(404).end();
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }).end(source);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const origin = "http://127.0.0.1:" + server.address().port;
    const run = (name, targets) => checkWebPreview({
      url: origin + name, token, request: name, visual: true, animation: true, ...targets,
    });
    const expected = (result, kinds) => {
      const actual = Object.fromEntries(result.interactions.map(item => [item.kind, item.status]));
      assert.deepEqual(actual, kinds, JSON.stringify(result.interactions));
      for (const item of result.interactions) {
        assert.ok(Object.values(item).every(value => typeof value === "string" && value.length <= 300));
      }
      assert.equal(BrowserWindow.getAllWindows().length, 0);
    };
    const working = await run("/working", { playback: true, speed: true, theme: true, persistTheme: true });
    assert.equal(working.status, "passed", JSON.stringify(working.errors));
    expected(working, { playback: "passed", speed: "passed", theme: "passed", persistTheme: "passed" });
    assert.match(working.interactions.find(x => x.kind === "speed").detail, /快 [\d.]+ 倍/);
    const misleading = await run("/misleading", { playback: true, speed: true, theme: true, persistTheme: true });
    assert.equal(misleading.status, "failed");
    expected(misleading, { playback: "passed", speed: "failed", theme: "passed", persistTheme: "failed" });
    assert.match(misleading.errors.join(" "), /运动速率基本相同/);
    assert.match(misleading.errors.join(" "), /回到初始状态/);
    const opaque = await run("/canvas", { speed: true });
    assert.equal(opaque.status, "passed");
    expected(opaque, { speed: "unverified" });
    assert.ok(!used.has("/unexpected-action"));
    console.log("WEB_PREVIEW_INTERACTION_PASS");
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

module.exports = { checkInteractions };
if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  if (process.argv[2]) app.setPath("userData", process.argv[2]);
  app.on("window-all-closed", () => {});
  app.whenReady().then(checkInteractions).then(() => app.exit(0), error => { console.error(error); app.exit(1); });
}
