"""Offline pages for the real Electron smoke test. No providers or npm commands."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from nice.core.web_preview import WebPreviews, screenshot_path


RIDE = """<!doctype html><meta charset="utf-8">
<style>
body{background:#f6f1e6;color:#113a42;font:18px system-ui;margin:40px 70px}
h1{margin:0 0 18px;font-size:36px}svg{width:100%;border-radius:28px}
label{display:flex;gap:20px;align-items:center;margin-top:18px}input{width:55%;accent-color:#087974}
</style>
<h1>沿海骑行　·　鹈鹕的午后</h1>
<svg viewBox="0 0 860 430" xmlns="http://www.w3.org/2000/svg">
<rect width="860" height="430" fill="#a1e2dd"/><circle cx="730" cy="90" r="56" fill="#fff2ae"/>
<path d="M0 265 Q135 70 315 230 T680 225 L860 150V430H0" fill="#72b6ac"/>
<path d="M0 275H860V430H0" fill="#249ca0"/>
<path d="M0 355H860V430H0" fill="#ffcd91"/>
<path id="road" d="M-100 401H1000" stroke="#fff" stroke-width="6" stroke-dasharray="60 40"/>
<g stroke="#153649" stroke-width="9" fill="none" stroke-linecap="round" stroke-linejoin="round">
<circle cx="286" cy="292" r="80"/><circle cx="575" cy="292" r="80"/>
<path stroke="#f75c3a" d="M286 292L370 210H546L415 292H286L370 210L415 292"/>
<path d="M575 292L527 149H568 M370 210L355 177H328H385"/>
<path fill="#fffcee" stroke-width="5" d="M254 103L318 127Q376 111 414 124Q449 134 439 87
 C415 5 544 14 529 84L487 103Q505 225 357 184Q312 175 254 103Z"/>
<path fill="#ffad40" stroke-width="5" d="M489 78L650 94Q534 169 489 91Z"/>
<path fill="#fc6446" stroke-width="5" d="M424 63Q431 -7 514 24L547 54Z"/>
<circle cx="505" cy="71" r="5" fill="#153649" stroke="none"/>
<path fill="#d6e5df" stroke-width="5" d="M366 133Q395 113 433 143L462 165Q383 184 366 133Z"/>
<path d="M404 179L461 215L413 256H435" stroke="#e78029" stroke-width="13"/>
<path id="crank" d="M415 256V328" stroke-width="6"/>
</g></svg>
<label>骑行速度<input type="range" min="1" max="5" value="2"><output>2 倍</output></label>
<script type="module" src="ride.js"></script>"""

SCRIPT = """
const slider = document.querySelector("input");
slider.oninput = () => document.querySelector("output").value = slider.value + " 倍";
let last = 0, d = 0;
function ride(t) {
  d += (t-last) * slider.value * .036;
  last = t;
  document.querySelector("#road").setAttribute("transform", "translate(" + (-d % 100) + ")");
  document.querySelector("#crank").setAttribute("transform", "rotate(" + d + " 415 292)");
  requestAnimationFrame(ride);
}
requestAnimationFrame(ride);
"""


async def main():
    with tempfile.TemporaryDirectory(prefix="nice_web_") as tmp:
        root = Path(tmp)
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=root, encoding="utf8").strip()
        git("init", "-q")
        pages = {
            "empty.html": "<canvas></canvas>",
            "title.html": "<h1>骑行</h1><input type=range>",
            "still.html": RIDE.split("<script")[0],
            "broken.html": "<p>检查</p><img src='missing.png'><script>throw Error('ride failed')</script>",
            "index.html": RIDE,
        }
        for name, html in pages.items():
            (root / name).write_text(html, encoding="utf8")
        (root / "ride.js").write_text(SCRIPT, encoding="utf8")
        git("add", ".")
        git("-c", "user.name=Nice", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        (root / "ride.js").unlink()  # Preview must use the commit even after worktree cleanup.
        mission = SimpleNamespace(goal="鹈鹕骑自行车动画")
        run = SimpleNamespace(snapshot_json="{}")
        store = SimpleNamespace(db_path=root / "smoke.db", workflow_requirements=lambda _: [],
                                get_mission=lambda _: mission, get_workflow_run=lambda _: run)
        candidate = SimpleNamespace(mission_id="smoke", candidate_head_sha=git("rev-parse", "HEAD"))

        def send(data):
            print(json.dumps(data), flush=True)

        def emit(event):
            send(event["payload"])
            web.complete(json.loads(sys.stdin.readline()))

        web = WebPreviews(emit)
        for name in pages:
            candidate.candidate_id = name
            candidate.files_changed_json = json.dumps([name])
            report = await web.check(store, candidate, root)
            send(report)
        assert screenshot_path(store, candidate).read_bytes().startswith(b"\xff\xd8")
        mission.goal = "鹈鹕骑自行车动画，要求能自由调节速度"
        send(await web.check(store, candidate, root))
        # Re-check speed even when only the earlier version requested it.
        mission.goal = "调整标题的字号"
        run.snapshot_json = json.dumps({"wish_text": mission.goal, "iteration": {"requirements": [
            {"requirement": "骑行动画能调节速度", "policy": "keep", "previous_status": "passed"},
            {"requirement": "支持暂停", "policy": "retired", "previous_status": "passed"},
        ]}})
        send(await web.check(store, candidate, root))
        access = web.open(root, candidate, "index.html")
        send(access)
        try:
            assert sys.stdin.readline().strip() == "close"
        finally:
            web.close(access["token"])
        assert not web.opened and not web.pending


if __name__ == "__main__":
    asyncio.run(main())
