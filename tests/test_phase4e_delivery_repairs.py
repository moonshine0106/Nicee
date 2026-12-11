import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from nice.core.project_policy import build_signed_project_policy, compute_repo_common_dir_sha256
from nice.core.store import NiceStore
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import WorkspaceManager, get_branch_head_sha
from test_phase4e_unattended import _future_iso, _init_temp_git_repo, _make_lean_write_graph


class Phase4EDeliveryRepairTests(unittest.TestCase):
    def test_completed_write_nodes_do_not_imply_a_delivered_candidate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_delivery_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            head = get_branch_head_sha(repo, "main")
            store = NiceStore(root / "state.db")
            try:
                gates = [("test", ["python", "-c", "print('ok')"])]
                policy = build_signed_project_policy(
                    repo_common_dir_sha256=compute_repo_common_dir_sha256(repo),
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=gates,
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(policy)
                scheduler = WorkflowDagScheduler(
                    store=store, workspace_manager=WorkspaceManager(), worktree_root=root / "wts",
                )
                mission, _ = scheduler.create_workflow_mission(
                    repo_root=repo, title="Undelivered write", prompt="Edit src/calc.py",
                    workflow=_make_lean_write_graph(), target_branch="main", gate_commands=gates,
                    project_policy_id=policy.policy_id,
                )
                for node in store.list_latest_workflow_node_runs(mission.mission_id):
                    store.update_workflow_node_run(
                        mission.mission_id, node.node_id, attempt_no=node.attempt_no, status="completed",
                    )
                executor = Mock(side_effect=AssertionError("no node should rerun"))
                result = asyncio.run(scheduler.run_workflow(mission.mission_id, node_executor=executor))
                self.assertEqual(result.status, "paused_for_human")
                self.assertEqual(
                    store.get_mission(mission.mission_id).pause_reason, "POLICY_AUTO_MERGE_NO_UNIQUE_DELIVERABLE",
                )
                self.assertEqual(
                    scheduler._sync_workflow_pause_status_after_node_action(mission.mission_id), "paused_for_human",
                )
                self.assertEqual(get_branch_head_sha(repo, "main"), head)
                self.assertNotIn(mission.mission_id, scheduler._active_node_tasks)
                executor.assert_not_called()
            finally:
                store.close()
