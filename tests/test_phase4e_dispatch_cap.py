"""Offline regression for transactional signed dispatch accounting."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import AsyncMock

from nice.adapters.base import MissionError
from nice.core.budget import BudgetManager, BudgetPolicy
from nice.core.project_policy import build_signed_project_policy, compute_repo_common_dir_sha256
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_candidates import run_candidate_review
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import WorkspaceManager

from test_phase4e_unattended import _future_iso, _init_temp_git_repo, _make_lean_write_graph


class Phase4EDispatchCapTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="nice_p4e_cap_")
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.repo = _init_temp_git_repo(root)
        self.db = root / "state.db"
        self.store = NiceStore(self.db)
        self.addCleanup(self.store.close)
        gates = [("pass", [sys.executable, "-c", "print('pass')"])]
        policy = build_signed_project_policy(
            repo_common_dir_sha256=compute_repo_common_dir_sha256(self.repo),
            target_branch="main", allowed_write_globs=["src/**"],
            gate_commands=gates, max_calls_per_mission=1, expires_at=_future_iso(),
        )
        self.store.create_project_policy(policy)
        self.scheduler = WorkflowDagScheduler(
            store=self.store, workspace_manager=WorkspaceManager(), worktree_root=root / "wts",
            gate_runner=QualityGateRunner(
                sandbox_mode="unsandboxed_test_only", require_network_isolation=False,
            ),
            require_sandboxed_gates=False,
        )
        self.mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Signed dispatch", prompt="Edit src/calc.py",
            workflow=_make_lean_write_graph(), target_branch="main", gate_commands=gates,
            project_policy_id=policy.policy_id,
        )

    def test_project_cap_last_slot_is_atomic_with_budget_lease(self):
        initial = self.store
        other = NiceStore(self.db)
        self.addCleanup(other.close)
        mission = self.mission
        mission_id, generation = mission.mission_id, mission.owner_generation
        budget = BudgetManager(initial, policy=BudgetPolicy(
            max_calls_per_mission=8, reserve_final_review_slot=False,
        ))
        lease_ids = []
        for attempt in (1, 2):
            decision = budget.try_reserve(
                mission_id=mission_id, owner_generation=generation,
                scope_kind="dag_node" if attempt == 1 else "candidate_review",
                node_id="node_implement", candidate_id="" if attempt == 1 else "cand_example",
                provider="antigravity",
            )
            self.assertTrue(decision.allowed, decision.reason_code)
            self.assertIsNotNone(decision.reservation)
            lease_ids.append(decision.reservation.reservation_id)

        self.assertEqual(initial.consume_project_dispatch(
            mission_id, generation, "missing-reservation",
        ), (False, "BUDGET_DISPATCH_REJECTED"))
        self.assertEqual(initial.get_project_calls_used(mission_id), 0)

        ready = Barrier(2, timeout=5)

        def send(store, lease_id):
            ready.wait()
            return store.consume_project_dispatch(mission_id, generation, lease_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [
                executor.submit(send, store, lease_id)
                for store, lease_id in zip((initial, other), lease_ids)
            ]
            decisions = [future.result(timeout=10) for future in results]
        self.assertCountEqual(decisions, [(True, "OK"), (False, "POLICY_CALL_BUDGET_EXHAUSTED")])
        self.assertEqual(other.get_project_calls_used(mission_id), 1)
        for lease_id, (allowed, _) in zip(lease_ids, decisions):
            self.assertEqual(initial.get_budget_reservation(lease_id).status, "dispatched" if allowed else "reserved")

    def test_candidate_panel_does_not_dispatch_after_signed_cap(self):
        mission_id = self.mission.mission_id

        async def implement(_mission, node, _sources, cwd):
            self.assertEqual(node.node_id, "node_implement")
            (cwd / "src" / "calc.py").write_text(
                "def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8",
            )
            return WorkflowNodeExecutionResult(output_text="edited")

        result = asyncio.run(self.scheduler.run_workflow(mission_id, node_executor=implement))
        self.assertEqual(result.status, "paused_for_human")
        candidate, = self.store.list_workflow_candidates(mission_id)
        review = AsyncMock(side_effect=AssertionError("a spent policy must not call the executor"))
        with self.assertRaises(MissionError) as denied:
            asyncio.run(run_candidate_review(
                self.store, self.store.get_mission(mission_id), self.store.get_workflow_run(mission_id),
                candidate.candidate_id, reviewer_provider="codex", reviewer_model="gpt-6.2-sol",
                require_sandboxed_gates=False, review_executor=review,
            ))
        self.assertEqual(denied.exception.code, "POLICY_CALL_BUDGET_EXHAUSTED")
        review.assert_not_awaited()
        self.assertEqual(self.store.get_project_calls_used(mission_id), 1)
