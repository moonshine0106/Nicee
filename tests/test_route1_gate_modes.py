"""Route 1: real Git/worktree/worker contracts; fixture executors never call a model."""
import asyncio
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from nice.adapters.base import MissionError
from nice.core.project_policy import build_signed_project_policy, compute_repo_common_dir_sha256
from nice.core.quality_gate import NetworkIsolationCheck, QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_candidates import resolve_workflow_gate_mode, run_candidate_gates, verify_candidate_l2_evidence
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.desktop_workflow_worker import WorkflowWorkerServer, _serialize_workflow_candidates_dto
from test_phase4e_unattended import _future_iso, _git, _init_temp_git_repo, _make_lean_write_graph


class Route1GateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = _init_temp_git_repo(self.root)
        self.store = NiceStore(self.root / "state.db")
        self.addCleanup(self.store.close)
        self.probe = Mock(return_value=NetworkIsolationCheck(False, "unverified_firewall_disabled", (), "Public=False"))
        self.sched = WorkflowDagScheduler(
            store=self.store, worktree_root=self.root / "wts",
            gate_runner=QualityGateRunner(firewall_probe=self.probe),
        )
        self.calls = []

    def _start(self, command, mode="local", *, auto=False, checkpoint=False):
        graph = _make_lean_write_graph()
        graph["nodes"][0]["pause_after_complete"] = checkpoint
        self.m, self.w = self.sched.create_workflow_mission(
            repo_root=self.repo, title="L2 tier validation", prompt="Edit src/calc.py",
            workflow=graph, gate_commands=[("unit", command)], gate_mode=mode,
            workflow_source="auto_route" if auto else "manual",
        )

        async def execute(_, node, sources, cwd):
            self.calls.append(node.node_id)
            if node.kind == "execute":
                (cwd / "src/calc.py").write_text("def add(a,b): return a+b+1", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="candidate")
            diff = next(s["output_text"] for s in sources if s.get("kind") == "candidate_diff")
            data = {"verdict": "REVIEW_PASS", "approved": True, "blocking_issues": [], "full_diff_reviewed": True,
                    "reviewed_base_sha": re.search(r"^Base SHA:\s*([a-f0-9]{40})$", diff, re.M)[1],
                    "reviewed_head_sha": re.search(r"^Head SHA:\s*([a-f0-9]{40})$", diff, re.M)[1]}
            return WorkflowNodeExecutionResult(output_text=json.dumps(data), output_json=data, review_verdict="approved")

        self.execute = execute
        asyncio.run(self.sched.run_workflow(self.m.mission_id, node_executor=execute))
        self.c = self.store.list_workflow_candidates(self.m.mission_id)[-1]

    def _retry(self):
        return asyncio.run(run_candidate_gates(self.store, self.w, self.c, gate_runner=self.sched.gate_runner,
                           expected_repo_root=self.repo, managed_worktree_root=self.root / "wts"))

    def test_local_gate_process_does_not_inherit_model_credentials(self):
        names = ("DEEPSEEK_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN",
                 "NEW_VENDOR_SECRET", "CUSTOM_ACCESS_KEY", "OPENROUTER_BASE_URL", "HTTPS_PROXY")
        with patch.dict(os.environ, dict.fromkeys(names, "test-only-sentinel")):
            self._start([sys.executable, "-c",
                         f"import os; assert not set({names!r}).intersection(os.environ); "
                         "assert os.environ['NICE_QUALITY_GATE']=='1'"])
        gates = self.store.list_workflow_candidate_gates(self.c.candidate_id)
        self.assertTrue(gates and gates[-1].passed)

    def test_new_and_old_manual_local_receipt_and_strict_auto_boundary(self):
        old = _git(self.repo, "rev-parse", "HEAD")
        self._start([sys.executable, "-c", "print('ok')"])
        self.assertEqual(self.calls, ["node_implement", "node_code_review"])
        self.probe.assert_not_called()
        ev = self.store.list_workflow_candidate_gates(self.c.candidate_id)[-1]
        self.assertEqual((ev.sandbox_backend, ev.sandbox_enforced, ev.network_policy, ev.network_isolated,
                          ev.passed, ev.worktree_clean_after), ("worktree_local", False, "host_local", False, True, True))
        self.assertEqual(self.sched.merge_service.validate_candidate_merge_preconditions(
            self.m.mission_id, self.c.candidate_id)["candidate"].candidate_head_sha, self.c.candidate_head_sha)
        with self.assertRaisesRegex(MissionError, "L2_GATE_EVIDENCE_INVALID"):
            self.sched.merge_service.execute_policy_auto_merge(
                self.m.mission_id, self.c.candidate_id, policy_id="not-allowed", policy_version_sha256="unbound")
        snap = json.loads(self.w.snapshot_json)
        del snap["gate_mode"]
        legacy = replace(self.w, snapshot_json=json.dumps(snap))
        self.assertEqual(resolve_workflow_gate_mode(legacy), "local")
        verify_candidate_l2_evidence(self.store, legacy, self.c)
        legacy_policy = replace(legacy, snapshot_json=json.dumps({**snap, "project_policy_auto_merge_local": True}))
        with self.assertRaisesRegex(MissionError, "L2_GATE_EVIDENCE_INVALID"):
            verify_candidate_l2_evidence(self.store, legacy_policy, self.c, require_sandboxed_gates=False)
        with self.assertRaisesRegex(MissionError, "INVALID_GATE_MODE"):
            resolve_workflow_gate_mode(legacy_policy, override_mode="local")
        self.assertEqual(old, _git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")

    def test_infra_pause_keeps_same_candidate_retry_no_model_no_checkpoint_bypass(self):
        # A trusted local test whose machine prerequisite is initially unavailable.
        sentinel = self.root / "prereq"
        self._start([sys.executable, "-c", f"from pathlib import Path; Path({str(sentinel)!r}).read_text()"])
        self.assertEqual(self.calls, ["node_implement"])
        node = next(n for n in self.store.list_latest_workflow_node_runs(self.m.mission_id) if n.node_id == "node_implement")
        self.assertEqual((node.status, node.error_code), ("awaiting_human", "QUALITY_GATE_INFRA_FAILURE"))
        with self.assertRaisesRegex(MissionError, "L2_GATE_EVIDENCE_INVALID"):
            self.sched.confirm_node_checkpoint(self.m.mission_id, node.node_id, expected_generation=self.m.owner_generation,
                                               expected_attempt_no=node.attempt_no)
        sentinel.write_text("ok")
        self.assertEqual(self._worker_retry(), (True, 0))
        evs = self.store.list_workflow_candidate_gates(self.c.candidate_id)
        self.assertEqual(evs[-1].candidate_head_sha, self.c.candidate_head_sha)
        self.assertIsNone(_serialize_workflow_candidates_dto(self.store, self.m, self.w)[0]["gate_failure"])
        self.assertEqual(self.calls, ["node_implement"])
        result = self.sched.confirm_node_checkpoint(self.m.mission_id, node.node_id, expected_generation=self.m.owner_generation,
                                                    expected_attempt_no=node.attempt_no)
        self.assertEqual(result["action"], "continue")

    def _worker_retry(self):
        worker = WorkflowWorkerServer(out_stream=io.BytesIO(), enable_live_discovery=False)
        worker._store, worker._dag_scheduler = self.store, self.sched
        worker._mission_generations[self.m.mission_id] = self.m.owner_generation
        async def request():
            worker._loop = asyncio.get_running_loop()
            with patch.object(worker, "_spawn_candidate_rpc") as rpc:
                worker._handle_request(1, "run_workflow_candidate_gates", {
                    "mission_id": self.m.mission_id, "candidate_id": self.c.candidate_id,
                })
                detail = await rpc.call_args.args[2]
                tasks = list(worker._mission_tasks.values())
                await asyncio.gather(*tasks)
                return detail["gate_run_result"]["passed"], len(tasks)
        with patch.object(self.sched, "_custom_node_executor", self.execute):
            return asyncio.run(request())

    def test_retry_success_resumes_only_review_and_delivery(self):
        sentinel = self.root / "prereq"
        self._start([sys.executable, "-c", f"from pathlib import Path; Path({str(sentinel)!r}).read_text()"], auto=True)
        self.assertEqual(self._worker_retry(), (False, 0))
        sentinel.write_text("ok")
        self.assertEqual(self._worker_retry(), (True, 1))
        done = self.store.get_workflow_run(self.m.mission_id)
        self.assertEqual(done.status, "completed")
        self.assertEqual(self.calls, ["node_implement", "node_code_review"])
        self.assertEqual(self.store.get_workflow_candidate(self.c.candidate_id).status, "merged")

    def test_retry_respects_user_checkpoint(self):
        sentinel = self.root / "prereq"
        self._start([sys.executable, "-c", f"from pathlib import Path; Path({str(sentinel)!r}).read_text()"],
                    auto=True, checkpoint=True)
        sentinel.write_text("ok")
        self.assertEqual(self._worker_retry(), (True, 0))
        self.assertEqual(self.store.get_workflow_run(self.m.mission_id).status, "paused_for_human")
        self.assertEqual(self.calls, ["node_implement"])

    def test_missing_executable_and_dirty_checkout_have_retryable_infra_receipts(self):
        self._start(["nice-route-1-nonexistent-test-binary-8724"])
        es = self.store.list_workflow_candidate_gates(self.c.candidate_id)
        self.assertFalse(es[-1].passed)
        self.assertEqual(es[-1].exit_code, -2)
        (Path(self.c.worktree_path) / "residue.txt").write_text("changed")
        self.assertFalse(self._retry()[0])
        projection = _serialize_workflow_candidates_dto(self.store, self.m, self.w)[0]["gate_failure"]
        self.assertEqual(projection["error_code"], "QUALITY_GATE_INFRA_FAILURE")
        self.assertIn("uncommitted", projection["summary"])

    def test_manual_assertion_pause_not_infra(self):
        self._start([sys.executable, "-c", "assert False, 'fail'"])
        self.assertEqual(self.calls, ["node_implement"])
        node = next(n for n in self.store.list_latest_workflow_node_runs(self.m.mission_id) if n.node_id == "node_implement")
        self.assertEqual((node.status, node.error_code), ("awaiting_human", "QUALITY_GATE_CODE_FAILURE"))
        self.assertEqual(json.loads(node.output_json)["l2_failure_category"], "code_test_failure")
        # Even if a policy/budget pause code replaces the L2 error_code, checkpoint continue must still require valid L2 evidence.
        self.store.update_workflow_node_run(
            self.m.mission_id, node.node_id, attempt_no=node.attempt_no,
            error_code="POLICY_CALL_BUDGET_EXHAUSTED",
        )
        with self.assertRaisesRegex(MissionError, "L2_GATE_EVIDENCE_INVALID"):
            self.sched.confirm_node_checkpoint(
                self.m.mission_id, node.node_id, expected_generation=self.m.owner_generation,
                expected_attempt_no=node.attempt_no,
            )

    def test_runtime_strict_offline_rechecks_before_launch(self):
        with patch("nice.core.quality_gate.IS_WINDOWS", True), patch("nice.core.quality_gate.resolve_codex_executable", return_value=["codex-fixture"]):
            self._start([sys.executable, "-c", "raise Exception('must not run')"], "strict_offline")
        self.probe.assert_called_once()
        ev = self.store.list_workflow_candidate_gates(self.c.candidate_id)[0]
        self.assertEqual((ev.exit_code, ev.network_isolated), (-2, False))
        self.assertEqual(self.calls, ["node_implement"])
        projection = _serialize_workflow_candidates_dto(self.store, self.m, self.w)[0]["gate_failure"]
        self.assertEqual(projection["error_code"], "QUALITY_GATE_INFRA_FAILURE")
        self.assertEqual(projection["reason"], "unverified_firewall_disabled")
        node = next(n for n in self.store.list_latest_workflow_node_runs(self.m.mission_id) if n.node_id == "node_implement")
        self.assertEqual(json.loads(node.output_json)["l2_failure_reason"], "unverified_firewall_disabled")

    def test_worker_preflight_before_on_demand_planner_explicit_and_forced(self):
        worker = WorkflowWorkerServer(state_root=self.root / "worker-state", enable_live_discovery=False, out_stream=io.BytesIO())
        unavailable = {"local_ready": True, "strict_offline_ready": False,
                       "strict_offline_reason": "Public=False", "strict_offline_network_policy": "unverified_firewall_disabled"}
        with patch("nice.desktop_workflow_worker.probe_gate_environment", return_value=unavailable), patch.object(
            worker, "_spawn_dag_mission_task", side_effect=AssertionError("must not spawn")), patch.object(
            worker, "_make_on_demand_planner_callable", side_effect=AssertionError("must not call planner")):
            bound = worker._handle_request(1, "bind_workspace", {"repo_path": str(self.repo)})
            self.addCleanup(worker._store.close)
            self.assertEqual(bound["gate_environment"], unavailable)
            gate_args = [sys.executable, "-c", "print('ok')"]
            policy = worker._store.create_project_policy(build_signed_project_policy(
                repo_common_dir_sha256=compute_repo_common_dir_sha256(self.repo), target_branch="main",
                allowed_write_globs=["src/**"], gate_commands=[("gate_0", gate_args)],
                auto_merge_local=True, expires_at=_future_iso()))
            for extra in ({"gate_mode": "strict_offline"}, {"gate_mode": "local", "project_policy_id": policy.policy_id}):
                with self.subTest(extra=extra), self.assertRaisesRegex(MissionError, "GATE_ENVIRONMENT_NOT_READY") as raised:
                    worker._handle_request(2, "start_mission", {"prompt": "build", "auto_route_mode": "on_demand",
                                                               "gate_commands": [gate_args], **extra})
                self.assertIn("Public=False", raised.exception.message)
                self.assertFalse(worker._error_payload_for_exception(raised.exception)["details"]["gate_environment"]["strict_offline_ready"])
            self.assertEqual(worker._store.list_missions(), [])
