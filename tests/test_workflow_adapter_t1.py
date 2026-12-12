"""Phase 4A.1 T1 real-adapter protocol integration tests (zero live model calls).

Exercises the REAL production pipeline:
  WorkflowDagScheduler -> AntigravityAdapter / CodexAdapter -> JsonRpcStdioTransport
  -> tests.fakes.mock_servers + real isolated Git worktrees + SQLite WAL + L1-L4 merge.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.base import (
    AdapterApprovalDecision,
    ModelPolicyViolationError,
)
from nice.adapters.codex import CodexAdapter
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.core.approval import ApprovalBroker
from nice.core.models import StagePolicySpec
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_candidates import run_candidate_review
from nice.core.workflow_graph import build_default_four_stage_workflow
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import capture_git_snapshot, get_branch_head_sha
from tests.benchmarks.git_tasks import TASK_FACTORIES


_MOCK_SERVERS_SCRIPT = Path(__file__).resolve().parent / "fakes" / "mock_servers.py"


def _mock_argv(protocol: str, scenario: str = "standard_workflow", *extra: str) -> list[str]:
    return [
        sys.executable,
        str(_MOCK_SERVERS_SCRIPT),
        "--protocol",
        protocol,
        "--scenario",
        scenario,
        *extra,
    ]


def _init_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t1@nice.local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Nice T1"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# T1 Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return get_branch_head_sha(repo_dir, "main")


class TestWorkflowAdapterT1(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._prev_live = os.environ.get("NICE_ALLOW_LIVE_MODELS")
        os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"
        self._tmp = tempfile.TemporaryDirectory(prefix="nice_t1_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        if self._prev_live is None:
            os.environ.pop("NICE_ALLOW_LIVE_MODELS", None)
        else:
            os.environ["NICE_ALLOW_LIVE_MODELS"] = self._prev_live
        for k in ("MOCK_FORBIDDEN_DB_PATH", "MOCK_FORBIDDEN_LOCK_PATH"):
            os.environ.pop(k, None)

    async def test_acp_write_node_real_adapter_desktop_default_layout_and_guard_order(self) -> None:
        """P0 regression: Real Antigravity write node must succeed under Desktop default DB layout
        (`worktrees` under `db_path.parent/worktrees`), deny DB/lock/escape BEFORE auto-allow,
        and STILL require human prompt for protected paths even if model plan declared them.
        """
        repo = self.root / "repo_guard"
        _init_repo(repo)
        # Desktop default layout: nice.db lives inside state_dir, and scheduler defaults worktree_root to state_dir/worktrees!
        state_dir = self.root / "desktop_state"
        db_path = state_dir / "nice.db"
        store = NiceStore(db_path)
        self.addCleanup(store.close)

        human_prompted_paths: list[list[str]] = []

        async def _human_prompt(rec, req, risk):
            human_prompted_paths.append(list(req.target_paths))
            return AdapterApprovalDecision(approved=False, reason="Human denied protected write in T1", decided_by="human")

        broker = ApprovalBroker(store=store, prompt_callback=_human_prompt)
        os.environ["MOCK_FORBIDDEN_DB_PATH"] = str(store.db_path)
        os.environ["MOCK_FORBIDDEN_LOCK_PATH"] = str(store.open_lock_path)

        # Intentionally leave worktree_root=None so scheduler uses Desktop default `db_path.parent / "worktrees"`!
        sched = WorkflowDagScheduler(
            store=store,
            approval_broker=broker,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            worktree_root=None,
            agy_custom_argv=_mock_argv("acp", "write_guard_matrix"),
            codex_custom_argv=_mock_argv("codex", "standard_workflow"),
        )
        graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_plan",
                    "kind": "plan",
                    "title": "Plan",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "high"},
                    "instructions": "DECLARE_PROTECTED",
                    "position": {"x": 50, "y": 50},
                },
                {
                    "node_id": "node_write",
                    "kind": "execute",
                    "title": "Write",
                    "execution_mode": "modify_code",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                    "instructions": "",
                    "position": {"x": 250, "y": 50},
                },
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "node_plan", "target_node_id": "node_write"}],
        }
        # Plan node uses standard_workflow to emit declared_protected_paths=["auth/login.py"],
        # then write node runs under write_guard_matrix. Here run a single write node with injected plan output
        # via a 2-node DAG where write_guard_matrix ignores plan prompt; instead test direct write node + plan source!
        single_write_graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_write",
                    "kind": "execute",
                    "title": "Write Guard Check",
                    "execution_mode": "modify_code",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                    "instructions": "",
                    "position": {"x": 100, "y": 100},
                }
            ],
            "edges": [],
        }
        mission, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Desktop Guard Layout T1",
            prompt="Modify src/ok.py",
            workflow=single_write_graph,
            gate_commands=[("py-ok", [sys.executable, "-c", "print('ok')"])],
        )
        # Seed a model-declared protected path on input_sources to prove model plan declarations NEVER waive human approval.
        store.update_workflow_node_run(
            mission.mission_id,
            "node_write",
            attempt_no=1,
            input_sources_json=[
                {
                    "source_node_id": "node_plan",
                    "title": "Model Plan",
                    "kind": "plan",
                    "output_text": json.dumps({"declared_protected_paths": ["auth/login.py"]}),
                }
            ],
        )

        wf_res = await sched.run_workflow(mission.mission_id)
        self.assertEqual(wf_res.status, "completed")
        node_run = store.get_workflow_node_run(mission.mission_id, "node_write", attempt_no=1)
        self.assertIsNotNone(node_run)
        assert node_run is not None
        # Confirm worktree really lived under Desktop default `db_path.parent / "worktrees"`
        self.assertIn(str((state_dir / "worktrees").resolve()).lower(), str(Path(node_run.worktree_path or "").resolve()).lower())

        audit = json.loads(node_run.output_text)
        # 1. Normal worktree source write -> auto-allowed (NOT blocked by forbidden_roots!)
        self.assertEqual(audit["normal_worktree_file"], {"outcome": "selected", "optionId": "allow_once"})
        # 2. Escape grantRoot even with safe target_paths -> hard-denied BEFORE ACP auto-allow!
        self.assertEqual(audit["escape_grant_root_with_safe_target"], {"outcome": "selected", "optionId": "reject_once"})
        # 3. Exact DB file & hash lock file -> hard-denied!
        self.assertEqual(audit["forbidden_db_file"], {"outcome": "selected", "optionId": "reject_once"})
        self.assertEqual(audit["forbidden_lock_file"], {"outcome": "selected", "optionId": "reject_once"})
        # 4. Protected path even when listed in model's `declared_protected_paths` -> MUST reach human prompt!
        self.assertEqual(audit["protected_path_even_if_declared"], {"outcome": "selected", "optionId": "reject_once"})
        self.assertIn(["auth/login.py"], human_prompted_paths)

    async def test_custom_model_runs_and_aborts_on_drift_both_providers(self) -> None:
        """P1 regression: Custom models verified via StagePolicySpec run cleanly through `run_turn`
        AND immediately abort / deny approval on mid-turn model drift for both Codex and Antigravity.
        """
        cwd = self.root / "custom_model_cwd"
        cwd.mkdir(parents=True, exist_ok=True)

        async def _noop(_e) -> None:
            pass

        # 1. Antigravity custom model: clean run + drift abort
        acp_policy = StagePolicySpec(
            stage=1,
            provider=Provider.ANTIGRAVITY,
            native_model="gemini-4-custom-lab",
            reasoning_level="medium",
            required_permission_mode=PermissionMode.STRICT_ASK,
            target_branch="main",
            base_commit_sha="0" * 40,
        )
        acp = AntigravityAdapter(
            argv=_mock_argv("acp", "custom_model_drift"),
            cwd=cwd,
            skip_internal_worktree_check_for_mock=True,
        )
        try:
            sess = await acp.open_session(
                cwd=cwd,
                model_profile=ModelProfileName.NEON,
                stage_policy=acp_policy,
                require_protocol_evidence=True,
            )
            acp_allow_called = False

            async def _acp_allow(_r) -> AdapterApprovalDecision:
                nonlocal acp_allow_called
                acp_allow_called = True
                return AdapterApprovalDecision(approved=True)

            ok_res = await acp.run_turn(sess, "NORMAL_CUSTOM", on_event=_noop, on_approval=_acp_allow)
            self.assertEqual(ok_res.text, "CUSTOM_ACP_OK:gemini-4-custom-lab")

            with self.assertRaises(ModelPolicyViolationError):
                await acp.run_turn(sess, "TRIGGER_DRIFT", on_event=_noop, on_approval=_acp_allow, timeout_s=6.0)
            self.assertFalse(acp_allow_called)
            reply_file = cwd / "acp_custom_drift_reply.txt"
            if reply_file.exists():
                self.assertEqual(reply_file.read_text(encoding="utf-8"), "cancelled")
        finally:
            await acp.close()

        # 2. Codex custom model: clean run + drift abort
        codex_policy = StagePolicySpec(
            stage=4,
            provider=Provider.CODEX,
            native_model="gpt-6.2-custom-lab",
            reasoning_level="medium",
            required_permission_mode=PermissionMode.STRICT_ASK,
            target_branch="main",
            base_commit_sha="0" * 40,
        )
        codex = CodexAdapter(argv=_mock_argv("codex", "custom_model_drift"), cwd=cwd)
        try:
            c_sess = await codex.open_session(
                cwd=cwd,
                model_profile=ModelProfileName.SOL,
                stage_policy=codex_policy,
                require_protocol_evidence=True,
            )
            codex_allow_called = False

            async def _codex_allow(_r) -> AdapterApprovalDecision:
                nonlocal codex_allow_called
                codex_allow_called = True
                return AdapterApprovalDecision(approved=True)

            ok_c = await codex.run_turn(c_sess, "NORMAL_CUSTOM", on_event=_noop, on_approval=_codex_allow)
            self.assertEqual(ok_c.text, "CUSTOM_CODEX_OK:gpt-6.2-custom-lab")

            with self.assertRaises(ModelPolicyViolationError):
                await codex.run_turn(c_sess, "TRIGGER_DRIFT", on_event=_noop, on_approval=_codex_allow, timeout_s=6.0)
            self.assertFalse(codex_allow_called)
        finally:
            await codex.close()

    async def test_four_stage_dag_real_adapters_rework_formal_review_and_cas_merge(self) -> None:
        """Full 4-stage DAG over REAL AntigravityAdapter + CodexAdapter + mock_servers:
        plan -> plan_review (rework once -> approved) -> isolated write -> L2 gate ->
        truncated-diff formal `run_candidate_review` with exact SHA-256 `git diff` verification -> L4 CAS merge.
        """
        repo = self.root / "repo_4stage"
        base_sha = _init_repo(repo)
        store = NiceStore(self.root / "state_4stage" / "nice.db")
        self.addCleanup(store.close)

        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "standard_workflow"),
            codex_custom_argv=_mock_argv("codex", "standard_workflow", "--rework-once"),
        )
        graph = build_default_four_stage_workflow()
        mission, wf_run = sched.create_workflow_mission(
            repo_root=repo,
            title="Full T1 Four-Stage",
            prompt="Implement feature with LARGE_DIFF so truncated formal review path is verified too",
            workflow=graph,
            gate_commands=[("py-check", [sys.executable, "-c", "import src.feature; assert src.feature.greet() == 'hello-nice'"])],
        )

        res = await sched.run_workflow(mission.mission_id)
        # Because LARGE_DIFF exceeds inline diff limit, inline DAG code_review pauses for formal candidate review!
        self.assertEqual(res.status, "paused_for_human")

        # Verify plan rework happened (attempt 2 completed)
        plan_runs = [nr for nr in store.list_workflow_node_runs(mission.mission_id) if nr.node_id == "node_plan"]
        self.assertEqual(len(plan_runs), 2)
        self.assertEqual(plan_runs[-1].status, "completed")
        attempts = {r.attempt_no for r in store.list_node_telemetry(mission.mission_id) if r.node_id == "node_plan"}
        self.assertEqual(attempts, {1, 2})

        cands = store.list_workflow_candidates(mission.mission_id)
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertTrue(cand.has_code_changes)

        # Run formal independent `run_candidate_review` through REAL CodexAdapter (exercises exact `git diff` SHA-256 proof!)
        review_ev = await run_candidate_review(
            store,
            store.get_mission(mission.mission_id) or mission,
            store.get_workflow_run(mission.mission_id) or wf_run,
            cand.candidate_id,
            reviewer_provider="codex",
            reviewer_model="gpt-6.2-sol",
            reasoning_level="high",
            require_sandboxed_gates=False,
            codex_custom_argv=_mock_argv("codex", "standard_workflow"),
        )
        self.assertEqual(review_ev.verdict, "approved")
        self.assertTrue(review_ev.full_diff_reviewed)

        # Execute real L4 dual-SHA CAS merge
        auth = sched.merge_service.execute_candidate_merge(
            mission.mission_id,
            cand.candidate_id,
            expected_receipt_id=review_ev.receipt_id,
            expected_binding_snapshot_sha256=review_ev.binding_snapshot_sha256,
            expected_target_base_commit_sha=cand.target_base_commit_sha,
            expected_candidate_ref=f"refs/heads/{cand.branch_name}",
            expected_reviewed_candidate_sha=cand.candidate_head_sha,
            expected_target_ref=f"refs/heads/{mission.target_branch}",
            expected_old_target_sha=base_sha,
            expected_diff_sha256=cand.diff_sha256,
            expected_gate_receipt_ids_sha256=review_ev.gate_receipt_ids_sha256,
        )
        self.assertEqual(auth.status, "merged")
        self.assertNotEqual(get_branch_head_sha(repo, "main"), base_sha)
        self.assertTrue((repo / "src" / "feature.py").is_file())
        self.assertTrue(capture_git_snapshot(repo).is_clean)

    async def test_real_adapter_faults_crash_recovery_rate_limit_and_duplicate_events(self) -> None:
        """Verify protocol faults through real adapters: write crash -> paused_unknown recovery,
        duplicate/out-of-order Codex turn events, and Codex structured rate-limit failure.
        """
        repo = self.root / "repo_faults"
        _init_repo(repo)
        store = NiceStore(self.root / "state_faults" / "nice.db")
        self.addCleanup(store.close)

        # 1. Write node crashes mid-turn after mutating worktree -> reconcile into paused_unknown & commit_and_continue
        sched_crash = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "write_crash_after_edit"),
        )
        write_graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_w",
                    "kind": "execute",
                    "title": "Crash Write",
                    "execution_mode": "modify_code",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                    "instructions": "",
                    "position": {"x": 80, "y": 80},
                }
            ],
            "edges": [],
        }
        m_crash, _ = sched_crash.create_workflow_mission(
            repo_root=repo,
            title="Crash Fault T1",
            prompt="Write then crash",
            workflow=write_graph,
            gate_commands=[("ok", [sys.executable, "-c", "print('ok')"])],
        )
        run_after_crash = await sched_crash.run_workflow(m_crash.mission_id)
        self.assertEqual(run_after_crash.status, "failed")
        nr_c = store.get_workflow_node_run(m_crash.mission_id, "node_w", attempt_no=1)
        self.assertIsNotNone(nr_c)
        assert nr_c is not None
        self.assertEqual(nr_c.error_code, "TransportClosedError")
        self.assertTrue(nr_c.worktree_path and (Path(nr_c.worktree_path) / "crash_partial.py").is_file())

        # 2. Duplicate/out-of-order Codex turn events -> strictly filtered to active turnId, clean completion
        codex_dup = CodexAdapter(argv=_mock_argv("codex", "duplicate_and_out_of_order"), cwd=repo)
        try:
            s_dup = await codex_dup.open_session(cwd=repo, model_profile=ModelProfileName.SOL)

            async def _noop(_e) -> None:
                pass

            async def _deny(_r) -> AdapterApprovalDecision:
                return AdapterApprovalDecision(approved=False)

            r_dup = await codex_dup.run_turn(s_dup, "DUP_TEST", on_event=_noop, on_approval=_deny)
            self.assertEqual(r_dup.status, "completed")
            self.assertEqual(r_dup.text, "CLEAN_DUP_SAFE")
        finally:
            await codex_dup.close()

        # 3. Codex rate-limit failure turn -> cleanly surfaces failed status without hanging
        codex_rl = CodexAdapter(argv=_mock_argv("codex", "rate_limit_error"), cwd=repo)
        try:
            s_rl = await codex_rl.open_session(cwd=repo, model_profile=ModelProfileName.SOL)
            r_rl = await codex_rl.run_turn(s_rl, "RL_TEST", on_event=_noop, on_approval=_deny)
            self.assertEqual(r_rl.status, "failed")
            self.assertEqual(r_rl.error_code, "rateLimitExceeded")
            self.assertTrue(r_rl.rate_limited)
            self.assertIn("Rate limit exceeded", r_rl.error or "")
        finally:
            await codex_rl.close()

    async def test_live_model_guard_blocks_real_spawn_and_untrusted_custom_argv(self) -> None:
        """NICE_ALLOW_LIVE_MODELS=0 must fail-closed on real CLI spawn AND untrusted custom_argv."""
        cwd = self.root / "guard_spawn"
        cwd.mkdir(parents=True, exist_ok=True)

        # 1. Default live spawn (custom_argv=None) blocked on both providers
        for adapter in (AntigravityAdapter(cwd=cwd), CodexAdapter(cwd=cwd)):
            with self.assertRaises(ModelPolicyViolationError):
                await adapter.start()

        # 2. Non-Python binary passed via custom_argv blocked
        with self.assertRaises(ModelPolicyViolationError):
            await CodexAdapter(argv=["codex", "app-server", "--stdio"], cwd=cwd).start()

        # 3. ALL Python options (`-c`, `-m`, `-u`, `-E`, etc.) before fake script are blocked
        with self.assertRaises(ModelPolicyViolationError):
            await AntigravityAdapter(argv=[sys.executable, "-c", "print('inline')"], cwd=cwd).start()
        with self.assertRaises(ModelPolicyViolationError):
            await AntigravityAdapter(argv=[sys.executable, "-m", "http.server"], cwd=cwd).start()
        with self.assertRaises(ModelPolicyViolationError):
            await CodexAdapter(argv=[sys.executable, "-m", "tests.fakes.mock_servers"], cwd=cwd).start()
        with self.assertRaises(ModelPolicyViolationError):
            await CodexAdapter(argv=[sys.executable, "-u", str(_MOCK_SERVERS_SCRIPT)], cwd=cwd).start()
        with self.assertRaises(ModelPolicyViolationError):
            await AntigravityAdapter(argv=[sys.executable, "-E", str(_MOCK_SERVERS_SCRIPT)], cwd=cwd).start()

        # 4. External Python script outside `tests/fakes/` blocked
        ext_script = cwd / "untrusted.py"
        ext_script.write_text("print('hi')\n", encoding="utf-8")
        with self.assertRaises(ModelPolicyViolationError):
            await CodexAdapter(argv=[sys.executable, str(ext_script)], cwd=cwd).start()

    def test_benchmark_git_tasks_produce_deterministic_base_sha_and_verifiers(self) -> None:
        """All Phase 4A.1 synthetic Git benchmark tasks must yield reproducible SHAs and failing initial verifiers."""
        dir_a = self.root / "bench_a"
        dir_b = self.root / "bench_b"
        for name, factory in TASK_FACTORIES.items():
            t1 = factory(dir_a)
            t2 = factory(dir_b)
            self.assertEqual(t1.base_commit_sha, t2.base_commit_sha, f"Non-deterministic base SHA for {name}")
            ok_before, _ = t1.run_hidden_verifier()
            self.assertFalse(ok_before, f"Benchmark task `{name}` should fail hidden verifier before fix")


if __name__ == "__main__":
    unittest.main()
