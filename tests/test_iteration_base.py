"""Offline Git tests for selecting a specific unmerged candidate as the next baseline."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

from nice.adapters.base import MissionError
from nice.core.iteration_base import validate_iteration_source
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_candidates import authorize_candidate_protected_paths
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import WorkspaceManager
from test_workflow_phase_c import _formal_code_review, _git_ok, _init_git_repo, _node


class TestIterationBase(unittest.TestCase):
    def setUp(self):
        fixture = self.enterContext(tempfile.TemporaryDirectory(prefix="iteration_"))
        self.repo = Path(fixture) / "repo"
        self.target = _init_git_repo(self.repo)
        self.worktrees = Path(fixture) / "worktrees"
        self.store = NiceStore(Path(fixture) / "store.db")
        self.addCleanup(self.store.close)
        self.scheduler = WorkflowDagScheduler(
            store=self.store,
            workspace_manager=WorkspaceManager(),
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only"),
            require_sandboxed_gates=False,
            worktree_root=self.worktrees,
        )

    def _source(self, *, protected=False, intermediate=False):
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Choices A and B", prompt="Create two independent designs",
            workflow={
                "format_version": 2, "delivery_mode": "candidate",
                "nodes": [
                    _node("impl", "execute", "A", execution_mode="modify_code"),
                    _node("other", "execute", "B", execution_mode="modify_code"),
                ],
                "edges": [],
            },
            gate_commands=[("source", [sys.executable, "-c", "assert 1"])],
        )

        async def execute(msn, node, sources, cwd):
            if node.node_id == "impl" and intermediate:
                (cwd / "shared.txt").write_text("shared", encoding="utf-8")
                _git_ok(cwd, "add", "shared.txt")
                _git_ok(cwd, "commit", "-m", "shared intermediate commit")
            filename = "a.txt" if node.node_id == "impl" else "b.txt"
            (cwd / filename).write_text(filename, encoding="utf-8")
            if node.node_id == "impl" and protected:
                file = cwd / ".github" / "workflows" / "ci.yml"
                file.parent.mkdir(parents=True)
                file.write_text("name: CI\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text=f"Created {filename}")

        run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=execute))
        self.assertEqual(run.status, "paused_for_human" if protected else "completed")
        candidates = {c.node_id: c for c in self.store.list_workflow_candidates(mission.mission_id)}
        return mission, candidates["impl"], candidates["other"], execute

    def _child(self, parent, source, *, graph=None, gate="assert 1"):
        return self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Continue A", prompt="Add one more file",
            workflow=graph or {
                "format_version": 2, "delivery_mode": "candidate",
                "nodes": [_node("impl", "execute", "Write", execution_mode="modify_code")],
                "edges": [],
            },
            target_branch=source["target_branch"],
            parent_mission_id=parent.mission_id,
            iteration={
                "source": source, "target_sha": source["current_target_commit_sha"],
                "high_risk": source["is_high_risk"],
            },
            gate_commands=[("child", [sys.executable, "-c", gate])],
        )[0]

    def _select(self, mission, candidate):
        return validate_iteration_source(
            self.store, self.repo, mission.mission_id, candidate.candidate_id, candidate.candidate_head_sha,
        )

    def test_child_retests_and_reviews_the_selected_cumulative_version(self):
        parent, a, b, execute = self._source(protected=True)
        self.assertTrue(self._select(parent, a)["is_high_risk"])
        authorize_candidate_protected_paths(self.store, parent.mission_id, a.candidate_id, approved=True)
        asyncio.run(self.scheduler.run_workflow(parent.mission_id, node_executor=execute))
        old_a = self.store.get_workflow_candidate(a.candidate_id)
        self.assertTrue(old_a.protected_auth_sha256)
        old_gates = self.store.list_workflow_candidate_gates(a.candidate_id)
        self.assertTrue(old_gates)
        source = self._select(parent, a)
        graph = {
            "format_version": 2, "delivery_mode": "candidate",
            "nodes": [
                _node("plan", "plan", "Plan"),
                _node("impl", "execute", "Write", provider="antigravity",
                      native_model="gemini-4-hydrogen", execution_mode="modify_code"),
                _node("review", "review", "Review", provider="claude_code",
                      native_model="sonnet", review_target="candidate_diff"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "impl"},
                {"edge_id": "e2", "source_node_id": "impl", "target_node_id": "review"},
            ],
        }
        child = self._child(
            parent, source, graph=graph,
            gate="from pathlib import Path; assert Path('a.txt').exists() and Path('child.txt').exists()",
        )
        checked_paths = []

        async def continue_a(msn, node, sources, cwd):
            self.assertTrue((cwd / "a.txt").is_file())
            self.assertFalse((cwd / "b.txt").exists())
            self.assertNotEqual(cwd, Path(a.worktree_path))
            if node.node_id == "plan":
                checked_paths.append(cwd)
                self.assertEqual(_git_ok(cwd, "rev-parse", "HEAD"), a.candidate_head_sha)
                return WorkflowNodeExecutionResult(output_text="Add the requested file to design A.")
            if node.node_id == "impl":
                self.assertEqual(_git_ok(cwd, "rev-parse", "HEAD"), a.candidate_head_sha)
                (cwd / "child.txt").write_text("child", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="Added child.txt")
            checked_paths.append(cwd)
            candidate = self.store.list_workflow_candidates(child.mission_id)[0]
            diff = next(src["output_text"] for src in sources if src.get("kind") == "candidate_diff")
            self.assertIn("a.txt", diff)
            self.assertIn("child.txt", diff)
            self.assertNotIn("b.txt", diff)
            return _formal_code_review(candidate)

        run = asyncio.run(self.scheduler.run_workflow(child.mission_id, node_executor=continue_a))
        self.assertEqual(run.status, "paused_for_human")
        new = self.store.list_workflow_candidates(child.mission_id)[0]
        self.assertEqual(new.target_base_commit_sha, self.target)
        self.assertEqual(new.worktree_start_commit_sha, a.candidate_head_sha)
        self.assertFalse(new.protected_auth_sha256)
        self.assertEqual(json.loads(new.contributing_providers_json), ["codex", "antigravity"])
        self.assertIn(".github/workflows/ci.yml", json.loads(new.protected_paths_touched_json))
        self.assertFalse(self.store.list_workflow_candidate_gates(new.candidate_id))
        self.assertFalse(self.store.list_workflow_candidate_reviews(new.candidate_id))

        authorize_candidate_protected_paths(self.store, child.mission_id, new.candidate_id, approved=True)
        run = asyncio.run(self.scheduler.run_workflow(child.mission_id, node_executor=continue_a))
        self.assertEqual(run.status, "completed")
        self.assertTrue(self.store.list_workflow_candidate_gates(new.candidate_id)[0].passed)
        self.assertEqual(self.store.list_workflow_candidate_reviews(new.candidate_id)[0].verdict, "approved")
        self.assertEqual(len(checked_paths), 2)
        self.assertTrue(all(not path.exists() for path in checked_paths))
        self.assertEqual(self.store.get_workflow_candidate(a.candidate_id), old_a)
        self.assertEqual(self.store.get_workflow_candidate(b.candidate_id), b)
        self.assertEqual(self.store.list_workflow_candidate_gates(a.candidate_id), old_gates)
        self.assertEqual(_git_ok(self.repo, "rev-parse", "main"), self.target)
        self.assertEqual(_git_ok(self.repo, "rev-parse", a.branch_name), a.candidate_head_sha)
        self.assertEqual(_git_ok(self.repo, "rev-parse", b.branch_name), b.candidate_head_sha)

    def test_unrelated_target_advance_requires_rebase_before_worktree_creation(self):
        parent, a, b, _ = self._source()
        frozen = self._select(parent, a)
        child = self._child(parent, frozen)
        self.assertNotEqual(a.candidate_head_sha, b.candidate_head_sha)
        worktrees = _git_ok(self.repo, "worktree", "list", "--porcelain")
        (self.repo / "new-main.txt").write_text("main", encoding="utf-8")
        _git_ok(self.repo, "add", "new-main.txt")
        _git_ok(self.repo, "commit", "-m", "advance main")
        with self.assertRaises(MissionError) as caught:
            self._select(parent, a)
        self.assertEqual(caught.exception.code, "ITERATION_SOURCE_BASE_CHANGED")

        async def no_dispatch(*args):
            self.fail("dispatch must stop if the frozen target moved")

        asyncio.run(self.scheduler.run_workflow(child.mission_id, node_executor=no_dispatch))
        node = self.store.get_workflow_node_run(child.mission_id, "impl")
        self.assertEqual(node.error_code, "ITERATION_SOURCE_BASE_CHANGED")
        self.assertFalse(node.worktree_path)
        self.assertEqual(
            _git_ok(self.repo, "worktree", "list", "--porcelain"),
            worktrees.replace(self.target, _git_ok(self.repo, "rev-parse", "main"), 1),
        )

    def test_historical_commit_can_continue_after_target_moves_inside_its_history(self):
        parent, a, b, _ = self._source(intermediate=True)
        self.store.update_workflow_candidate(a.candidate_id, status="superseded")
        intermediate = _git_ok(self.repo, "rev-parse", f"{a.candidate_head_sha}^")
        _git_ok(self.repo, "merge", "--ff-only", intermediate)
        _git_ok(self.repo, "update-ref", f"refs/heads/{a.branch_name}", b.candidate_head_sha, a.candidate_head_sha)
        with self.assertRaises(MissionError) as caught:
            validate_iteration_source(self.store, self.repo, parent.mission_id, a.candidate_id, b.candidate_head_sha)
        self.assertEqual(caught.exception.code, "ITERATION_SOURCE_STALE")
        child = self._child(parent, self._select(parent, a))

        async def continue_a(msn, node, sources, cwd):
            self.assertEqual(_git_ok(cwd, "rev-parse", "HEAD"), a.candidate_head_sha)
            self.assertTrue((cwd / "a.txt").is_file())
            self.assertFalse((cwd / "b.txt").exists())
            (cwd / "child.txt").write_text("child", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Added child.txt")

        run = asyncio.run(self.scheduler.run_workflow(child.mission_id, node_executor=continue_a))
        self.assertEqual(run.status, "completed")
        new = self.store.list_workflow_candidates(child.mission_id)[0]
        self.assertEqual(new.target_base_commit_sha, intermediate)
        self.assertEqual(new.worktree_start_commit_sha, a.candidate_head_sha)
        self.assertEqual(set(json.loads(new.files_changed_json)), {"a.txt", "child.txt"})
        self.assertEqual(_git_ok(self.repo, "rev-parse", "main"), intermediate)
        self.assertEqual(_git_ok(self.repo, "rev-parse", a.branch_name), b.candidate_head_sha)
