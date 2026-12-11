"""Offline policy merge must consume the same durable evidence it authorized."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

from nice.adapters.base import MissionError
from nice.core.project_policy import build_signed_project_policy, compute_repo_common_dir_sha256
from nice.core.store import NiceStore
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import WorkspaceManager, get_branch_head_sha
from tests.strict_gate_fixture import FixtureStrictGate
from test_phase4e_unattended import _future_iso, _init_temp_git_repo, _make_lean_write_graph


class Phase4EMergeBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = _init_temp_git_repo(self.root)
        self.store = NiceStore(self.root / "state.db")
        self.addCleanup(self.store.close)
        self.gates = [("ok_gate", [sys.executable, "-c", "print('checks passed')"])]
        self.policy = self.store.create_project_policy(build_signed_project_policy(
            repo_common_dir_sha256=compute_repo_common_dir_sha256(self.repo),
            target_branch="main", allowed_write_globs=["src/**"], gate_commands=self.gates,
            auto_merge_local=True, expires_at=_future_iso(),
        ))
        self.scheduler = WorkflowDagScheduler(
            store=self.store, workspace_manager=WorkspaceManager(),
            gate_runner=FixtureStrictGate(),
            require_sandboxed_gates=False, worktree_root=self.root / "wts",
        )
        self.service = self.scheduler.merge_service
        self.mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Merge evidence test", prompt="Edit src/calc.py",
            workflow=_make_lean_write_graph(), target_branch="main", gate_commands=self.gates,
            project_policy_id=self.policy.policy_id,
        )

        async def executor(mission, node, sources, cwd):
            if node.node_id == "node_implement":
                (cwd / "src" / "calc.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="edited")
            diff = next(s["output_text"] for s in sources if s.get("kind") == "candidate_diff")
            payload = {
                "verdict": "REVIEW_PASS", "approved": True, "blocking_issues": [],
                "reviewed_base_sha": re.search(r"^Base SHA:\s*([0-9a-f]{40})$", diff, re.M)[1],
                "reviewed_head_sha": re.search(r"^Head SHA:\s*([0-9a-f]{40})$", diff, re.M)[1],
                "full_diff_reviewed": True,
            }
            return WorkflowNodeExecutionResult(
                output_text=json.dumps(payload), output_json=payload, review_verdict="approved",
            )

        with patch.object(self.service, "execute_policy_auto_merge", side_effect=MissionError(
            "TEST_HOLD_DELIVERY", "pause before delivery",
        )):
            asyncio.run(self.scheduler.run_workflow(self.mission.mission_id, node_executor=executor))
        self.candidate = self.store.list_workflow_candidates(self.mission.mission_id)[-1]
        self.assertEqual(self.candidate.status, "ready_to_merge")

    def _merge(self, **kwargs):
        return self.service.execute_policy_auto_merge(
            self.mission.mission_id, self.candidate.candidate_id, policy_id=self.policy.policy_id,
            policy_version_sha256=self.policy.policy_version_sha256, **kwargs,
        )

    def test_unchanged_evidence_can_land(self):
        old_tip = get_branch_head_sha(self.repo, "main")
        result = self._merge()
        self.assertEqual(result.status, "merged")
        self.assertNotEqual(get_branch_head_sha(self.repo, "main"), old_tip)

    def test_replacement_valid_receipt_requires_a_new_authorization(self):
        old_tip = get_branch_head_sha(self.repo, "main")
        old = self.service.validate_candidate_merge_preconditions(self.mission.mission_id, self.candidate.candidate_id)
        new_id = "receipt_second_approved"
        stamp = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()

        def finish_second_review(_auth):
            receipt = replace(
                old["receipt"], receipt_id=new_id, review_run_id="wfrev_full_second_approved",
                created_at=stamp, updated_at=stamp,
            )
            self.store.create_review_receipt(receipt)
            self.store.add_workflow_candidate_review(replace(
                old["review_evidence"], receipt_id=new_id, evidence_id="second_approved_evidence",
                created_at=stamp, updated_at=stamp,
            ))
            live = self.service.validate_candidate_merge_preconditions(
                self.mission.mission_id, self.candidate.candidate_id,
            )
            self.assertEqual(live["receipt"].receipt_id, new_id)

        with self.assertRaises(MissionError) as raised:
            self._merge(approval_id="stale_approval", before_executing_git_hook=finish_second_review)
        self.assertEqual(raised.exception.code, "POLICY_MERGE_AUTHORIZATION_DENIED")
        self.assertEqual(get_branch_head_sha(self.repo, "main"), old_tip)
        self.assertNotEqual(self.store.get_workflow_merge_authorization("stale_approval").status, "executing_git")
        authorization = self._merge(approval_id="fresh_approval")
        self.assertEqual(authorization.receipt_id, new_id)
        self.assertEqual(authorization.status, "merged")

    def test_latest_matching_review_can_request_changes(self):
        old_tip = get_branch_head_sha(self.repo, "main")
        old = self.service.validate_candidate_merge_preconditions(self.mission.mission_id, self.candidate.candidate_id)
        stamp = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        self.store.create_review_receipt(replace(
            old["receipt"], receipt_id="revision_receipt", review_run_id="wfrev_full_revision_requested",
            verdict="REVIEW_FAIL", status="rejected", created_at=stamp, updated_at=stamp,
        ))
        self.store.add_workflow_candidate_review(replace(
            old["review_evidence"], receipt_id="revision_receipt",
            verdict="changes_requested", evidence_id="revision_requested",
            created_at=stamp, updated_at=stamp,
        ))
        with self.assertRaises(MissionError) as raised:
            self._merge()
        self.assertEqual(raised.exception.code, "L3_REVIEW_EVIDENCE_INVALID")
        self.assertEqual(get_branch_head_sha(self.repo, "main"), old_tip)
