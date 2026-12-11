"""Offline tests for the policy approval revocation/dispatch cut-off."""
import asyncio
import json
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nice.adapters.base import DeferredApprovalReply
from nice.adapters.jsonrpc import JsonRpcStdioTransport
from nice.core.models import ApprovalRecord, ApprovalType, MissionRecord
from nice.core.project_policy import build_signed_project_policy, compute_repo_common_dir_sha256
from nice.core.store import NiceStore


class Phase4EApprovalBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.store = NiceStore(root / "state.db")
        self.addCleanup(self.store.close)
        self.now = datetime.now(timezone.utc)
        self.repo_sha = compute_repo_common_dir_sha256(root / ".git", is_common_dir=True)
        self.policy = self._new_policy()
        self.store.create_mission(MissionRecord(
            mission_id="m", title="title", goal="goal", repo_root=str(root),
            repo_common_dir=str(root / ".git"), target_branch="main",
            base_commit_sha="a" * 40, status="running", owner_generation=1,
        ))
        self.scope = {"mission_id": "m", "mission_generation": 1, "expected_summary_sha256": "summary"}

    def _new_policy(self):
        return self.store.create_project_policy(build_signed_project_policy(
            repo_common_dir_sha256=self.repo_sha, target_branch="main",
            allowed_write_globs=["src/**"], expires_at=(self.now + timedelta(hours=1)).isoformat(),
        ))

    def _binding(self):
        return {
            "require_policy_id": self.policy.policy_id,
            "require_policy_version_sha256": self.policy.policy_version_sha256,
        }

    def _approve(self, approval_id, *, policy=True):
        self.store.create_approval(ApprovalRecord(
            id=approval_id, task_id="t", run_id=None, approval_type=ApprovalType.OTHER,
            risk_level="low", summary="edit", request_payload={}, mission_id="m",
            mission_generation=1, operation_summary_sha256="summary", dispatch_state="pending",
            deadline_at=(self.now + timedelta(minutes=15)).isoformat(),
        ))
        approved = self.store.resolve_mission_approval_atomic(
            approval_id, **self.scope, approved=True,
            decided_by=f"project_policy:{self.policy.policy_id}" if policy else "human",
            **(self._binding() if policy else {}),
        )
        self.assertEqual(approved.dispatch_state, "approved_decided")

    def _state(self, approval_id):
        return next(r.dispatch_state for r in self.store.list_mission_approvals("m") if r.id == approval_id)

    def test_policy_reply_requires_original_binding(self):
        self._approve("missing")
        self._approve("different")
        self.assertFalse(self.store.mark_approval_reply_dispatched("missing", **self.scope))
        self.assertFalse(self.store.mark_approval_reply_dispatched(
            "different", **self.scope, require_policy_id=self.policy.policy_id,
            require_policy_version_sha256="0" * 64,
        ))
        self.assertEqual(self._state("missing"), "revoked")
        self.assertEqual(self._state("different"), "revoked")

    def test_revoke_and_resign_leave_in_flight_receipt_untouched(self):
        self._approve("sent")
        self._approve("queued")
        self._approve("human", policy=False)
        self.assertTrue(self.store.mark_approval_reply_dispatched("sent", **self.scope, **self._binding()))
        self.policy = self._new_policy()
        self.assertEqual(self._state("sent"), "reply_dispatched")
        self.assertEqual(self._state("queued"), "revoked")
        self.assertEqual(self._state("human"), "approved_decided")
        self._approve("revoked")
        self.assertTrue(self.store.revoke_project_policy(self.policy.policy_id))
        self.assertEqual(self._state("revoked"), "revoked")

    def test_dispatch_clock_read_after_transaction_begins(self):
        self._approve("delayed")
        begin = self.store._begin_immediate
        clock = self.now.isoformat()
        def begin_after_deadline():
            nonlocal clock
            begin()
            clock = (self.now + timedelta(minutes=16)).isoformat()
        with patch.object(self.store, "_begin_immediate", begin_after_deadline):
            with patch("nice.core.store.utc_now_iso", side_effect=lambda: clock):
                self.assertFalse(self.store.mark_approval_reply_dispatched(
                    "delayed", **self.scope, **self._binding(),
                ))
        self.assertEqual(self._state("delayed"), "revoked")

class Phase4EApprovalTransportTests(unittest.TestCase):
    def test_only_live_one_shot_commit_can_release_allow(self):
        async def send():
            wire = []
            calls = []

            async def drain():
                pass

            transport = JsonRpcStdioTransport([])
            transport._started = True
            transport._proc = SimpleNamespace(
                returncode=None,
                stdin=SimpleNamespace(is_closing=lambda: False, write=wire.append, drain=drain),
            )

            def commit():
                self.assertTrue(transport._write_lock.locked())
                calls.append("commit")
                return True

            def reply():
                return DeferredApprovalReply({"allowed": True}, commit, {"allowed": False})

            await transport.send_response(1, result=reply(), method="consent")
            transport.server_response_guard = lambda method, params, result: dict(result)
            await transport.send_response(2, result=reply(), method="consent")

            def guard(method, params, result):
                result.consume()
                return result

            transport.server_response_guard = guard
            envelope = reply()
            await transport.send_response(3, result=envelope, method="consent")
            await transport.send_response(4, result=envelope, method="consent")
            self.assertEqual(calls, ["commit"])
            self.assertEqual([json.loads(line)["result"] for line in wire], [
                {"allowed": False}, {"allowed": False}, {"allowed": True}, {"allowed": False},
            ])

        asyncio.run(send())
