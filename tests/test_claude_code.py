"""Offline Claude Code wire protocol and mixed-provider delivery."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nice.adapters.base import AdapterApprovalDecision, ModelPolicyViolationError, TransportClosedError, WorkspaceIsolationError
from nice.adapters.registry import create_adapter
from nice.config import ModelProfileName, PermissionMode
from nice.core.discovery import discover_claude_models
from tests import test_workflow_phase_c as fixture


FAKES = Path(__file__).resolve().parent / "fakes"


def command(mode):
    return [sys.executable, str(FAKES / "fake_claude_code.py"), mode]


class TestClaudeCode(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.adapter = create_adapter("claude_code", cwd=self.cwd, custom_argv=command("read"))
        self.addAsyncCleanup(self.adapter.close)
        self.events = AsyncMock()
        self.approval = AsyncMock()
        self.dispatch = Mock()

    async def test_discovery_requires_auth_and_handshake_without_prompt(self):
        for mode, status in [("logout", "auth_required"), ("unknown", "auth_unknown"), ("empty", "no_models")]:
            info = await discover_claude_models(self.cwd, custom_argv=command(mode))
            self.assertEqual(info.status, status, info.error)
            self.assertFalse(info.ok or info.models)
        info = await discover_claude_models(self.cwd, custom_argv=command("scan"))
        self.assertTrue(info.ok, info.error)
        self.assertEqual([(m.id, m.supported_reasoning_efforts) for m in info.models],
                         [("sonnet", ("medium", "high")), ("proxy/model", ("off",))])
        self.assertFalse((self.cwd / "unexpected_prompt").exists())

    async def session(self, **kwargs):
        return await self.adapter.open_session(cwd=self.cwd, model_profile=ModelProfileName.CUSTOM,
            native_model="sonnet", reasoning_level=kwargs.pop("level", "high"), **kwargs)

    async def turn(self, prompt, **kwargs):
        return await self.adapter.run_turn(await self.session(), prompt, on_event=self.events,
            on_approval=self.approval, on_before_rpc_send=self.dispatch, **kwargs)

    async def test_invalid_settings_rejected_before_prompt(self):
        with patch.dict(os.environ, NICE_ALLOW_LIVE_MODELS="0"), self.assertRaises(ModelPolicyViolationError):
            await create_adapter("claude_code", cwd=self.cwd, custom_argv=["claude"]).start()
        with self.assertRaises(ModelPolicyViolationError):
            await self.session(level="max")
        with self.assertRaises(WorkspaceIsolationError):
            await self.session(permission_mode=PermissionMode.STRICT_ASK)
        self.assertIsNone(self.adapter.get_transport_identity())

    async def test_stream_final_text_no_duplicates_and_usage(self):
        for prompt in ["你好", "fallback"]:
            self.events.reset_mock()
            result = await self.turn(prompt)
            self.assertEqual(result.text, "已处理")
            self.assertEqual("".join(c.args[0].payload.get("delta", "") for c in self.events.await_args_list), result.text)
            self.assertEqual(result.normalized_usage["total_tokens"], 14)
            self.assertEqual(result.normalized_usage["cached_input_tokens"], 4)
        self.assertEqual(self.dispatch.call_count, 2)
        self.assertEqual((await self.turn("forbidden")).text, "denied")
        self.approval.assert_not_awaited()

    async def test_revoked_decision_returns_deny_without_writing(self):
        adapter = create_adapter("claude_code", cwd=self.cwd, custom_argv=command("workflow"))
        self.addAsyncCleanup(adapter.close)
        commit = Mock(return_value=False)
        self.approval.return_value = AdapterApprovalDecision(True, on_dispatch_commit=commit)
        with patch("nice.adapters.claude_code.verify_isolated_workspace") as verify:
            verify.return_value = Mock(is_isolated_worktree=True, branch="test", repo_common_dir=self.cwd)
            session = await adapter.open_session(cwd=self.cwd, model_profile=ModelProfileName.CUSTOM,
                native_model="sonnet", reasoning_level="high", permission_mode=PermissionMode.STRICT_ASK,
                managed_worktree_root=self.cwd, expected_repo_root=self.cwd)
            result = await adapter.run_turn(session, "write", on_event=self.events, on_approval=self.approval)
        self.assertEqual(result.text, "denied")
        commit.assert_called_once()
        self.assertEqual(self.approval.await_args.args[0].project_file_paths, (str(self.cwd / "app.py"),))
        self.assertFalse((self.cwd / "app.py").exists())

    async def test_incomplete_stream_and_provider_errors(self):
        for prompt in ["short", "blank", "limit"]:
            result = await self.turn(prompt)
            self.assertEqual(result.status, "failed")
            self.assertFalse(result.text)
            self.assertNotIn("SECRET", result.error)
            self.assertEqual(result.rate_limited, prompt == "limit")
        with self.assertRaises(ModelPolicyViolationError):
            await self.turn("wrong")
        with self.assertRaises(TransportClosedError):
            await self.turn("closed")

    async def test_timeout_and_cancel_release_process(self):
        with self.assertRaises(TimeoutError):
            await self.turn("hang", timeout_s=0.1)
        self.assertIsNone(self.adapter.get_transport_identity())
        session = await self.session()
        sent = asyncio.Event()
        task = asyncio.create_task(self.adapter.run_turn(session, "hang", on_event=self.events,
            on_approval=self.approval, on_before_rpc_send=sent.set))
        await asyncio.wait_for(sent.wait(), 2)
        await self.adapter.cancel_turn(session)
        self.assertEqual((await asyncio.wait_for(task, 4)).status, "cancelled")
        self.assertIsNone(self.adapter.get_transport_identity())


class TestClaudeWorkflow(unittest.TestCase):
    setUp = fixture.TestWorkflowPhaseC.setUp
    tearDown = fixture.TestWorkflowPhaseC.tearDown

    def test_claude_write_opencode_review_and_auto_merge(self):
        self.scheduler.custom_argv_by_provider.update({
            "claude_code": command("workflow"),
            "opencode": [sys.executable, str(FAKES / "fake_simple_acp.py"), "review"],
        })
        writer = fixture._node("write", "execute", "Write", provider="claude_code",
                               native_model="sonnet", execution_mode="modify_code")
        reviewer = fixture._node("check", "review", "Review", provider="opencode",
                                 native_model="local/smart", review_target="candidate_diff")
        reviewer["model"]["reasoning_level"] = "high"
        graph = {"format_version": 2, "nodes": [writer, reviewer], "edges": [
            {"edge_id": "review", "source_node_id": "write", "target_node_id": "check"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Mixed", prompt="Set VALUE to 42", workflow=graph,
            workflow_source="auto_route", models_catalog=[
                {**n["model"], "available": True, "supported_reasoning_levels": [n["model"]["reasoning_level"]]}
                for n in (writer, reviewer)],
            gate_commands=[("test", [sys.executable, "-c",
                "from app import VALUE; assert VALUE == 42"])])
        mid = mission.mission_id
        done = asyncio.run(asyncio.wait_for(self.scheduler.run_workflow(mid), 25))
        nodes = self.store.list_latest_workflow_node_runs(mid)
        self.assertEqual(done.status, "completed", [(n.status, n.error_message) for n in nodes])
        self.assertEqual(self.store.list_workflow_candidates(mid)[0].status, "merged")
        self.assertEqual((self.repo / "app.py").read_text().strip(), "VALUE = 42")
        self.assertTrue(self.store.list_mission_approvals(mid))
        self.assertFalse(self.store.list_mission_approvals(mid, pending_only=True))
        self.assertIn(("claude_code", "sonnet"), [(t.provider, t.native_model) for t in self.store.list_node_telemetry(mid)])
