"""Reliable bidirectional JSON-RPC 2.0 over stdio transport for Python asyncio.

Hardened guarantees:
- Strict request/response correlation by JSON-RPC `id`, supporting concurrent
  in-flight client requests and out-of-order responses.
- Full request timeout covers BOTH `stdin.drain()` and response arrival via
  `asyncio.timeout(timeout_s)`, so a stalled child stdin never hangs outside timeout.
- Serialized writes via `asyncio.Lock` prevent interleaved frames.
- Ordered async notification worker queue decouples slow notification callbacks from
  `_read_stdout`, preventing notification stalls from blocking responses/approvals.
- Chunked stderr draining safely truncates arbitrarily long lines (never exits on
  `StreamReader` separator/limit `ValueError`).
- Server-initiated requests run in tracked concurrent tasks with timeout & fail-closed
  fallback replies.
- Subprocess crashes or EOF immediately wake all pending requests and cancel orphaned
  server-request tasks.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextvars import ContextVar
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from nice.adapters.base import DeferredApprovalReply, RpcError, TransportClosedError
from nice.config import (
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_RPC_TIMEOUT_S,
    DEFAULT_SHUTDOWN_GRACE_S,
    DEFAULT_STDERR_BUFFER_LINES,
    DEFAULT_STREAM_LIMIT_BYTES,
)
from nice.runtime.process import ManagedProcess, spawn_managed_process

logger = logging.getLogger(__name__)

NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
PriorityNotificationHook = Callable[[str, dict[str, Any]], None]
ServerRequestHandler = Callable[[int | str, str, dict[str, Any]], Awaitable[dict[str, Any]]]
ServerResponseGuard = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]
TimeoutFallbackBuilder = Callable[[str, dict[str, Any], Exception], dict[str, Any]]
ExitCallback = Callable[[int | None, list[str]], Awaitable[None]]

SERVER_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("nice_server_request_deadline", default=None)

_MAX_STDERR_LINE_CHARS = 4096
_STDERR_READ_CHUNK = 65536
_NOTIFICATION_QUEUE_MAXSIZE = 4096


class JsonRpcStdioTransport:
    """Bidirectional NDJSON JSON-RPC 2.0 transport over a managed subprocess."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        include_jsonrpc_field: bool = True,
        stream_limit: int = DEFAULT_STREAM_LIMIT_BYTES,
        stderr_buffer_lines: int = DEFAULT_STDERR_BUFFER_LINES,
        server_request_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        on_notification: NotificationHandler | None = None,
        on_priority_notification: PriorityNotificationHook | None = None,
        on_server_request: ServerRequestHandler | None = None,
        server_response_guard: ServerResponseGuard | None = None,
        server_request_fallback: TimeoutFallbackBuilder | None = None,
        on_exit: ExitCallback | None = None,
    ) -> None:
        self._argv = list(argv)
        self._cwd = cwd
        self._env = env
        self._include_jsonrpc_field = include_jsonrpc_field
        self._stream_limit = stream_limit
        self._server_request_timeout_s = server_request_timeout_s

        self.on_notification = on_notification
        self.on_priority_notification = on_priority_notification
        self.on_server_request = on_server_request
        self.server_response_guard = server_response_guard
        self.server_request_fallback = server_request_fallback
        self.on_exit = on_exit

        self._proc: ManagedProcess | None = None
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._pending: dict[int | str, tuple[str, asyncio.Future[Any]]] = {}
        self._inflight_server_tasks: set[asyncio.Task[None]] = set()
        self._notif_queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue(
            maxsize=_NOTIFICATION_QUEUE_MAXSIZE
        )
        self._dropped_notifications = 0
        self._stderr_tail: deque[str] = deque(maxlen=stderr_buffer_lines)
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._notif_task: asyncio.Task[None] | None = None
        self._closed_event = asyncio.Event()
        self._closing = False
        self._started = False

    @property
    def dropped_notifications(self) -> int:
        return self._dropped_notifications

    @property
    def is_running(self) -> bool:
        return (
            self._started
            and self._proc is not None
            and self._proc.returncode is None
            and not self._closed_event.is_set()
        )

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    async def start(self) -> None:
        if self.is_running:
            return
        # Clean up any half-closed or previously exited process before spawning anew.
        if self._proc is not None or self._started:
            await self.close(grace_s=0.5)

        self._proc = await spawn_managed_process(
            self._argv,
            cwd=self._cwd,
            env=self._env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._stream_limit,
        )
        self._started = True
        self._closing = False
        self._closed_event.clear()
        self._dropped_notifications = 0
        self._notif_queue = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
        self._notif_task = asyncio.create_task(self._notification_worker(), name="nice-jsonrpc-notif")
        self._stdout_task = asyncio.create_task(self._read_stdout(), name="nice-jsonrpc-stdout")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name="nice-jsonrpc-stderr")

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
        before_send: Callable[[], None] | None = None,
    ) -> Any:
        if not self.is_running:
            raise TransportClosedError(
                f"Cannot send `{method}`: transport is not running.",
                returncode=self._proc.returncode if self._proc else None,
                stderr_tail=self.stderr_tail,
            )

        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = (method, fut)

        payload: dict[str, Any] = {"id": req_id, "method": method}
        if self._include_jsonrpc_field:
            payload["jsonrpc"] = "2.0"
        if params is not None:
            payload["params"] = params

        try:
            # Cover BOTH write/drain AND awaiting response within a single timeout boundary.
            async with asyncio.timeout(timeout_s if timeout_s > 0 else None):
                try:
                    if before_send is None:
                        await self._write_json(payload)
                    else:
                        await self._write_json(payload, before_send=before_send)
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    raise TransportClosedError(
                        f"Failed to write JSON-RPC request `{method}`: {exc}",
                        returncode=self._proc.returncode if self._proc else None,
                        stderr_tail=self.stderr_tail,
                    ) from exc
                return await fut
        except BaseException:
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.cancel()
            raise

    async def notify(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> None:
        if not self.is_running:
            raise TransportClosedError(
                f"Cannot send notification `{method}`: transport is not running.",
                returncode=self._proc.returncode if self._proc else None,
                stderr_tail=self.stderr_tail,
            )
        payload: dict[str, Any] = {"method": method}
        if self._include_jsonrpc_field:
            payload["jsonrpc"] = "2.0"
        if params is not None:
            payload["params"] = params
        async with asyncio.timeout(timeout_s if timeout_s > 0 else None):
            try:
                await self._write_json(payload)
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise TransportClosedError(
                    f"Failed to write notification `{method}`: {exc}",
                    returncode=self._proc.returncode if self._proc else None,
                    stderr_tail=self.stderr_tail,
                ) from exc

    async def send_response(
        self,
        req_id: int | str,
        *,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        timeout_s: float = 10.0,
        method: str | None = None,
        request_params: dict[str, Any] | None = None,
    ) -> None:
        if not self.is_running:
            return
        payload: dict[str, Any] = {"id": req_id}
        if self._include_jsonrpc_field:
            payload["jsonrpc"] = "2.0"
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result if result is not None else {}

        def _finalize_under_lock(obj: dict[str, Any]) -> dict[str, Any]:
            # P0-5: Synchronous final security guard executed INSIDE `_write_lock` with ZERO `await`
            # before `stdin.write()`, so a drift detected while waiting on side-effect I/O or `_write_lock`
            # can NEVER still write an allow response to the child process!
            response = obj.get("result")
            if isinstance(response, DeferredApprovalReply):
                if self.server_response_guard is None or method is None or not response.pending:
                    return {**obj, "result": response.denial}
                guarded = self.server_response_guard(method, request_params or {}, response)
                if not response.dispatch_committed:
                    return {**obj, "result": response.denial}
                return {**obj, "result": guarded}
            if self.server_response_guard is not None and method is not None and isinstance(response, dict):
                guarded = self.server_response_guard(method, request_params or {}, response)
                return {**obj, "result": guarded}
            return obj

        try:
            async with asyncio.timeout(timeout_s if timeout_s > 0 else None):
                await self._write_json(payload, finalize_under_lock=_finalize_under_lock)
        except Exception as exc:
            logger.debug("Failed to send response id=%s: %s", req_id, exc)

    async def _write_json(
        self,
        obj: dict[str, Any],
        *,
        finalize_under_lock: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        async with self._write_lock:
            if self._proc.stdin.is_closing():
                raise BrokenPipeError("stdin is closing")
            final_obj = finalize_under_lock(obj) if finalize_under_lock is not None else obj
            raw = (json.dumps(final_obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            if before_send is not None:
                before_send()
            self._proc.stdin.write(raw)
            await self._proc.stdin.drain()

    async def _read_stderr(self) -> None:
        """Chunk-based stderr drainer that safely truncates arbitrarily long lines."""
        assert self._proc is not None and self._proc.stderr is not None
        buf = bytearray()
        try:
            while True:
                chunk = await self._proc.stderr.read(_STDERR_READ_CHUNK)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        # Truncate runaway single line without newline to cap memory
                        if len(buf) > _MAX_STDERR_LINE_CHARS * 4:
                            snippet = bytes(buf[:_MAX_STDERR_LINE_CHARS]).decode("utf-8", errors="replace").rstrip()
                            if snippet:
                                self._stderr_tail.append(f"{snippet}...[truncated]")
                            del buf[:-256]
                        break
                    raw_line = bytes(buf[:nl])
                    del buf[: nl + 1]
                    text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if len(text) > _MAX_STDERR_LINE_CHARS:
                        text = f"{text[:_MAX_STDERR_LINE_CHARS]}...[truncated]"
                    if text:
                        self._stderr_tail.append(text)
            if buf:
                text = bytes(buf[:_MAX_STDERR_LINE_CHARS]).decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._stderr_tail.append(f"[nice-stderr-reader-error] {exc}")

    async def _notification_worker(self) -> None:
        try:
            while True:
                item = await self._notif_queue.get()
                if item is None:
                    self._notif_queue.task_done()
                    break
                method, params = item
                try:
                    if self.on_notification is not None:
                        await self.on_notification(method, params)
                except Exception as exc:
                    logger.exception("Notification handler failed for %s: %s", method, exc)
                finally:
                    self._notif_queue.task_done()
        except asyncio.CancelledError:
            raise

    async def flush_notifications(self, timeout_s: float = 5.0, *, baseline_drops: int = 0) -> bool:
        """Wait until all queued notifications are delivered. Returns False on timeout or drops since `baseline_drops` (P0-1/P1-3)."""
        if self._notif_task is None or self._notif_task.done():
            return self._dropped_notifications == baseline_drops and self._notif_queue.empty()
        try:
            await asyncio.wait_for(self._notif_queue.join(), timeout=timeout_s)
            return self._dropped_notifications == baseline_drops
        except asyncio.TimeoutError:
            return False

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        unexpected_error: Exception | None = None
        try:
            while True:
                try:
                    line = await self._proc.stdout.readline()
                except ValueError as exc:
                    self._stderr_tail.append(f"[nice-stdout-frame-error] {exc}")
                    unexpected_error = exc
                    break
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    self._stderr_tail.append(f"[nice-non-json-stdout] {text[:240]}")
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            unexpected_error = exc
        finally:
            await self._handle_eof(unexpected_error)

    def _dispatch_message(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = "method" in msg and isinstance(msg["method"], str)

        if has_id and not has_method:
            req_id = msg["id"]
            entry = self._pending.pop(req_id, None)
            if entry is None:
                return
            method, fut = entry
            if fut.done():
                return
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                if isinstance(err, dict):
                    fut.set_exception(
                        RpcError(
                            method=method,
                            code=err.get("code"),
                            message=str(err.get("message", err)),
                            data=err.get("data"),
                        )
                    )
                else:
                    fut.set_exception(RpcError(method=method, code=None, message=str(err)))
            else:
                fut.set_result(msg.get("result"))
            return

        if has_id and has_method:
            task = asyncio.create_task(
                self._handle_server_request(msg["id"], msg["method"], msg.get("params") or {}),
                name=f"nice-srv-req-{msg['id']}",
            )
            self._inflight_server_tasks.add(task)
            task.add_done_callback(self._inflight_server_tasks.discard)
            return

        if has_method:
            params = msg.get("params") or {}
            # Synchronous high-priority hook runs BEFORE async queue so security drift & side-effect
            # tracking never lag behind approval or turn completion (P0-1 / P1-3).
            if self.on_priority_notification is not None:
                try:
                    self.on_priority_notification(msg["method"], params)
                except Exception as exc:
                    logger.exception("Priority notification hook failed for %s: %s", msg["method"], exc)
            if self.on_notification is not None:
                try:
                    self._notif_queue.put_nowait((msg["method"], params))
                except asyncio.QueueFull:
                    self._dropped_notifications += 1
                    self._stderr_tail.append(
                        f"[nice-notif-queue-full] dropped notification `{msg['method']}` (total={self._dropped_notifications})"
                    )

    async def _handle_server_request(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any],
    ) -> None:
        try:
            if self.on_server_request is None:
                await self.send_response(
                    req_id,
                    error={"code": -32601, "message": f"Unhandled server request: {method}"},
                )
                return
            # Share the wire deadline with the approval broker, including time spent queued.
            token = SERVER_REQUEST_DEADLINE.set(asyncio.get_running_loop().time() + self._server_request_timeout_s)
            try:
                result = await asyncio.wait_for(
                    self.on_server_request(req_id, method, params),
                    timeout=self._server_request_timeout_s,
                )
            finally:
                SERVER_REQUEST_DEADLINE.reset(token)
            await self.send_response(
                req_id,
                result=result,
                method=method,
                request_params=params,
            )
        except asyncio.CancelledError:
            if self.is_running and self.server_request_fallback is not None:
                try:
                    fallback = self.server_request_fallback(
                        method, params, asyncio.CancelledError("Approval cancelled")
                    )
                    await self.send_response(
                        req_id,
                        result=fallback,
                        method=method,
                        request_params=params,
                    )
                except Exception:
                    pass
            raise
        except Exception as exc:
            if self.is_running:
                if self.server_request_fallback is not None:
                    fallback = self.server_request_fallback(method, params, exc)
                    await self.send_response(
                        req_id,
                        result=fallback,
                        method=method,
                        request_params=params,
                    )
                else:
                    await self.send_response(
                        req_id,
                        error={"code": -32000, "message": f"Server request `{method}` failed: {exc}"},
                    )

    async def _handle_eof(self, error: Exception | None) -> None:
        returncode: int | None = None
        if self._proc is not None:
            if self._proc.returncode is None and not self._closing:
                try:
                    returncode = await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    returncode = self._proc.returncode
            else:
                returncode = self._proc.returncode

        self._closed_event.set()

        for task in list(self._inflight_server_tasks):
            if not task.done():
                task.cancel()

        reason = f"JSON-RPC stdio closed (returncode={returncode})"
        if error is not None:
            reason = f"{reason}: {error}"
        tail = self.stderr_tail
        for req_id, (method, fut) in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(
                    TransportClosedError(
                        f"Request `{method}` aborted: {reason}",
                        returncode=returncode,
                        stderr_tail=tail,
                    )
                )

        # Signal notification worker to drain remaining notifications then exit
        try:
            self._notif_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

        if self.on_exit is not None and not self._closing:
            try:
                await self.on_exit(returncode, tail)
            except Exception as exc:
                logger.exception("Transport on_exit callback failed: %s", exc)

    async def wait_closed(self) -> None:
        await self._closed_event.wait()

    def force_kill_tree(self) -> None:
        if self._proc is not None:
            self._proc.terminate_tree(exit_code=1)

    async def close(self, grace_s: float = DEFAULT_SHUTDOWN_GRACE_S) -> None:
        self._closing = True
        for task in list(self._inflight_server_tasks):
            if not task.done():
                task.cancel()
        if self._inflight_server_tasks:
            await asyncio.gather(*list(self._inflight_server_tasks), return_exceptions=True)

        if self._proc is not None:
            await self._proc.shutdown(grace_s=grace_s)
            self._proc = None

        for bg in (self._stdout_task, self._stderr_task, self._notif_task):
            if bg is not None and not bg.done():
                bg.cancel()
                try:
                    await bg
                except asyncio.CancelledError:
                    pass

        self._stdout_task = None
        self._stderr_task = None
        self._notif_task = None
        self._closed_event.set()
        self._started = False
