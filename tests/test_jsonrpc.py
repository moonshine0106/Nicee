"""Tests for JsonRpcStdioTransport: concurrency, out-of-order replies, non-blocking slow notifications, long stderr lines, approval timeout, and crash recovery."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
import unittest

from nice.adapters.base import RpcError, TransportClosedError
from nice.adapters.jsonrpc import JsonRpcStdioTransport

_MOCK_SERVER_SCRIPT = textwrap.dedent(
    """
    import json, os, sys, threading, time

    write_lock = threading.Lock()
    def send(obj):
        with write_lock:
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

    def handle_msg(msg):
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "slow_echo":
            time.sleep(float(params.get("delay", 0.2)))
            send({"jsonrpc": "2.0", "id": mid, "result": {"val": params.get("val")}})
        elif method == "rpc_fail":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "boom"}})
        elif method == "spam_stderr":
            # Emit a huge 150KB single stderr line + 200 normal lines
            sys.stderr.write("X" * 150000 + "\\n")
            for i in range(200):
                sys.stderr.write(f"stderr line {i}\\n")
            sys.stderr.flush()
            send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
        elif method == "burst_notif_and_reply":
            send({"jsonrpc": "2.0", "method": "slow_notif", "params": {"n": 1}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"fast_reply": True}})
        elif method == "trigger_approval":
            send({"jsonrpc": "2.0", "id": "srv_1", "method": "ask/perm", "params": {"op": "cmd"}})
            time.sleep(0.05)
            send({"jsonrpc": "2.0", "method": "progress", "params": {"step": "waiting"}})
            pending_turns["srv_1"] = mid
        elif method == "crash_now":
            sys.stderr.write("fatal crash reason xyz\\n")
            sys.stderr.flush()
            os._exit(42)

    pending_turns = {}

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if "method" in msg:
            threading.Thread(target=handle_msg, args=(msg,), daemon=True).start()
        elif "id" in msg and msg["id"] in pending_turns:
            orig_id = pending_turns.pop(msg["id"])
            send({"jsonrpc": "2.0", "id": orig_id, "result": {"approval_reply": msg.get("result")}})
    """
)


class TestJsonRpcTransport(unittest.IsolatedAsyncioTestCase):
    def _make_transport(self, **kwargs) -> JsonRpcStdioTransport:
        return JsonRpcStdioTransport([sys.executable, "-u", "-c", _MOCK_SERVER_SCRIPT], **kwargs)

    async def test_concurrent_out_of_order_and_huge_stderr_line(self) -> None:
        t = self._make_transport()
        await t.start()
        try:
            r_slow, r_fast, r_stderr = await asyncio.gather(
                t.request("slow_echo", {"delay": 0.25, "val": "first"}),
                t.request("slow_echo", {"delay": 0.02, "val": "second"}),
                t.request("spam_stderr", {}),
            )
            self.assertEqual(r_slow["val"], "first")
            self.assertEqual(r_fast["val"], "second")
            self.assertTrue(r_stderr["ok"])
            await asyncio.sleep(0.05)
            # Chunked stderr reader survived 150KB single line and still captured trailing lines
            self.assertTrue(any("stderr line 199" in line for line in t.stderr_tail))
        finally:
            await t.close()

    async def test_slow_notification_does_not_block_rpc_response(self) -> None:
        notif_done = asyncio.Event()

        async def slow_notif(method: str, params: dict) -> None:
            await asyncio.sleep(0.35)
            notif_done.set()

        t = self._make_transport(on_notification=slow_notif)
        await t.start()
        try:
            t0 = asyncio.get_running_loop().time()
            res = await t.request("burst_notif_and_reply", {}, timeout_s=5.0)
            elapsed = asyncio.get_running_loop().time() - t0
            self.assertTrue(res["fast_reply"])
            # Response arrived way before the 0.35s slow notification finished!
            self.assertLess(elapsed, 0.25)
            await asyncio.wait_for(notif_done.wait(), timeout=2.0)
        finally:
            await t.close()

    async def test_rpc_error_raises_typed_exception(self) -> None:
        t = self._make_transport()
        await t.start()
        try:
            with self.assertRaises(RpcError) as ctx:
                await t.request("rpc_fail", {})
            self.assertEqual(ctx.exception.code, -32001)
            self.assertEqual(ctx.exception.method, "rpc_fail")
        finally:
            await t.close()

    async def test_nonblocking_approval_and_timeout_fallback(self) -> None:
        seen_notifications: list[str] = []

        async def on_notif(method: str, params: dict) -> None:
            seen_notifications.append(method)

        async def hanging_approval(req_id, method, params) -> dict:
            await asyncio.sleep(10.0)
            return {"decision": "accept"}

        def fallback(method, params, exc) -> dict:
            return {"decision": "decline", "fallback": True}

        t = self._make_transport(
            server_request_timeout_s=0.2,
            on_notification=on_notif,
            on_server_request=hanging_approval,
            server_request_fallback=fallback,
        )
        await t.start()
        try:
            res = await t.request("trigger_approval", {}, timeout_s=5.0)
            self.assertEqual(res["approval_reply"]["decision"], "decline")
            self.assertTrue(res["approval_reply"]["fallback"])
            await t.flush_notifications(timeout_s=1.0)
            self.assertIn("progress", seen_notifications)
        finally:
            await t.close()

    async def test_subprocess_crash_wakes_pending_requests_with_stderr(self) -> None:
        exited: list[int | None] = []

        async def on_exit(rc, tail) -> None:
            exited.append(rc)

        t = self._make_transport(on_exit=on_exit)
        await t.start()
        try:
            with self.assertRaises(TransportClosedError) as ctx:
                await t.request("crash_now", {}, timeout_s=5.0)
            self.assertEqual(ctx.exception.returncode, 42)
            self.assertTrue(any("fatal crash reason xyz" in line for line in ctx.exception.stderr_tail))
            self.assertEqual(exited, [42])
        finally:
            await t.close()


if __name__ == "__main__":
    unittest.main()
