"""Real candidate/SQLite integration: honest, human-only single-provider L3 receipts."""
import asyncio
from dataclasses import replace
import hashlib
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nice.adapters.base import MissionError, TurnResult
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.desktop_workflow_worker import _serialize_workflow_candidates_dto
from nice.core import workflow_candidates as candidates
from nice.core.workflow_scheduler import WorkflowNodeExecutionResult
from tests import test_workflow_phase_c as fixture


class TestSingleProviderReviews(unittest.TestCase):
    setUp = fixture.TestWorkflowPhaseC.setUp
    tearDown = fixture.TestWorkflowPhaseC.tearDown

    def test_segmented_automatic_review_and_merge(self):
        self._large_diff(False)

    def test_segmented_review_wrong_last_digest_does_not_land(self):
        self._large_diff(True)

    def test_final_checkpoint_resumes_delivery_without_another_model_call(self):
        self._large_diff(False, checkpoint=True)

    def _large_diff(self, corrupt, *, checkpoint=False):
        graph = {"format_version": 2, "nodes": [
            fixture._node("write", "execute", "Write", native_model="gpt-6.2-sol", execution_mode="modify_code"),
            fixture._node("verify", "review", "Review", provider="antigravity",
                          native_model="gemini-4-hydrogen", review_target="candidate_diff", pause_after_complete=checkpoint),
        ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "verify"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Large diff", prompt="Edit app.py", workflow=graph,
            require_acceptance=True,
            workflow_source="auto_route", gate_commands=[("test", [sys.executable, "-c", "pass"])],
        )
        parts = []

        async def write(m, spec, sources, cwd, *, on_before_dispatch, **kwargs):
            self.assertEqual(spec.node_id, "write")
            on_before_dispatch()
            (cwd / "app.py").write_text("# large sample\n" * 12000 + "# last line\n", encoding="utf8")
            return WorkflowNodeExecutionResult(output_text="edited")

        async def review(handle, prompt, *, on_before_rpc_send, **kwargs):
            on_before_rpc_send()
            candidate, = self.store.list_workflow_candidates(mission.mission_id)
            part = prompt.split("Diff part:\n", 1)[1]
            digest = hashlib.sha256(part.encode()).hexdigest()
            self.assertIn(digest, prompt)
            parts.append(part)
            result = json.loads(fixture._formal_code_review(candidate).output_text)
            self.assertIn("acceptance_results", prompt)
            if len(parts) == 1:
                result["acceptance_results"] = [{
                    "requirement": "Edit app.py", "status": "passed", "evidence": "app.py contains the new sample",
                    "verification": "Read the first diff part",
                }]
            result["part_sha256"] = "bad" if corrupt and len(parts) > 1 else digest
            return TurnResult(provider=Provider.ANTIGRAVITY, model_profile=ModelProfileName.CUSTOM,
                              native_session_id="fake", status="completed", text=json.dumps(result), duration_s=0.1)

        adapter = SimpleNamespace(open_session=AsyncMock(return_value=SimpleNamespace(native_session_id="fake")),
                                  run_turn=AsyncMock(side_effect=review), close=AsyncMock())
        with patch.object(self.scheduler, "_execute_node_with_real_adapter", side_effect=write), \
             patch.object(candidates, "create_adapter", return_value=adapter):
            done = asyncio.run(self.scheduler.run_workflow(mission.mission_id))
        node = self.store.get_workflow_node_run(mission.mission_id, "verify")
        if checkpoint:
            self.assertEqual(done.status, "paused_for_human")
            self.assertEqual(node.status, "awaiting_human")
            self.assertEqual(self.store.list_workflow_candidates(mission.mission_id)[0].status, "ready_to_merge")
            result = self.scheduler.confirm_node_checkpoint(
                mission.mission_id, "verify", action="continue", expected_generation=mission.owner_generation,
                expected_attempt_no=node.attempt_no,
            )
            self.assertTrue(result["should_resume"], result)
            executor = AsyncMock(side_effect=AssertionError("completed nodes must not rerun"))
            done = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=executor))
            executor.assert_not_awaited()
        self.assertEqual(len(parts), 2, [(n.status, n.error_message) for n in self.store.list_latest_workflow_node_runs(mission.mission_id)])
        self.assertIn("# last line", parts[-1])
        candidate, = self.store.list_workflow_candidates(mission.mission_id)
        reviews = self.store.list_workflow_candidate_reviews(candidate.candidate_id)
        self.assertEqual(len([r for r in self.store.list_budget_reservations(mission.mission_id)
                              if r.scope_kind == "candidate_review"]), 2)
        if corrupt:
            self.assertEqual(node.error_code, "FORMAL_REVIEW_REQUIRED")
            self.assertFalse(reviews)
            self.assertEqual(candidate.status, "active")
        else:
            self.assertEqual(done.status, "completed", node.error_message)
            self.assertEqual(candidate.status, "merged")
            receipt = self.store.get_review_receipt(reviews[0].receipt_id)
            self.assertTrue(receipt.full_diff_reviewed)
            self.assertEqual(json.loads(receipt.verdict_raw)["acceptance_results"][0]["requirement"], "Edit app.py")
            self.assertEqual(hashlib.sha256("".join(parts).encode()).hexdigest(), receipt.diff_sha256)

    def test_protected_truncated_same_provider_review_can_land_only_through_human_path(self):
        graph = {"format_version": 2, "nodes": [
            fixture._node("impl", "execute", "Implement", provider="opencode", native_model="open/model",
                          execution_mode="modify_code"),
        ], "edges": []}
        mission, wf = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Manual L3", prompt="Add a CI fixture", workflow=graph, mock_mode=True,
            models_catalog=[{"provider": "opencode", "native_model": "open/model", "available": True}],
            gate_commands=[("test", [sys.executable, "-c", "pass"])],
        )
        self.assertEqual(candidates.frozen_manual_review_provider(wf), "opencode")

        async def write_node(mission, node, sources, cwd):
            p = cwd / ".github" / "workflows" / "demo.yml"
            p.parent.mkdir(parents=True)
            p.write_text("name: smoke\n" + "# sample line\n" * 12000 + "# final line\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Added a synthetic CI fixture")

        asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=write_node))
        candidate, = self.store.list_workflow_candidates(mission.mission_id)
        self.assertTrue(candidate.is_high_risk)
        self.assertTrue(json.loads(candidate.protected_paths_touched_json))
        cid = candidate.candidate_id

        async def review(handle, prompt, *, on_before_rpc_send, **kwargs):
            on_before_rpc_send()
            self.assertIn("# sample line", prompt)
            self.assertNotIn("# final line", prompt)
            self.assertIn(candidate.candidate_head_sha, prompt)
            raw = {"verdict": "REVIEW_PASS", "approved": True, "blocking_issues": [],
                   "reviewed_base_sha": candidate.target_base_commit_sha,
                   "reviewed_head_sha": candidate.candidate_head_sha,
                   "full_diff_reviewed": True}  # a model assertion isn't proof
            return TurnResult(provider=Provider.OPENCODE, model_profile=ModelProfileName.CUSTOM,
                              native_session_id="fake", status="completed", text=json.dumps(raw), duration_s=0.1)

        handle = SimpleNamespace(native_session_id="fake")
        adapter = SimpleNamespace(open_session=AsyncMock(return_value=handle), run_turn=AsyncMock(side_effect=review),
                                  close=AsyncMock())
        def run_review():
            with patch.object(candidates, "create_adapter", return_value=adapter):
                return asyncio.run(candidates.run_candidate_review(
                    self.store, mission, wf, cid, reviewer_provider="opencode", reviewer_model="open/model",
                    require_sandboxed_gates=False,
                ))
        with self.assertRaises(MissionError) as protected:
            run_review()
        self.assertEqual(protected.exception.code, "PROTECTED_PATH_APPROVAL_REQUIRED")
        candidates.authorize_candidate_protected_paths(
            self.store, mission.mission_id, cid, approved=True, expected_candidate_head_sha=candidate.candidate_head_sha,
            expected_target_base_sha=candidate.target_base_commit_sha,
        )
        passed, _, _ = asyncio.run(candidates.run_candidate_gates(
            self.store, wf, candidate, gate_runner=self.gate_runner, require_sandboxed_gates=False,
            expected_repo_root=self.repo, managed_worktree_root=self.wt_root,
        ))
        self.assertTrue(passed)
        ev = run_review()
        self.assertEqual(adapter.open_session.await_args.kwargs["permission_mode"], PermissionMode.READ_ONLY)
        adapter.close.assert_awaited_once()
        receipt = self.store.get_review_receipt(ev.receipt_id)
        self.assertFalse(ev.full_diff_reviewed)
        self.assertFalse(receipt.full_diff_reviewed)
        self.assertTrue(receipt.diff_truncated)
        self.assertTrue(receipt.review_run_id.startswith("wfrev_partial_"))
        self.assertEqual(self.store.get_workflow_candidate(cid).status, "ready_to_merge")
        service = self.scheduler.merge_service
        pre = service.validate_candidate_merge_preconditions(mission.mission_id, cid)
        for key in ("same_provider_review", "diff_truncated"):
            self.assertIs(pre[key], True)
            self.assertIs(json.loads(ev.reviewer_spec_json)[key], True)
        # Isolate the L3 boundary: even when L2 has already been accepted, unattended is rejected.
        with patch("nice.core.workflow_merge.verify_candidate_l2_evidence",
                   return_value=(pre["gate_evidences"], pre["gate_receipt_ids_sha256"])):
            with self.assertRaises(MissionError) as auto:
                service.execute_policy_auto_merge(mission.mission_id, cid, policy_id="x", policy_version_sha256="y")
            self.assertEqual(auto.exception.code, "INDEPENDENT_REVIEWER_UNAVAILABLE")
            # Independence alone cannot turn a genuine partial receipt into full L3 evidence.
            independent = replace(self.store.get_workflow_candidate(cid), contributing_providers_json='["codex"]')
            with patch.object(self.store, "get_workflow_candidate", return_value=independent):
                with self.assertRaises(MissionError) as partial:
                    service.execute_policy_auto_merge(mission.mission_id, cid, policy_id="x", policy_version_sha256="y")
                self.assertEqual(partial.exception.code, "L3_REVIEW_EVIDENCE_INVALID")
        # The native dialog can display the *complete* SHA-bound diff, including the missing tail.
        chunks, offset = [], 0
        while True:
            page = candidates.get_candidate_diff_paginated(self.repo, self.store, cid, offset_chars=offset, limit_chars=16000)
            self.assertEqual(page["diff_sha256"], receipt.diff_sha256)
            chunks.append(page["diff_chunk"])
            if not page["has_more"]:
                break
            offset = page["next_offset"]
        full = "".join(chunks)
        self.assertIn("# final line", full)
        self.assertEqual(hashlib.sha256(full.encode()).hexdigest(), receipt.diff_sha256)
        dto, = _serialize_workflow_candidates_dto(self.store, mission, wf)
        snapshot = dto["pending_merge_confirmation"]
        for view in (dto, dto["reviews"][-1], snapshot):
            self.assertIs(view["same_provider_review"], True)
            self.assertIs(view["diff_truncated"], True)
        fields = ("receipt_id", "binding_snapshot_sha256", "target_base_commit_sha", "candidate_ref",
                  "reviewed_candidate_sha", "target_ref", "old_target_sha", "diff_sha256", "gate_receipt_ids_sha256")
        expected = {"expected_" + key: snapshot[key] for key in fields}
        with self.assertRaises(MissionError) as no_snapshot:
            service.execute_candidate_merge(mission.mission_id, cid)
        self.assertEqual(no_snapshot.exception.code, "MERGE_SNAPSHOT_REQUIRED")
        with self.assertRaises(MissionError) as stale:
            service.execute_candidate_merge(mission.mission_id, cid, **{**expected, "expected_receipt_id": "stale"})
        self.assertEqual(stale.exception.code, "MERGE_CONFIRMATION_SNAPSHOT_MISMATCH")
        self.assertFalse((self.repo / ".github").exists())
        auth = service.execute_candidate_merge(mission.mission_id, cid, owner_generation=mission.owner_generation,
                                               **expected)
        self.assertEqual(auth.status, "merged")
        self.assertTrue((self.repo / ".github" / "workflows" / "demo.yml").is_file())
