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
from nice.core.scrubbing import scrub_secret_text
from nice.core.workspace import _run_git_raw_bytes


ASSETS = {".htm", ".html", ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif",
          ".svg", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".wasm", ".json", ".mp3", ".ogg", ".wav",
          ".mp4", ".webm", ".glb", ".gltf", ".bin", ".webmanifest"}
MIME = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".wasm": "application/wasm",
        ".html": "text/html", ".htm": "text/html", ".svg": "image/svg+xml"}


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
        from nice.core.workflow_changes import with_requirements
        mission = with_requirements(store.get_mission(candidate.mission_id), [
            r for r in store.workflow_requirements(candidate.mission_id)
            if r["node_id"] == candidate.node_id and r["attempt_no"] <= candidate.attempt_no
        ])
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
                       "animation": bool(re.search(r"动画|动效|骑行|骑自行车|animate|animation", mission.goal, re.I)),
                       "visual": bool(re.search(r"画|绘制|游戏|骑自行车|game|canvas|draw", mission.goal, re.I))}})
            result = await asyncio.wait_for(future, timeout=30)
            status = result.get("status")
            report = {"status": status if status in ("passed", "failed") else "unknown",
                      "entry": preview.entry, "method": "loopback"}
            for key in ("verified", "unverified", "errors"):
                report[key] = [scrub_secret_text(str(item), max_len=300) for item in result.get(key, [])[:10]]
            if result.get("image"):
                image = base64.b64decode(result["image"], validate=True)
                if not image.startswith(b"\xff\xd8") or len(image) > 600_000:
                    raise ValueError("Invalid preview image")
                path = screenshot_path(store, candidate)
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(image)
                report["screenshot"] = True
            elif status == "passed":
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
    return "\n" + "\n".join(details)
