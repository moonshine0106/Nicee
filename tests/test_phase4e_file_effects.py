"""Benign file-operation fixtures only: uncertain native shapes must remain manual."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nice.adapters.antigravity import _complete_acp_file_paths
from nice.adapters.base import AdapterApprovalDecision, PermissionMode
from nice.adapters.codex import CodexAdapter
from nice.core.project_policy import build_signed_project_policy, evaluate_policy_approval_request
from test_phase4e_unattended import _future_iso


class FileEffectTests(unittest.TestCase):
    def test_direct_and_event_only_approval_require_complete_typed_effects(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            policy = build_signed_project_policy(
                repo_common_dir_sha256="a"*64, target_branch="main", allowed_write_globs=["src/**"],
                expires_at=_future_iso(),
            )
            async def check(params, item=None, invalidate=False):
                captured = []
                async def on_approval(req):
                    captured.append(req)
                    return AdapterApprovalDecision(approved=False)
                state = SimpleNamespace(thread_id="thread", turn_id="turn", item_paths={}, item_policy_paths={},
                    command_strings={}, session=SimpleNamespace(permission_mode=PermissionMode.STRICT_ASK),
                    on_event=AsyncMock(), on_approval=on_approval)
                adapter = SimpleNamespace(_match_active_turn=lambda *_: state, _is_thread_drifted=lambda _:False,
                    _record_side_effect=AsyncMock())
                if item is not None:
                    await CodexAdapter._on_notification(adapter, "item/started", {"item":item})
                if invalidate:
                    await CodexAdapter._on_notification(adapter, "item/fileChange/patchUpdated", {"itemId":"item"})
                await CodexAdapter._on_server_request(adapter, 1, "item/fileChange/requestApproval", params)
                req = captured[0]
                return evaluate_policy_approval_request(req, worktree_root=root, policy=policy)[0], req.target_paths

            update = {"path":"src/note.txt", "kind":{"type":"update", "movePath":None}, "diff":"@@ note @@"}
            moved = {"path":"src/note.txt", "kind":{"type":"update", "movePath":"src/renamed.txt"}}
            item = lambda changes: {"id":"item", "type":"fileChange", "status":"inProgress", "changes":changes}
            event_ref = {"itemId":"item"}
            self.assertEqual(asyncio.run(check({"changes":[update]}))[0], "allow")
            self.assertEqual(asyncio.run(check(event_ref, item([update])))[0], "allow")
            for params, event, invalidated in (
                ({"changes":[moved]},None,False), (event_ref,item([moved]),False),
                ({"changes":[dict(update, otherPath="src/other.txt")]},None,False),
                ({"changes":[update], "patch":"*** Move to: src/renamed.txt"},None,False),
                (event_ref,item([update]),True),
                ({"itemId":"item", "changes":[update]},item([moved]),False),
                ({"path":"src/note.txt"},None,False),
                ({"cwd":str(root / "nested"),"changes":[update]},None,False),
            ):
                with self.subTest(params=params, event=event, invalidated=invalidated):
                    self.assertEqual(asyncio.run(check(params,event,invalidated))[0], "prompt_human")
            action, paths = asyncio.run(check(event_ref,item([moved])))
            self.assertEqual(set(paths), {"src/note.txt","src/renamed.txt"})

    def test_acp_requires_a_known_single_file_tool(self):
        normal = {"name":"write_to_file","kind":"edit","rawInput":{"TargetFile":"src/note.txt","CodeContent":"hello"}}
        self.assertEqual(_complete_acp_file_paths(normal, ["src/note.txt"]), ("src/note.txt",))
        self.assertIsNone(_complete_acp_file_paths(dict(normal, name="move_file"), ["src/note.txt"]))
        self.assertIsNone(_complete_acp_file_paths(dict(normal, rawInput={"TargetFile":"src/note.txt","other":"src/new.txt"}), ["src/note.txt"]))
