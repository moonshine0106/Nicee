"""Offline coverage of the Windows host hint and ACP's unchanged authorization boundary."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.base import AdapterApprovalDecision
from nice.config import ModelProfileName, PermissionMode
from nice.core.approval import ApprovalBroker
from nice.core.models import MissionRecord
from nice.core.workflow_graph import WorkflowNodeModel, WorkflowNodeSpec
from nice.core.workflow_scheduler import _build_node_prompt, _registered_windows_node_version


class NodeInventoryTests(unittest.TestCase):
    def test_fixed_machine_registry_value_is_data_not_a_command(self):
        registry = MagicMock()
        registry.REG_SZ = 1
        registry.KEY_QUERY_VALUE, registry.KEY_WOW64_64KEY = 1, 256
        with patch.dict("sys.modules", winreg=registry):
            for raw, kind, expected in [
                ("24.19.0", 1, "24.19.0"), ("24.19.0\nother text", 1, None),
                ("24.19.0", 2, None), (24, 1, None), ("", 1, None),
            ]:
                with self.subTest(raw=raw, kind=kind):
                    registry.QueryValueEx.return_value = (raw, kind)
                    self.assertEqual(_registered_windows_node_version(), expected)
                    registry.OpenKey.assert_called_with(registry.HKEY_LOCAL_MACHINE, r"SOFTWARE\Node.js", 0, 257)
                    registry.QueryValueEx.assert_called_with(registry.OpenKey.return_value.__enter__.return_value, "Version")
            registry.OpenKey.side_effect = PermissionError()
            self.assertIsNone(_registered_windows_node_version())

    def test_hint_is_scoped_and_distinguishes_inventory_from_runtime(self):
        mission = MissionRecord("m", "Title", "Goal", "", "", "main", "abc", "running")
        node = WorkflowNodeSpec("n", "execute", "Make change",
                                WorkflowNodeModel("antigravity", "gemini-4-hydrogen", "high"), execution_mode="modify_code")
        with patch("nice.core.workflow_scheduler.sys.platform", "win32"), patch(
            "nice.core.workflow_scheduler._registered_windows_node_version", return_value="24.19.0"
        ) as read:
            prompt = _build_node_prompt(mission, node, [])
            self.assertIn("安装登记中的 Node.js 版本为 24.19.0", prompt)
            self.assertIn("不代表当前工作树的 PATH", prompt)
            self.assertIn("正常审批", prompt)
            read.return_value = None
            self.assertIn("安装登记版本未知", _build_node_prompt(mission, node, []))
            for other in (replace(node, model=replace(node.model, provider="codex")),
                          replace(node, kind="plan"), replace(node, execution_mode="answer")):
                self.assertNotIn("安装登记", _build_node_prompt(mission, other, []))
            with patch("nice.core.workflow_scheduler.sys.platform", "linux"):
                self.assertNotIn("安装登记", _build_node_prompt(mission, node, []))
            self.assertEqual(read.call_count, 2)


class AcpShellBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_shell_request_is_not_a_host_inventory_probe(self):
        human = AsyncMock(return_value=AdapterApprovalDecision(approved=False, decided_by="human"))
        broker = ApprovalBroker(prompt_callback=human)

        async def check(req):
            return await broker.handle_mission_request(
                req=req, mission_id="m", mission_generation=1, task_id="t", run_id="r",
                authorized_workspace=Path.cwd(), acp_stage3_guard=True,
            )

        adapter = AntigravityAdapter()
        state = SimpleNamespace(profile=ModelProfileName.HYDROGEN, on_event=AsyncMock(),
                                on_approval=check, session=SimpleNamespace(permission_mode=PermissionMode.STRICT_ASK))
        adapter._active_turns["s"] = state
        options = [{"optionId": "yes", "kind": "allow_once"}, {"optionId": "no", "kind": "reject_once"}]
        with patch.object(adapter, "_is_session_drifted", return_value=False):
            for command in ("node -v", "node --version", "npm test", ".\\node.exe -v"):
                params = {"sessionId": "s", "options": options, "toolCall": {
                    "name": "run_command", "kind": "execute", "rawInput": {"CommandLine": command},
                }}
                reply = await adapter._on_server_request(1, "session/request_permission", params)
                self.assertEqual(reply["outcome"]["optionId"], "no")
                self.assertEqual(human.await_args.args[1].command, command)
            self.assertEqual(human.await_count, 4)
            state.session.permission_mode = PermissionMode.READ_ONLY
            params["toolCall"]["rawInput"]["CommandLine"] = "node -v"
            reply = await adapter._on_server_request(2, "session/request_permission", params)
            self.assertEqual(reply["outcome"]["optionId"], "no")
            self.assertEqual(human.await_count, 4)
