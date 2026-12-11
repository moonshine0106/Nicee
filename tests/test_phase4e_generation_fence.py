import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nice.core.store import NiceStore
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import WorkspaceManager
from test_phase4e_unattended import _init_temp_git_repo, _make_lean_write_graph


class Phase4EGenerationFenceTests(unittest.TestCase):
    def _setup(self, root):
        repo = _init_temp_git_repo(root)
        store = NiceStore(root / "state.db")
        self.addCleanup(store.close)
        scheduler = WorkflowDagScheduler(
            store=store, workspace_manager=WorkspaceManager(), worktree_root=root / "wts",
        )
        mission, _ = scheduler.create_workflow_mission(
            repo_root=repo, title="Generation transfer", prompt="Edit src/calc.py",
            workflow=_make_lean_write_graph(), target_branch="main",
        )
        return store, scheduler, mission

    def test_adapter_from_previous_owner_cannot_request_approval_or_finish_node(self):
        td = self.enterContext(tempfile.TemporaryDirectory(prefix="nice_p4e_apr_epoch_"))
        store, scheduler, mission = self._setup(Path(td))
        decisions = []

        class LocalProtocol:
            def __init__(self, **kwargs):
                pass

            async def open_session(self, **kwargs):
                return SimpleNamespace(native_session_id="offline", resumed=False)

            async def run_turn(self, handle, prompt, **kwargs):
                kwargs["on_before_rpc_send"]()
                store.advance_mission_generation(mission.mission_id, expected_generation=mission.owner_generation)
                decisions.append(await kwargs["on_approval"](SimpleNamespace()))
                raise RuntimeError("offline turn ended after transfer")

            async def close(self, **kwargs):
                pass

        broker = AsyncMock()
        with (
            patch("nice.core.workflow_scheduler.create_adapter", return_value=LocalProtocol()),
            patch.object(scheduler.approval_broker, "handle_mission_request", broker),
        ):
            result = asyncio.run(scheduler.run_workflow(mission.mission_id))
        broker.assert_not_awaited()
        self.assertEqual(len(decisions), 1)
        self.assertFalse(decisions[0].approved)
        self.assertEqual(decisions[0].reason, "STALE_MISSION_GENERATION")
        self.assertEqual(result.status, "running")
        node = store.get_workflow_node_run(mission.mission_id, "node_implement")
        self.assertEqual(node.status, "running")

    def test_transfer_at_completion_cas_does_not_finish_or_cancel_successor(self):
        td = self.enterContext(tempfile.TemporaryDirectory(prefix="nice_p4e_complete_epoch_"))
        store, scheduler, mission = self._setup(Path(td))
        for node in store.list_latest_workflow_node_runs(mission.mission_id):
            store.update_workflow_node_run(
                mission.mission_id, node.node_id, attempt_no=node.attempt_no, status="completed",
            )
        complete = store.complete_workflow_run_if_all_nodes_completed

        def transfer_then_complete(*args, **kwargs):
            store.advance_mission_generation(mission.mission_id, expected_generation=mission.owner_generation)
            return complete(*args, **kwargs)

        with patch.object(store, "complete_workflow_run_if_all_nodes_completed", side_effect=transfer_then_complete):
            result = asyncio.run(scheduler.run_workflow(mission.mission_id))
        self.assertEqual(result.status, "running")
        successor = store.get_mission(mission.mission_id)
        self.assertEqual(successor.owner_generation, mission.owner_generation + 1)
        self.assertEqual(successor.status, "running")
        self.assertEqual(
            store.cancel_workflow_run_if_active(mission.mission_id, expected_generation=mission.owner_generation),
            ("stale_generation", 0),
        )


if __name__ == "__main__":
    unittest.main()
