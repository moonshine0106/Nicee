"""End-to-end version selection through the desktop worker without live accounts."""
import asyncio
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from nice.adapters.base import MissionError
from nice.core.candidate_acceptance import load_checklist, mock_results
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import WorkspaceManager, get_branch_head_sha
from nice.desktop_workflow_worker import WorkflowWorkerServer
from test_iteration_routes import _competition
from test_workflow_phase_c import _formal_code_review, _formal_plan_review, _init_git_repo


class IterationWorkerTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="itworker_")))
        self.repo = self.folder / "repo"
        self.head = _init_git_repo(self.repo)
        self.db = self.folder / "tasks.db"
        self.bind()

    def bind(self):
        self.store = NiceStore(self.db)
        self.addCleanup(self.store.close)
        self.scheduler = WorkflowDagScheduler(
            store=self.store, workspace_manager=WorkspaceManager(),
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only"),
            require_sandboxed_gates=False, worktree_root=self.folder / "worktrees")
        self.worker = WorkflowWorkerServer(state_root=self.folder, in_stream=io.BytesIO(), out_stream=io.BytesIO(),
                                           default_mock_mode=True, enable_live_discovery=False)
        self.worker._store, self.worker._dag_scheduler = self.store, self.scheduler
        self.worker._bound_repo_root = self.repo
        self.worker._bound_workspace_handle = "w_1"

    def rpc(self, method, **args):
        return self.worker._handle_request(1, method, dict(workspace_handle="w_1", **args))

    async def execute(self, mission, node, sources, cwd):
        if node.kind == "plan":
            criteria = getattr(self, "criteria_by_mission", {}).get(mission.mission_id, ["支持夜间模式", "保留阅读位置"])
            return WorkflowNodeExecutionResult(output_text="方案", output_json={"acceptance_criteria": criteria})
        if node.kind == "execute":
            if mission.mission_id == self.mid:
                (cwd / "theme.txt").write_text(node.node_id)
            else:
                self.assertEqual((cwd / "theme.txt").read_text(), "variant_b")
                (cwd / "new.txt").write_text("second version")
            return WorkflowNodeExecutionResult(output_text="done")
        if node.review_target == "plan":
            return _formal_plan_review(sources)
        version = next(c for c in self.store.list_workflow_candidates(mission.mission_id)
                       if c.node_id == node.node_id.removesuffix("_review") or mission.mission_id != self.mid)
        checklist = load_checklist(self.store, self.store.get_workflow_run(mission.mission_id), version)
        data = json.loads(_formal_code_review(version).output_text)
        data["acceptance_results"] = mock_results(checklist.items)
        return WorkflowNodeExecutionResult(output_text=json.dumps(data))

    def test_unmerged_b_preview_recheck_launch_and_reopen(self):
        parent, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="阅读器", prompt="做两套主题，保留阅读位置", workflow=_competition(),
            gate_commands=[("test", [sys.executable, "-c", "assert 1"])],
            serial=True, require_acceptance=True, mock_mode=True)
        self.mid = parent.mission_id
        run = asyncio.run(self.scheduler.run_workflow(self.mid, node_executor=self.execute))
        self.assertEqual(run.status, "completed", [(n.node_id, n.error_message) for n in self.store.list_workflow_node_runs(self.mid)])
        versions = self.store.list_workflow_candidates(self.mid)
        self.assertEqual(len(versions), 2)
        b = next(c for c in versions if c.node_id == "variant_b")
        self.assertEqual(b.status, "ready_to_merge")
        args = dict(mission_id=self.mid, owner_generation=parent.owner_generation, request="修复主题按钮的点击区域")
        ref = dict(candidate_id=b.candidate_id, candidate_head_sha=b.candidate_head_sha)
        choice = dict(source=ref, policies={})
        def preview():
            return self.rpc("preview_iteration", **args, iteration=choice)
        with self.assertRaises(MissionError):
            self.rpc("preview_iteration", **args, iteration=dict(source={**ref, "candidate_head_sha": self.head}))
        with patch.object(self.worker, "_spawn_dag_mission_task") as launch:
            first = preview()
            self.assertEqual(first["recommended"], "fix")
            self.assertEqual([i["previous_status"] for i in first["requirements"]], ["passed", "passed"])
            choice["policies"] = {first["requirements"][-1]["id"]: "flexible"}
            with self.assertRaises(MissionError):
                self.rpc("continue_wish", **args, iteration=dict(choice, route="auto", token=first["token"]))
            launch.assert_not_called()
            self.assertEqual(len(self.store.list_missions()), 1)
            confirmed = preview()
            result = self.rpc("continue_wish", **args, iteration=dict(choice, route="auto", token=confirmed["token"]))
            launch.assert_called_once()
        wf = result["workflow_run"]
        self.assertEqual(wf["status"], "running")  # pending confirmation on the parent cannot deadlock its own continuation.
        self.assertEqual(wf["iteration"]["route"], "fix")
        self.assertEqual(wf["iteration"]["requirements"][-1]["policy"], "flexible")
        self.assertNotIn("template", wf["iteration"])
        self.assertEqual(wf["snapshot"]["delivery_mode"], "confirm")
        child = wf["mission_id"]
        finished = asyncio.run(self.scheduler.run_workflow(child, node_executor=self.execute))
        self.assertEqual(finished.status, "completed", [(n.node_id,n.error_message) for n in self.store.list_workflow_node_runs(child)])
        self.assertEqual(get_branch_head_sha(self.repo,"main"), self.head)
        self.assertEqual(self.store.list_workflow_candidates(self.mid), versions)
        self.store.close()
        self.bind()
        loaded = self.rpc("get_mission_detail", mission_id=child)
        version, = loaded["workflow_run"]["candidates"]
        self.assertEqual(version["worktree_start_commit_sha"], b.candidate_head_sha)
        self.assertEqual(set(version["files_changed"]), {"theme.txt", "new.txt"})
        self.assertTrue(version["ready_to_merge"])
        history = self.rpc("list_missions")["missions"]
        entry = next(m for m in history if m["mission_id"] == child)
        self.assertEqual((entry["source_node"],entry["source_sha"],entry["parent_mission_id"],entry["goal"]),
                         ("variant_b",b.candidate_head_sha,self.mid,args["request"]))
        self.assertEqual(len(history),2)

    def test_compound_wish_replacement_preview_freezes_requirements_after_manual_override(self):
        original = "做一个骑行动画，背景是白天，可以调节速度"
        parent, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="骑行动画", prompt=original, workflow=_competition(),
            gate_commands=[("test", [sys.executable, "-c", "assert 1"])],
            serial=True, require_acceptance=True, mock_mode=True)
        self.mid = parent.mission_id
        self.criteria_by_mission = {self.mid: [original]}
        run = asyncio.run(self.scheduler.run_workflow(self.mid, node_executor=self.execute))
        self.assertEqual(run.status, "completed")
        source = next(c for c in self.store.list_workflow_candidates(self.mid) if c.node_id == "variant_b")
        args = dict(mission_id=self.mid, owner_generation=parent.owner_generation, request="改成夜晚，加上路灯和星星")
        ref = dict(candidate_id=source.candidate_id, candidate_head_sha=source.candidate_head_sha)
        first = self.rpc("preview_iteration", **args, iteration=dict(source=ref, policies={}))
        auto = {item["requirement"]: item for item in first["requirements"]}
        self.assertEqual(auto["背景是白天"]["policy"], "flexible")
        self.assertEqual(auto["可以调节速度"]["policy"], "keep")
        self.assertEqual(auto["可以调节速度"]["previous_status"], "unverified")
        self.assertEqual([item["requirement"] for item in first["new_requirements"]], ["背景是夜晚", "加上路灯和星星"])

        choice = dict(source=ref, policies={auto["背景是白天"]["id"]: "keep"})
        final = self.rpc("preview_iteration", **args, iteration=choice)
        with patch.object(self.worker, "_spawn_dag_mission_task") as launch:
            with self.assertRaises(MissionError) as stale:
                self.rpc("continue_wish", **args, iteration=dict(choice, route="auto", token=first["token"]))
            self.assertEqual(stale.exception.code, "ITERATION_CHANGED")
            launch.assert_not_called()
            result = self.rpc("continue_wish", **args, iteration=dict(choice, route="auto", token=final["token"]))
        details = result["workflow_run"]
        self.assertEqual(details["iteration"]["requirements"], final["requirements"])
        self.assertEqual(details["iteration"]["new_requirements"], final["new_requirements"])
        child = self.store.get_mission(details["mission_id"])
        self.assertIn("加上路灯和星星", child.goal)
        self.assertNotIn("夜晚", child.goal)
