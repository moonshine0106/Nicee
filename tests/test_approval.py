"""Tests for ApprovalBroker: allow, deny, read-only guard, grantRoot/locations out-of-workspace, timeout, and prompt serialization."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch
from datetime import datetime, timedelta, timezone
import io
import threading
import tempfile
import unittest

from nice.adapters.base import AdapterApprovalDecision, AdapterApprovalRequest
from nice.adapters.jsonrpc import JsonRpcStdioTransport
from nice.config import ModelProfileName, Provider
from nice.core.approval import ApprovalBroker, SECURITY_BOUNDARY_STATEMENT, assess_approval_risk
from nice.core.models import ApprovalRecord, ApprovalStatus, ApprovalType, MissionRecord, WorkflowRunRecord
from nice.core.store import NiceStore
from nice.desktop_workflow_worker import WorkflowWorkerServer, WorkerProtocolError


class TestApprovalBroker(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="nice_apr_test_")
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "wt"
        self.workspace.mkdir()
        self.store = NiceStore(self.root / "nice.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _sample_req(self, **overrides) -> AdapterApprovalRequest:
        base = dict(
            provider=Provider.CODEX,
            model_profile=ModelProfileName.SOL,
            native_session_id="thr_1",
            native_method="item/commandExecution/requestApproval",
            category="command_execution",
            summary="Run pytest",
            cwd=str(self.workspace),
            command="pytest -q",
            target_paths=[],
            granted_scope=[],
        )
        base.update(overrides)
        return AdapterApprovalRequest(**base)

    async def test_allow_and_deny_are_persisted_with_audit_trail(self) -> None:
        async def allow_cb(rec, req, risk):
            return AdapterApprovalDecision(approved=True, reason="ok", decided_by="tester")

        broker = ApprovalBroker(store=self.store, prompt_callback=allow_cb, authorized_workspace=self.workspace)
        dec = await broker.handle_request(task_id="tsk_a", run_id="run_a", req=self._sample_req())
        self.assertTrue(dec.approved)
        self.assertEqual(self.store.list_approvals("tsk_a")[0].status, ApprovalStatus.APPROVED)

        broker_deny = ApprovalBroker(store=self.store, authorized_workspace=self.workspace)
        dec2 = await broker_deny.handle_request(task_id="tsk_b", run_id="run_b", req=self._sample_req())
        self.assertFalse(dec2.approved)
        self.assertEqual(self.store.list_approvals("tsk_b")[0].status, ApprovalStatus.DENIED)

    async def test_read_only_enforce_blocks_even_if_prompt_callback_approves(self) -> None:
        """P0-6: READ_ONLY tasks MUST deny approvals without invoking interactive allow."""
        called = False

        async def always_yes(rec, req, risk):
            nonlocal called
            called = True
            return AdapterApprovalDecision(approved=True)

        broker = ApprovalBroker(store=self.store, prompt_callback=always_yes, authorized_workspace=self.workspace)
        dec = await broker.handle_request(
            task_id="tsk_ro",
            run_id="run_ro",
            req=self._sample_req(),
            read_only_enforce=True,
        )
        self.assertFalse(dec.approved)
        self.assertFalse(called)
        self.assertEqual(dec.decided_by, "readonly_policy_guard")
        self.assertEqual(self.store.list_approvals("tsk_ro")[0].status, ApprovalStatus.DENIED)

    async def test_timeout_fails_closed_and_records_timeout_status(self) -> None:
        async def slow_cb(rec, req, risk):
            await asyncio.sleep(5.0)
            return AdapterApprovalDecision(approved=True)

        broker = ApprovalBroker(
            store=self.store,
            prompt_callback=slow_cb,
            timeout_s=0.15,
            authorized_workspace=self.workspace,
        )
        dec = await broker.handle_request(task_id="tsk_to", run_id="run_to", req=self._sample_req())
        self.assertFalse(dec.approved)
        self.assertEqual(self.store.list_approvals("tsk_to")[0].status, ApprovalStatus.TIMEOUT)

    def _create_workflow_fixture(self):
        self.store.create_workflow_run(MissionRecord(
            mission_id="m", title="test", goal="test", repo_root=str(self.workspace),
            repo_common_dir=str(self.workspace / ".git"), target_branch="main", base_commit_sha="a" * 40,
            status="running", owner_generation=1,
        ), WorkflowRunRecord(mission_id="m", snapshot_json='{"workflow": {}}', snapshot_sha256="f" * 64), [])
        server = WorkflowWorkerServer(out_stream=io.BytesIO(), default_mock_mode=True, enable_live_discovery=False)
        server._store = self.store
        server._approval_broker = ApprovalBroker(store=self.store, authorized_workspace=self.workspace)
        server._dag_scheduler = object()  # No scheduling or model execution in these read/resolve RPCs.
        return server

    def _mission_request(self, broker, **overrides):
        return broker.handle_mission_request(
            mission_id="m", mission_generation=1, task_id="t", run_id=None, req=self._sample_req(),
            **overrides,
        )

    def _check_timeout(self, server):
        [record] = self.store.list_mission_approvals("m")
        self.assertEqual((record.status, record.decided_by, record.dispatch_state),
                         (ApprovalStatus.TIMEOUT, "timeout_guard", "denied"))
        self.assertIsNotNone(record.decided_at)
        self.assertFalse(self.store.list_mission_approvals("m", pending_only=True))
        detail = server._handle_request(1, "get_mission_detail", {"mission_id": "m"})
        self.assertIsNone(detail["pending_approval"])
        self.assertEqual(detail["last_unanswered_approval"]["status"], "timeout")
        with self.assertRaises(WorkerProtocolError) as raised:
            server._handle_request(2, "resolve_approval", {"mission_id": "m", "approval_id": record.id,
                                    "approved": True, "expected_generation": 1})
        self.assertEqual(raised.exception.code, "APPROVAL_NOT_ACTIVE")
        scope = dict(mission_id="m", mission_generation=1, expected_summary_sha256=record.operation_summary_sha256)
        self.assertIsNone(self.store.resolve_mission_approval_atomic(record.id, **scope, approved=True, decided_by="human"))
        self.assertFalse(self.store.mark_approval_reply_dispatched(record.id, **scope))

    async def test_mission_no_answer_expires_and_late_approval_never_dispatches(self):
        server = self._create_workflow_fixture()
        broker = ApprovalBroker(store=self.store, authorized_workspace=self.workspace)
        decision = await self._mission_request(broker, timeout_s=0.15)
        self.assertFalse(decision.approved)
        self._check_timeout(server)

    async def test_protocol_timeout_while_waiting_in_approval_queue(self):
        server = self._create_workflow_fixture()
        broker = ApprovalBroker(store=self.store, authorized_workspace=self.workspace, timeout_s=120)
        async def on_request(_id, _method, _params):
            decision = await self._mission_request(broker)
            return {"allowed": decision.approved}
        transport = JsonRpcStdioTransport([], server_request_timeout_s=.25, on_server_request=on_request,
                                          server_request_fallback=lambda *_: {"allowed": False})
        from types import SimpleNamespace
        transport._started = True
        transport._proc = SimpleNamespace(returncode=None)
        transport.send_response = AsyncMock()
        async with broker._prompt_lock:
            await transport._handle_server_request(1, "session/request_permission", {})
        self.assertEqual(transport.send_response.await_args.kwargs["result"], {"allowed": False})
        self._check_timeout(server)

    async def test_mission_early_cancel_is_not_timeout_or_human_denial(self):
        self._create_workflow_fixture()
        entered = asyncio.Event()
        async def during_notification(_record):
            entered.set()
            await asyncio.Future()
        broker = ApprovalBroker(store=self.store, authorized_workspace=self.workspace)
        task = asyncio.create_task(self._mission_request(broker, on_approval_created=during_notification))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        [record] = self.store.list_mission_approvals("m")
        self.assertEqual((record.status, record.decided_by), (ApprovalStatus.CANCELLED, "cancellation_guard"))

    async def test_cancel_during_sqlite_insert_and_provisional_decision(self):
        self._create_workflow_fixture()
        for phase in ("create_approval", "resolve_mission_approval_atomic"):
            with self.subTest(phase=phase):
                entered, release = threading.Event(), threading.Event()
                original = getattr(self.store, phase)
                def slow(*args, **kwargs):
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError("fixture timed out")
                    return original(*args, **kwargs)
                async def allow(*_):
                    return AdapterApprovalDecision(approved=True)
                broker = ApprovalBroker(store=self.store, authorized_workspace=self.workspace, prompt_callback=allow)
                with patch.object(self.store, phase, side_effect=slow):
                    task = asyncio.create_task(self._mission_request(broker, defer_dispatch_commit=True))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                        task.cancel()
                    finally:
                        release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                [record, *_] = self.store.list_mission_approvals("m")
                self.assertEqual(record.status, ApprovalStatus.CANCELLED)
                self.assertIn(record.dispatch_state, ("denied", "revoked"))
                self.assertFalse(self.store.mark_approval_reply_dispatched(record.id,
                    mission_id="m", mission_generation=1, expected_summary_sha256=record.operation_summary_sha256))

    async def test_mission_cancel_guard_projects_unanswered_request_and_blocks_late_reply(self):
        server = self._create_workflow_fixture()
        broker = server._approval_broker
        # A workspace switch uses the same bulk revoke, but is not a mission cancellation.
        async def switch_before_reply(record):
            self.store.revoke_pending_mission_approvals("m", "WORKSPACE_SWITCHED")
            self.assertTrue(broker.submit_mission_decision(record.id, approved=True, decided_by="human"))

        unrelated = await self._mission_request(broker, on_approval_created=switch_before_reply)
        self.assertFalse(unrelated.approved)
        detail = server._handle_request(1, "get_mission_detail", {"mission_id": "m"})
        self.assertIsNone(detail["last_unanswered_approval"])

        # Cancellation wins before the broker can commit even an automatic read-only decision.
        decision = await self._mission_request(broker, read_only_enforce=True, is_cancelled_fn=lambda: True)
        self.assertEqual((decision.approved, decision.decided_by), (False, "cancellation_guard"))
        records = {r.revoked_reason: r for r in self.store.list_mission_approvals("m")}
        self.assertIsNone(records["WORKSPACE_SWITCHED"].decided_by)
        record = records["MISSION_CANCELLED"]
        self.assertEqual((record.status, record.dispatch_state, record.decided_by),
                         (ApprovalStatus.CANCELLED, "revoked", "cancellation_guard"))
        detail = server._handle_request(2, "get_mission_detail", {"mission_id": "m"})
        self.assertIsNone(detail["pending_approval"])
        self.assertEqual(detail["last_unanswered_approval"], {"status": "cancelled", "summary": record.summary})
        with self.assertRaises(WorkerProtocolError) as raised:
            server._handle_request(3, "resolve_approval", {"mission_id": "m", "approval_id": record.id,
                                    "approved": True, "expected_generation": 1})
        self.assertEqual(raised.exception.code, "APPROVAL_NOT_ACTIVE")
        self.assertFalse(self.store.mark_approval_reply_dispatched(record.id, mission_id="m", mission_generation=1,
                                                                  expected_summary_sha256=record.operation_summary_sha256))

    async def test_cancel_after_human_decision_preserves_attribution_without_unanswered_notice(self):
        server = self._create_workflow_fixture()
        broker = server._approval_broker
        cancelled = threading.Event()

        async def approve(record):
            result = server._handle_request(1, "resolve_approval", {"mission_id": "m", "approval_id": record.id,
                                            "approved": True, "expected_generation": 1, "comment": "confirmed"})
            self.assertTrue(result["resolved"])

        decision = await self._mission_request(broker, on_approval_created=approve,
                                               defer_dispatch_commit=True, is_cancelled_fn=cancelled.is_set)
        self.assertTrue(decision.approved)
        [before] = self.store.list_mission_approvals("m")
        self.assertEqual(before.dispatch_state, "approved_decided")
        cancelled.set()
        self.assertFalse(decision.on_dispatch_commit())
        [after] = self.store.list_mission_approvals("m")
        self.assertEqual((after.status, after.dispatch_state, after.revoked_reason),
                         (ApprovalStatus.CANCELLED, "revoked", "MISSION_CANCELLED"))
        self.assertEqual((after.decided_by, after.comment, after.decided_at), ("human", "confirmed", before.decided_at))
        detail = server._handle_request(2, "get_mission_detail", {"mission_id": "m"})
        self.assertIsNone(detail["last_unanswered_approval"])
        self.assertIsNone(detail["pending_approval"])

    async def test_old_expired_pending_is_not_an_actionable_approval(self):
        server = self._create_workflow_fixture()
        self.store.create_approval(ApprovalRecord(
            id="old", task_id="t", run_id=None, approval_type=ApprovalType.COMMAND_EXEC,
            risk_level="low", summary="Local command", request_payload={}, mission_id="m",
            mission_generation=1, dispatch_state="pending", operation_summary_sha256="sha",
            deadline_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        ))
        detail = server._handle_request(1, "get_mission_detail", {"mission_id": "m"})
        self.assertIsNone(detail["pending_approval"])
        self.assertEqual(detail["last_unanswered_approval"]["status"], "expired")
        self.assertFalse(self.store.list_mission_summary_rows()[0][1])
        self.assertEqual(self.store.list_mission_approvals("m")[0].status, ApprovalStatus.PENDING)
        scope = dict(mission_id="m", status=ApprovalStatus.CANCELLED, reason="test")
        self.assertFalse(self.store.close_unanswered_mission_approval("old", mission_generation=2,
                         expected_summary_sha256="sha", **scope))
        self.assertFalse(self.store.close_unanswered_mission_approval("old", mission_generation=1,
                         expected_summary_sha256="wrong", **scope))

    async def test_grant_scope_special_and_glob_out_of_workspace_blocked_even_with_always_allow_broker(self) -> None:
        """P1-4: Codex `grantRoot`, `special`, and `glob_pattern` scopes outside workspace MUST be blocked
        by `workspace_boundary_guard` even when the interactive callback would unconditionally APPROVE.
        """
        outside = str((self.root / "outside_dir").resolve())
        callback_invoked = False

        async def always_allow(rec, req, risk):
            nonlocal callback_invoked
            callback_invoked = True
            return AdapterApprovalDecision(approved=True, reason="allow", decided_by="tester")

        broker = ApprovalBroker(
            store=self.store,
            prompt_callback=always_allow,
            authorized_workspace=self.workspace,
        )
        self.assertIn("not exhaustive", SECURITY_BOUNDARY_STATEMENT)

        for label, scope_list in (
            ("grant_root", [outside]),
            ("special_root", ["special:root"]),
            ("special_tmpdir", ["special:tmpdir"]),
            ("glob_escape", ["glob:../**"]),
            ("network_enabled", ["network:enabled"]),
        ):
            req = self._sample_req(
                category="permissions",
                command="git push origin main",
                granted_scope=scope_list,
            )
            risk = assess_approval_risk(req, authorized_workspace=self.workspace)
            self.assertEqual(risk.level, "critical", label)
            self.assertTrue(risk.out_of_workspace, label)

            dec = await broker.handle_request(task_id=f"tsk_{label}", run_id=f"run_{label}", req=req)
            self.assertFalse(dec.approved, label)
            self.assertEqual(dec.decided_by, "workspace_boundary_guard", label)
        self.assertFalse(callback_invoked, "Interactive allow callback MUST NOT be called for out-of-workspace requests!")

    async def test_cli_prompt_refuses_overlapping_stdin_reader_if_previous_still_alive(self) -> None:
        """P1-4: If a previous terminal reader thread did not exit, subsequent prompt fails closed without overlapping stdin."""
        import threading
        from unittest import mock
        import nice.core.approval as apr_mod

        stuck_gate = threading.Event()
        entered = threading.Event()

        def _stuck_reader(prompt_text: str, cancel_event: threading.Event):
            entered.set()
            stuck_gate.wait(timeout=5.0)
            return None

        prompt_fn = apr_mod.build_cli_approval_prompt()
        req = self._sample_req()
        risk = assess_approval_risk(req, authorized_workspace=self.workspace)
        from nice.core.models import ApprovalRecord, ApprovalType

        rec = ApprovalRecord(
            id="apr_stuck",
            task_id="tsk_s",
            run_id="run_s",
            approval_type=ApprovalType.COMMAND_EXEC,
            risk_level="medium",
            summary="stuck test",
            request_payload={},
        )
        try:
            with mock.patch.object(apr_mod, "_read_cancellable_tty_line", side_effect=_stuck_reader):
                t1 = asyncio.create_task(prompt_fn(rec, req, risk))
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                t1.cancel()
                # Patch wait_for timeout down? Actually wait_for is 2.0s; let it time out cleanly while stuck_gate stays unset.
                with self.assertRaises(asyncio.CancelledError):
                    await t1

                # While old reader thread is STILL blocked on stuck_gate, second call MUST fail-closed immediately!
                dec2 = await prompt_fn(rec, req, risk)
                self.assertFalse(dec2.approved)
                self.assertEqual(dec2.decided_by, "cli_stdin_overlap_guard")
        finally:
            stuck_gate.set()

    async def test_concurrent_prompts_are_serialized(self) -> None:
        """P1-4: Concurrent approval prompts must never interleave on stdin."""
        active = 0
        max_concurrent = 0

        async def tracked_cb(rec, req, risk):
            nonlocal active, max_concurrent
            active += 1
            max_concurrent = max(max_concurrent, active)
            await asyncio.sleep(0.08)
            active -= 1
            return AdapterApprovalDecision(approved=True)

        broker = ApprovalBroker(store=self.store, prompt_callback=tracked_cb, authorized_workspace=self.workspace)
        r1, r2 = await asyncio.gather(
            broker.handle_request(task_id="tsk_c1", run_id="r1", req=self._sample_req()),
            broker.handle_request(task_id="tsk_c2", run_id="r2", req=self._sample_req()),
        )
        self.assertTrue(r1.approved and r2.approved)
        self.assertEqual(max_concurrent, 1)


if __name__ == "__main__":
    unittest.main()
