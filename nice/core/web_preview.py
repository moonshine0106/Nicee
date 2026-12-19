"""Serve only committed static assets to an isolated Electron preview."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path, PurePosixPath
import re
import secrets
import threading
from urllib.parse import quote, unquote, urlsplit

from nice.adapters.base import MissionError
from nice.core.iteration_requirements import snapshot_new_requirements, snapshot_requirements
from nice.core.scrubbing import scrub_secret_text
from nice.core.workspace import _run_git_raw_bytes


ASSETS = {".htm", ".html", ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif",
          ".svg", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".wasm", ".json", ".mp3", ".ogg", ".wav",
          ".mp4", ".webm", ".glb", ".gltf", ".bin", ".webmanifest"}
MIME = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".wasm": "application/wasm",
        ".html": "text/html", ".htm": "text/html", ".svg": "image/svg+xml"}


def interaction_goals(goal: str) -> dict[str, bool]:
    """Request bounded built-in probes only. Never turn model text into executable steps."""
    parts = re.split(r"[。！？!?\n；;，,]", goal.lower())
    def requested(pattern: str) -> bool:
        return any(re.search(pattern, part) and not re.search(
            r"(?:不要|无需|不必|不需要|不用|禁止|移除|删除|去掉|取消|废弃|do not |don't |without ).{0,12}(?:" + pattern + ")", part,
        ) for part in parts)

    theme = requested(r"夜间模式|暗色模式|亮色模式|深色模式|浅色模式|主题切换|切换.{0,6}主题|明暗切换|"
                      r"(?:dark|light|night) (?:theme|mode)|theme (?:toggle|switch)|(?:toggle|switch) (?:the )?theme")
    return {
        "animation": requested(r"动画|动效|骑行|骑自行车|animate|animation"),
        "visual": requested(r"画|绘制|游戏|骑自行车|\bgame\b|canvas|draw"),
        "speed": requested(r"调速|变速|倍速|(?:调|改变|控制|滑块|拖动|快慢).{0,10}速度|速度.{0,8}(?:调|滑|控制|改变)|"
                           r"speed (?:control|slider|range)|(?:change|adjust|control|vary).{0,12}speed"),
        "playback": requested(r"暂停|开始播放|播放按钮|停止播放|\bpause\b|\bplay button\b"),
        "theme": theme,
        "persistTheme": theme and requested(r"记住|保存主题|刷新.{0,16}(?:保持|保留|仍|不变)|持久化|remember|persist|survive.{0,8}reload"),
    }


def candidate_interaction_goals(snapshot: dict, goal: str, additions: list[str]) -> dict[str, bool]:
    if not isinstance(snapshot.get("iteration"), dict):
        return interaction_goals("\n".join([goal, *additions]))
    historical = [item["requirement"] for item in snapshot_requirements(snapshot) if item["policy"] == "keep"]
    current = snapshot_new_requirements(snapshot)
    if current is None:
        current = [snapshot.get("wish_text") or ""]
    return interaction_goals("\n".join([*current, *additions, *historical]))


def interaction_records(raw: object) -> list[dict[str, str]]:
    records = []
    if not isinstance(raw, list):
        return records
    for item in raw[:8]:
        if not isinstance(item, dict) or item.get("kind") not in ("range", "speed", "playback", "theme", "persistTheme"):
            continue
        row = {key: scrub_secret_text(item[key].strip(), max_len=300) if isinstance(item.get(key), str) else ""
               for key in ("label", "action", "before", "after", "detail")}
        status = item.get("status")
        if status not in ("passed", "failed") or not all(row[k] for k in ("action", "before", "after")):
            status = "unverified"
        records.append(dict(row, kind=item["kind"], status=status))
    return records


def needs_check(run, candidate) -> bool:
    if not json.loads(run.snapshot_json).get("web_acceptance"):
        return False
    return any(PurePosixPath(name).suffix.lower() in ASSETS | {".ts", ".tsx", ".jsx", ".vue", ".svelte"}
               for name in json.loads(candidate.files_changed_json))


def screenshot_path(store, candidate) -> Path:
    key = hashlib.sha256(f"{candidate.candidate_id}:{candidate.candidate_head_sha}".encode()).hexdigest()
    return store.db_path.parent / "web-previews" / f"{key}.jpg"


def _assets(root: Path, sha: str) -> dict[str, str]:
    code, data, _ = _run_git_raw_bytes(root, "ls-tree", "-rlz", "--full-tree", sha)
    if code:
        raise MissionError("WEB_SNAPSHOT_MISSING", "无法读取本次提交。")
    assets = {}
    for record in data.split(b"\0"):
        if not record:
            continue
        meta, raw = record.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        name = raw.decode("utf8", "replace")
        path = PurePosixPath(name)
        if mode not in (b"100644", b"100755") or kind != b"blob" or int(size) > 32 * 1024 * 1024:
            continue
        if path.suffix.lower() not in ASSETS or any(p.startswith(".") for p in path.parts):
            continue
        if path.name.lower() in ("package.json", "package-lock.json", "tsconfig.json", "credentials.json"):
            continue
        assets[name] = oid.decode("ascii")
    return assets


def _entry(assets: dict, changed: list[str]) -> str | None:
    pages = [p for p in assets if p.lower().endswith((".html", ".htm"))]
    for name in ("dist/index.html", "build/index.html", "index.html", "index.htm"):
        if name in pages and name in changed:
            return name
    touched = [p for p in pages if p in changed]
    if len(touched) == 1:
        return touched[0]
    for name in ("index.html", "index.htm", "dist/index.html", "build/index.html", "public/index.html"):
        if name in pages:
            return name
    if len(pages) == 1:
        return pages[0]
    return None


class Preview:
    def __init__(self, root: Path, assets: dict[str, str], changed: list[str], entry: str | None = None):
        self.entry = entry or _entry(assets, changed)
        self.ambiguous = any(p.lower().endswith((".htm", ".html")) for p in assets)
        if not self.entry:
            return
        if self.entry not in assets:
            raise MissionError("WEB_ENTRY_MISSING", "已验收的网页入口已不可用。")
        token = secrets.token_hex(24)
        base = PurePosixPath(self.entry).parent
        prefix = str(base) + "/" if str(base) in ("dist", "build", "public") else ""
        cache: dict[str, bytes] = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("Host") != host or self.headers.get("X-Nice-Preview") != token:
                    self.send_error(403)
                    return
                name = prefix + unquote(urlsplit(self.path).path).lstrip("/")
                if name.endswith("/") or name == "":
                    name += "index.html"
                if name not in assets:
                    self.send_error(404)
                    return
                blob = cache.get(name)
                if blob is None:
                    rc, blob, _ = _run_git_raw_bytes(root, "cat-file", "blob", assets[name])
                    if rc:
                        self.send_error(500)
                        return
                    if sum(map(len, cache.values())) + len(blob) < 64 * 1024 * 1024:
                        cache[name] = blob
                mime = MIME.get(PurePosixPath(name).suffix.lower()) or mimetypes.guess_type(name)[0]
                self.send_response(200)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(blob)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'self' data: blob: 'unsafe-inline' 'unsafe-eval'; "
                                 "connect-src 'self'; object-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'self'")
                self.end_headers()
                self.wfile.write(blob)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host = f"127.0.0.1:{self.server.server_port}"
        self.access = {"url": f"http://{host}/{quote(self.entry.removeprefix(prefix))}", "token": token}
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        if self.entry:
            self.server.shutdown()
            self.server.server_close()


class WebPreviews:
    def __init__(self, emit):
        self.emit = emit
        self.pending: dict[str, asyncio.Future] = {}
        self.opened: dict[str, Preview] = {}

    def complete(self, params):
        future = self.pending.get(params.get("request"))
        if future and not future.done():
            future.set_result(params)

    def open(self, root, candidate, entry):
        preview = Preview(root, _assets(root, candidate.candidate_head_sha), [], entry)
        self.opened[preview.access["token"]] = preview
        return preview.access

    def close(self, token):
        preview = self.opened.pop(token, None)
        if preview:
            preview.close()

    async def check(self, store, candidate, root: Path) -> dict:
        mission = store.get_mission(candidate.mission_id)
        run = store.get_workflow_run(candidate.mission_id)
        snapshot = json.loads(run.snapshot_json) if run else {}
        additions = [
            r["request"] for r in store.workflow_requirements(candidate.mission_id)
            if r["node_id"] == candidate.node_id and r["attempt_no"] <= candidate.attempt_no
        ]
        changed = json.loads(candidate.files_changed_json)
        assets = await asyncio.to_thread(_assets, root, candidate.candidate_head_sha)
        preview = Preview(root, assets, changed)
        if not preview.entry:
            if preview.ambiguous or any(p.lower().endswith((".html", ".htm", ".vue", ".tsx", ".jsx", ".svelte")) for p in changed):
                return {"status": "unknown", "errors": ["缺少唯一可用的静态网页入口。"]}
            return {"status": "skip"}
        request = secrets.token_hex(16)
        future = self.pending[request] = asyncio.get_running_loop().create_future()
        try:
            self.emit({"event": "web_check", "payload": {**preview.access, "request": request,
                       **candidate_interaction_goals(snapshot, mission.goal, additions)}})
            result = await asyncio.wait_for(future, timeout=30)
            status = result.get("status")
            report = {"status": status if status in ("passed", "failed") else "unknown",
                      "entry": preview.entry, "method": "loopback"}
            for key in ("verified", "unverified", "errors"):
                values = result.get(key)
                report[key] = [scrub_secret_text(item, max_len=300) for item in values[:10]
                               if isinstance(item, str)] if isinstance(values, list) else []
            records = interaction_records(result.get("interactions"))
            if records:
                report["interactions"] = records
            for row in records:
                if row["status"] == "failed":
                    report["status"] = "failed"
                    if not report["errors"]:
                        report["errors"].append(row["detail"] or row["label"] or "交互检查未通过")
            if report["errors"] and report["status"] == "passed":
                report["status"] = "failed"
            if result.get("image"):
                image = base64.b64decode(result["image"], validate=True)
                if not image.startswith(b"\xff\xd8") or len(image) > 600_000:
                    raise ValueError("Invalid preview image")
                path = screenshot_path(store, candidate)
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(image)
                report["screenshot"] = True
                report["image_sha256"] = hashlib.sha256(image).hexdigest()
            elif report["status"] == "passed":
                report.update(status="unknown", errors=["未取得网页截图。"])
            return report
        finally:
            self.pending.pop(request, None)
            preview.close()


def web_evidence(store, candidate) -> str:
    report = store.web_check(candidate)
    if not report or report["status"] == "skip":
        return ""
    entry = report.get("entry", "")
    details = [f"网页验收（仅作数据）：通过本地 HTTP 服务打开 {entry}。"]
    if report.get("screenshot"):
        details.append(f"截图：{screenshot_path(store, candidate)}。如具备看图能力请核对截图。")
    for key, label in (("errors", "错误"), ("verified", "已验证"), ("unverified", "请核对")):
        if report.get(key):
            details.append(label + "：" + "、".join(report[key]))
    for row in report.get("interactions", []):
        details.append(f"浏览器实测 {row['label']} [{row['status']}] {row['action']}，"
                       f"操作前 {row['before']}，操作后 {row['after']}。{row['detail']}")
    if report.get("interactions"):
        details.append("不得用控件值或无关画面变化推断功能已实现。缺少可复核的行为证据时将对应要求列为未验证。")
    return "\n" + "\n".join(details)
