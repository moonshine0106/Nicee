"""Phase 3C integration tests: recovery, isolated worktree candidates, L2 gates, L3 reviews, CAS merge, chaining & conflicts."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from nice.adapters.base import MergePreconditionError, MissionError
from nice.core.quality_gate import QualityGateRunner, normalize_gate_commands
from nice.core.store import NiceStore
from nice.core.workflow_candidates import (
    authorize_candidate_protected_paths,
    compute_candidate_binding_snapshot_sha256,
    get_candidate_diff_paginated,
    rebase_workflow_candidate,
    run_candidate_gates,
    run_candidate_review,
    review_timeout_s,
)
from nice.core.workflow_graph import build_default_four_stage_workflow, parse_and_validate_workflow_graph
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import LockContext, WorkspaceManager, _run_git, get_branch_head_sha


def _git_ok(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git_ok(repo, "init", "-b", "main")
    _git_ok(repo, "config", "user.name", "Test User")
    _git_ok(repo, "config", "user.email", "test@example.com")
    _git_ok(repo, "config", "commit.gpgsign", "false")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "helper.py").write_text("HELPER = 'v0'\n", encoding="utf-8")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-m", "initial main commit")
    return get_branch_head_sha(repo, "main")


def _node(
    node_id: str,
    kind: str,
    title: str,
    *,
    provider: str = "codex",
    native_model: str = "gpt-5.4",
    execution_mode: str | None = None,
    review_target: str | None = None,
    candidate_source_policy: str | None = None,
    selected_source_node_ids: list[str] | None = None,
    gate_policy: str | None = None,
    pause_after_complete: bool | None = None,
    rework_target_node_id: str | None = None,
    max_rework_rounds: int | None = None,
) -> dict:
    out: dict = {
        "node_id": node_id,
        "kind": kind,
        "title": title,
        "model": {
            "provider": provider,
            "native_model": native_model,
            "reasoning_level": "medium",
        },
        "instructions": "",
        "position": {"x": 100, "y": 100},
    }
    if execution_mode is not None:
        out["execution_mode"] = execution_mode
    if review_target is not None:
        out["review_target"] = review_target
    if candidate_source_policy is not None:
        out["candidate_source_policy"] = candidate_source_policy
    if selected_source_node_ids is not None:
        out["selected_source_node_ids"] = selected_source_node_ids
    if gate_policy is not None:
        out["gate_policy"] = gate_policy
    if pause_after_complete is not None:
        out["pause_after_complete"] = pause_after_complete
    if rework_target_node_id is not None:
        out["rework_target_node_id"] = rework_target_node_id
    if max_rework_rounds is not None:
        out["max_rework_rounds"] = max_rework_rounds
    return out


def _formal_code_review(candidate):
    return WorkflowNodeExecutionResult(output_text=json.dumps({
        "verdict": "REVIEW_PASS",
        "approved": True,
        "blocking_issues": [],
        "reviewed_base_sha": candidate.target_base_commit_sha,
        "reviewed_head_sha": candidate.candidate_head_sha,
        "full_diff_reviewed": True,
    }))


def _formal_plan_review(sources, verdict="APPROVED"):
    plan = next(source["output_text"].strip() for source in sources if source["kind"] == "plan")
    return WorkflowNodeExecutionResult(output_text=json.dumps({
        "verdict": verdict,
        "canonical_plan_sha256": hashlib.sha256(plan.encode("utf-8")).hexdigest(),
        "blocking_issues": [] if verdict == "APPROVED" else [{"id": "B1", "title": "补充边界校验并更新方案",
                            "requirement": "边界条件", "evidence": "步骤中未覆盖空输入",
                            "impact": "空输入可能失败", "verification": "核对验收步骤"}],
        "p0_count": 0,
        "p1_count": int(verdict != "APPROVED"),
    }))


class TestWorkflowPhaseC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nice_phase_c_"))
        self.repo = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo)
        self.db_path = self.tmp / "nice.db"
        self.store = NiceStore(self.db_path)
        self.wt_root = self.tmp / "worktrees"
        self.gate_runner = QualityGateRunner(sandbox_mode="unsandboxed_test_only")
        self.scheduler = WorkflowDagScheduler(
            store=self.store,
            workspace_manager=WorkspaceManager(),
            gate_runner=self.gate_runner,
            require_sandboxed_gates=False,
            worktree_root=self.wt_root,
        )

    def tearDown(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_write_node_without_own_file_changes_fails_before_review(self) -> None:
        for result_type in ("no_commit", "empty_commit", "inherited_changes", "returns_to_target"):
            with self.subTest(result=result_type):
                has_upstream = result_type in ("inherited_changes", "returns_to_target")
                graph = {
                    "format_version": 2,
                    "nodes": [
                        _node("write", "execute", "Implement", execution_mode="modify_code"),
                        _node("review", "review", "Review", provider="antigravity", native_model="gemini-4-hydrogen", review_target="candidate_diff"),
                    ],
                    "edges": [{"edge_id": "e1", "source_node_id": "write", "target_node_id": "review"}],
                }
                if has_upstream:
                    graph["nodes"].insert(0, _node("upstream", "execute", "Upstream", execution_mode="modify_code"))
                    graph["edges"].append({"edge_id": "e0", "source_node_id": "upstream", "target_node_id": "write"})
                mission, _ = self.scheduler.create_workflow_mission(
                    repo_root=self.repo, title="Empty implementation", prompt="Implement a feature", workflow=graph,
                )
                called = []

                async def execute(_mission, node, _sources, cwd):
                    called.append(node.node_id)
                    if node.node_id == "upstream":
                        (cwd / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
                    elif result_type == "empty_commit":
                        _git_ok(cwd, "commit", "--allow-empty", "-m", "no files changed")
                    elif result_type == "returns_to_target":
                        # Restore the exact Git blob, including its line endings on Windows.
                        original = subprocess.run(
                            ["git", "show", f"{self.base_sha}:app.py"], cwd=cwd, capture_output=True, check=True,
                        ).stdout
                        (cwd / "app.py").write_bytes(original)
                    return WorkflowNodeExecutionResult(output_text="Done")

                run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=execute))
                impl = self.store.get_workflow_node_run(mission.mission_id, "write")
                self.assertEqual(run.status, "failed")
                assert impl is not None
                self.assertEqual(impl.status, "failed")
                self.assertEqual(impl.error_code, "WRITE_NODE_NO_FILE_CHANGES")
                self.assertIsNone(impl.candidate_id)
                self.assertNotIn("review", called)
                self.assertEqual(
                    [c.node_id for c in self.store.list_workflow_candidates(mission.mission_id)],
                    ["upstream"] if has_upstream else [],
                )

    def test_clean_parallel_integration_has_deliverables_and_reenters_gates_on_recovery(self) -> None:
        graph = {"format_version": 2, "nodes": [
            *[_node(k, "execute", k, execution_mode="modify_code", gate_policy="defer") for k in ("left", "right")],
            _node("join", "execute", "Combine", execution_mode="modify_code", pause_after_complete=True),
            _node("rev", "review", "Review", provider="antigravity", native_model="gemini-4-hydrogen",
                  review_target="candidate_diff"),
        ], "edges": [
            {"edge_id": "e_" + u, "source_node_id": u, "target_node_id": v}
            for u, v in (("left", "join"), ("right", "join"), ("join", "rev"))
        ]}
        m, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Join", prompt="Integrate both changes", workflow=graph,
            gate_commands=[("both files", [sys.executable, "-c",
                          "from pathlib import Path; assert all(Path(n).is_file() for n in ('left','right'))"])],
        )
        calls = []
        async def execute(_m, spec, _src, cwd):
            calls.append(spec.node_id)
            if spec.node_id in ("left", "right"):
                (cwd / spec.node_id).write_text(spec.node_id)
            elif spec.node_id == "join":
                self.assertEqual([(cwd / n).read_text() for n in ("left", "right")], ["left", "right"])
            elif spec.node_id == "rev":
                return _formal_code_review(join)
            return WorkflowNodeExecutionResult(output_text="Done")

        def run():
            return asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=execute))
        self.assertEqual(run().status, "paused_for_human")
        join = next(c for c in self.store.list_workflow_candidates(m.mission_id) if c.node_id == "join")
        self.assertEqual(join.worktree_start_commit_sha, join.candidate_head_sha)
        self.assertEqual(set(json.loads(join.files_changed_json)), {"left", "right"})
        self.assertTrue(self.store.list_workflow_candidate_gates(join.candidate_id)[-1].passed)
        # Parent IDs alone must not turn a single branch/no-op into a verified integration.
        from nice.core.workflow_candidates import require_workflow_candidate_file_changes
        parents = json.loads(join.parent_candidate_ids_json)
        for bad in ([parents[0]] * 2, parents[::-1], [parents[0], "missing"]):
            with self.assertRaisesRegex(MissionError, "实现节点没有产出"):
                require_workflow_candidate_file_changes(self.repo, store=self.store, mission_id=m.mission_id,
                    parent_candidate_ids=bad, target_base_commit_sha=self.base_sha,
                    worktree_start_commit_sha=join.candidate_head_sha, candidate_head_sha=join.candidate_head_sha,
                    files_changed=["left", "right"])
        self.store.update_workflow_node_run(m.mission_id, "join", status="running")
        rec = self.scheduler.recover_workflow_run(m.mission_id)
        self.assertTrue(rec["recovered"])
        self.assertEqual(run().status, "paused_for_human")
        self.scheduler.confirm_node_checkpoint(m.mission_id, "join", expected_generation=rec["owner_generation"],
                                              expected_attempt_no=1)
        self.assertEqual(run().status, "completed")
        self.assertEqual(calls.count("join"), 1)
        self.assertEqual(calls.count("rev"), 1)
        self.assertEqual(self.store.get_workflow_candidate(join.candidate_id).status, "ready_to_merge")

    def test_l2_checkpoint_retry_respects_frozen_delivery_and_policy_binding(self) -> None:
        from dataclasses import replace
        graph = {"format_version": 2, "nodes": [
            _node("write", "execute", "Write", execution_mode="modify_code"),
            _node("review", "review", "Verify", provider="antigravity", native_model="gemini-4-hydrogen",
                  review_target="candidate_diff"),
        ], "edges": [{"edge_id": "e", "source_node_id": "write", "target_node_id": "review"}]}
        m, _ = self.scheduler.create_workflow_mission(repo_root=self.repo, title="L2", prompt="Deliver", workflow=graph)
        def run():
            return asyncio.run(self.scheduler.run_workflow(m.mission_id, mock_mode=True))
        self.assertEqual(run().status, "paused_for_human")
        gates, sha = normalize_gate_commands([("ok", [sys.executable, "-c", "pass"])])
        self.store.update_workflow_run_gate_commands(m.mission_id, json.dumps(gates), sha)
        wf = self.store.get_workflow_run(m.mission_id)
        cand, = self.store.list_workflow_candidates(m.mission_id)
        self.assertTrue(asyncio.run(run_candidate_gates(self.store, wf, cand, gate_runner=self.gate_runner,
                            require_sandboxed_gates=False, expected_repo_root=self.repo, managed_worktree_root=self.wt_root))[0])
        for frozen, reason in [
            ({"workflow_source": "generated", "policy_deliverable": False}, "WORKFLOW_NOT_DELIVERABLE"),
            ({"project_policy_id": "no-longer-available", "project_policy_version_sha256": "v"}, "POLICY_NOT_FOUND"),
        ]:
            persisted = json.loads(wf.snapshot_json)
            persisted.update(frozen)
            snapshot = replace(wf, snapshot_json=json.dumps(persisted))
            with patch.object(self.store, "get_workflow_run", return_value=snapshot), self.assertRaises(MissionError) as caught:
                self.scheduler.confirm_node_checkpoint(m.mission_id, "review", expected_generation=m.owner_generation,
                                                       expected_attempt_no=1)
            self.assertEqual(caught.exception.code, reason)
            self.assertEqual(self.store.get_workflow_node_run(m.mission_id, "review").status, "awaiting_human")
            self.assertFalse(self.store.list_workflow_merge_authorizations(m.mission_id))

    def test_c1_crash_recovery_adopts_unregistered_commit_and_resumes_hydrated_dag(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("plan_a", "plan", "方案规划", provider="antigravity", native_model="gemini-4-hydrogen"),
                _node("impl_b", "execute", "写入节点", provider="codex", execution_mode="modify_code"),
                _node("sum_c", "summarize", "总结节点", provider="antigravity", native_model="gemini-4-hydrogen"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan_a", "target_node_id": "impl_b"},
                {"edge_id": "e2", "source_node_id": "impl_b", "target_node_id": "sum_c"},
            ],
        }
        # Spawn a fake dead PID via a short-lived python subprocess so probe sees dead owner
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead_proc.pid
        dead_proc.wait(timeout=10)

        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Crash Recovery Test",
            prompt="实现并恢复",
            workflow=graph,
            supervisor_pid=dead_pid,
            supervisor_create_time_ns=12345,
            worker_pid=dead_pid,
            worker_create_time_ns=12345,
        )

        progress = {"tests_requested": True, "l2_self_heal_round": 2}
        # Simulate: plan_a already completed; impl_b provisioned worktree & committed in Git, THEN crashed before DB candidate insert!
        wt_mgr = WorkspaceManager()
        wt_rec = wt_mgr.provision_worktree(
            self.repo,
            task_id=f"wf-{mission.mission_id[-8:]}-impl_b-a1",
            worktree_root=self.wt_root,
            base_branch="main",
            start_point=self.base_sha,
        )
        wt_path = Path(wt_rec.worktree_path)
        (wt_path / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        committed_sha = wt_mgr.commit_candidate_changes(
            wt_path,
            message="crashed right after git commit",
            expected_repo_root=self.repo,
            managed_worktree_root=self.wt_root,
        )

        self.store.update_workflow_node_run(
            mission.mission_id,
            "plan_a",
            status="completed",
            output_text="Plan ready",
            output_json={"summary": "Plan ready"},
        )
        self.store.update_workflow_node_run(
            mission.mission_id,
            "impl_b",
            status="running",
            worktree_path=str(wt_path),
            candidate_branch=wt_rec.branch_name,
            target_base_commit_sha=self.base_sha,
            worktree_start_commit_sha=self.base_sha,
            conflict_info_json=progress,
            input_sources_json=[{"source_node_id": "plan_a", "title": "方案规划", "kind": "plan", "summary": "Plan ready", "output_text": "Plan ready"}],
        )

        # 1. Without force_confirm_tree_clean, recovery refuses & enters OWNER_TREE_EXIT_UNPROVEN
        blocked_rec = self.scheduler.recover_workflow_run(mission.mission_id, force_confirm_tree_clean=False)
        self.assertFalse(blocked_rec["recovered"])
        self.assertEqual(blocked_rec["reason"], "OWNER_TREE_EXIT_UNPROVEN")

        # 2. With force_confirm_tree_clean=True, impl_b moves into `paused_unknown` with `committed_unregistered`
        rec = self.scheduler.recover_workflow_run(mission.mission_id, force_confirm_tree_clean=True)
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["status"], "paused_for_human")
        self.assertIn("impl_b", rec["paused_unknown_nodes"])
        latest_b = self.store.get_workflow_node_run(mission.mission_id, "impl_b")
        assert latest_b is not None
        self.assertEqual(latest_b.status, "paused_unknown")
        info_b = json.loads(latest_b.conflict_info_json)
        self.assertEqual(info_b["probe_state"], "committed_unregistered")
        self.assertEqual(info_b["head_sha"], committed_sha)
        self.assertEqual(info_b["l2_self_heal_round"], 2)

        # 3. Adopt committed candidate without re-running writes!
        adopted = self.scheduler.recover_write_node(
            mission.mission_id, "impl_b", action="adopt_committed_candidate"
        )
        self.assertEqual(adopted["node_status"], "ready")
        self.assertEqual(adopted["workflow_status"], "running")
        resumed = self.store.get_workflow_node_run(mission.mission_id, "impl_b")
        self.assertEqual(json.loads(resumed.conflict_info_json), progress)
        cand_id = adopted["candidate_id"]
        cand = self.store.get_workflow_candidate(cand_id)
        assert cand is not None
        self.assertEqual(cand.candidate_head_sha, committed_sha)
        self.assertEqual(cand.target_base_commit_sha, self.base_sha)

        # 4. Resume DAG -> ONLY `sum_c` executes (plan_a and impl_b MUST NOT re-run!)
        executed_nodes: list[str] = []

        async def _resume_exec(msn, spec, sources, cwd):
            executed_nodes.append(spec.node_id)
            return WorkflowNodeExecutionResult(
                output_text=f"Summary of {[s.get('candidate_id') for s in sources]}",
                output_json={"summary": "ok"},
            )

        final_run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_resume_exec))
        self.assertEqual(final_run.status, "completed")
        self.assertEqual(executed_nodes, ["sum_c"])

    def test_c2_single_write_empty_gates_protected_path_review_rebase_and_cas_merge(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "修改受保护文件", provider="codex", execution_mode="modify_code"),
            ],
            "edges": [],
        }
        # Start WITHOUT gate_commands!
        mission, wf_run = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Planless Protected + Empty Gates + Rebase + CAS",
            prompt="更新配置并修改 app.py",
            workflow=graph,
            gate_commands=(),
        )

        async def _write_exec(msn, spec, sources, cwd):
            (cwd / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
            (cwd / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
            (cwd / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Edited app.py and CI workflow")

        paused_run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_write_exec))
        self.assertEqual(paused_run.status, "paused_for_human")
        node_impl = self.store.get_workflow_node_run(mission.mission_id, "impl")
        assert node_impl is not None
        self.assertEqual(node_impl.status, "awaiting_approval")
        self.assertEqual(node_impl.error_code, "PROTECTED_PATH_APPROVAL_REQUIRED")
        cand_id = node_impl.candidate_id
        assert cand_id is not None

        # Candidate saved, main checkout still untouched!
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((self.repo / ".github").exists())

        # Paginated diff < 1 MiB
        diff_page = get_candidate_diff_paginated(self.repo, self.store, cand_id, limit_chars=50)
        self.assertGreater(diff_page["total_chars"], 50)
        self.assertTrue(diff_page["has_more"])
        self.assertIn(".github/workflows/ci.yml", diff_page["protected_paths_touched"])

        # Gates not configured blocks merge & review with GATES_NOT_CONFIGURED (after protected approval)
        authorize_candidate_protected_paths(
            self.store, mission.mission_id, cand_id, approved=True, comment="Confirmed CI edit"
        )
        # Complete workflow now that node is approved
        done_run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_write_exec))
        self.assertEqual(done_run.status, "completed")

        with self.assertRaises(MissionError) as gate_err:
            self.scheduler.merge_service.validate_candidate_merge_preconditions(mission.mission_id, cand_id)
        self.assertEqual(gate_err.exception.code, "GATES_NOT_CONFIGURED")

        # Configure gate commands later -> run candidate gates!
        norm_gates, gates_sha = normalize_gate_commands(
            [("py-check", [sys.executable, "-c", "import app; assert app.VALUE == 99"])]
        )
        self.store.update_workflow_run_gate_commands(
            mission.mission_id,
            json.dumps(norm_gates, separators=(",", ":"), ensure_ascii=False),
            gates_sha,
        )
        refreshed_wf = self.store.get_workflow_run(mission.mission_id)
        assert refreshed_wf is not None
        cand_v1 = self.store.get_workflow_candidate(cand_id)
        assert cand_v1 is not None

        gates_ok, _, _ = asyncio.run(
            run_candidate_gates(
                self.store,
                refreshed_wf,
                cand_v1,
                gate_runner=self.gate_runner,
                require_sandboxed_gates=False,
                expected_repo_root=self.repo,
                managed_worktree_root=self.wt_root,
            )
        )
        self.assertTrue(gates_ok)

        # High-risk independent reviewer: `codex` contributed -> `codex` rejected (`INDEPENDENT_REVIEWER_UNAVAILABLE`)!
        async def _ok_review_exec(msn, cand, diff_b, target_sha, prov, model):
            return {
                "output_text": json.dumps(
                    {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": cand.target_base_commit_sha,
                        "reviewed_head_sha": cand.candidate_head_sha,
                        "full_diff_reviewed": True,
                    }
                )
            }

        with self.assertRaises(MissionError) as rev_err:
            asyncio.run(
                run_candidate_review(
                    self.store,
                    mission,
                    refreshed_wf,
                    cand_id,
                    reviewer_provider="codex",
                    reviewer_model="gpt-5.4",
                    require_sandboxed_gates=False,
                    review_executor=_ok_review_exec,
                )
            )
        self.assertEqual(rev_err.exception.code, "INDEPENDENT_REVIEWER_UNAVAILABLE")

        # Using independent `antigravity` reviewer passes and marks `ready_to_merge`!
        rev1 = asyncio.run(
            run_candidate_review(
                self.store,
                mission,
                refreshed_wf,
                cand_id,
                reviewer_provider="antigravity",
                reviewer_model="gemini-4-hydrogen",
                require_sandboxed_gates=False,
                review_executor=_ok_review_exec,
            )
        )
        self.assertEqual(rev1.verdict, "approved")

        # Verify P2: binding_snapshot_sha256 binds workflow_snapshot_sha256 and plan_output_sha256
        pre_chk_v1 = self.scheduler.merge_service.validate_candidate_merge_preconditions(mission.mission_id, cand_id)
        diff_plan_b = compute_candidate_binding_snapshot_sha256(
            mission_id=mission.mission_id,
            candidate_id=cand_id,
            candidate_head_sha=cand_v1.candidate_head_sha,
            target_base_commit_sha=cand_v1.target_base_commit_sha,
            workflow_snapshot_sha256=refreshed_wf.snapshot_sha256,
            plan_output_sha256="p" * 64,
            gate_commands_sha256=refreshed_wf.gate_commands_sha256,
            gate_receipt_ids_sha256=pre_chk_v1["gate_receipt_ids_sha256"],
        )
        diff_wf_b = compute_candidate_binding_snapshot_sha256(
            mission_id=mission.mission_id,
            candidate_id=cand_id,
            candidate_head_sha=cand_v1.candidate_head_sha,
            target_base_commit_sha=cand_v1.target_base_commit_sha,
            workflow_snapshot_sha256="w" * 64,
            plan_output_sha256=cand_v1.plan_output_sha256,
            gate_commands_sha256=refreshed_wf.gate_commands_sha256,
            gate_receipt_ids_sha256=pre_chk_v1["gate_receipt_ids_sha256"],
        )
        self.assertNotEqual(diff_plan_b, pre_chk_v1["binding_snapshot_sha256"])
        self.assertNotEqual(diff_wf_b, pre_chk_v1["binding_snapshot_sha256"])

        # Advance main target branch -> re-review WITHOUT rebase MUST be rejected (`TARGET_BRANCH_MOVED_REQUIRES_REBASE`),
        # and CAS/merge precheck rejects too!
        (self.repo / "upstream_note.txt").write_text("main advanced\n", encoding="utf-8")
        _git_ok(self.repo, "add", "upstream_note.txt")
        _git_ok(self.repo, "commit", "-m", "main moved ahead")

        with self.assertRaises(MissionError) as stale_rev_err:
            asyncio.run(
                run_candidate_review(
                    self.store,
                    mission,
                    refreshed_wf,
                    cand_id,
                    reviewer_provider="antigravity",
                    reviewer_model="gemini-4-hydrogen",
                    require_sandboxed_gates=False,
                    review_executor=_ok_review_exec,
                )
            )
        self.assertEqual(stale_rev_err.exception.code, "TARGET_BRANCH_MOVED_REQUIRES_REBASE")

        with self.assertRaises(MergePreconditionError):
            self.scheduler.merge_service.execute_candidate_merge(mission.mission_id, cand_id)

        # Explicit Rebase -> creates immutable v2 while marking v1 `superseded`!
        cand_v2 = rebase_workflow_candidate(
            self.store,
            WorkspaceManager(),
            mission,
            refreshed_wf,
            cand_id,
            managed_worktree_root=self.wt_root,
        )
        self.assertEqual(cand_v2.version_no, 2)
        self.assertEqual(cand_v2.supersedes_candidate_id, cand_id)
        old_v1 = self.store.get_workflow_candidate(cand_id)
        assert old_v1 is not None
        self.assertEqual(old_v1.status, "superseded")

        # Protected auth, L2 gates, and L3 review must be refreshed for v2 before dual-SHA CAS merge succeeds
        authorize_candidate_protected_paths(
            self.store, mission.mission_id, cand_v2.candidate_id, approved=True, comment="Confirmed v2"
        )
        gates_ok2, gate_evs2, gate_ids_sha2 = asyncio.run(
            run_candidate_gates(
                self.store,
                refreshed_wf,
                cand_v2,
                gate_runner=self.gate_runner,
                require_sandboxed_gates=False,
                expected_repo_root=self.repo,
                managed_worktree_root=self.wt_root,
            )
        )
        self.assertTrue(gates_ok2)
        rev2 = asyncio.run(
            run_candidate_review(
                self.store,
                mission,
                refreshed_wf,
                cand_v2.candidate_id,
                reviewer_provider="antigravity",
                reviewer_model="gemini-4-hydrogen",
                require_sandboxed_gates=False,
                review_executor=_ok_review_exec,
            )
        )

        # Snapshot mismatch MUST fail before mutating Git refs
        with self.assertRaises(MissionError) as snap_err:
            self.scheduler.merge_service.execute_candidate_merge(
                mission.mission_id,
                cand_v2.candidate_id,
                expected_reviewed_candidate_sha="0" * 40,
            )
        self.assertEqual(snap_err.exception.code, "MERGE_CONFIRMATION_SNAPSHOT_MISMATCH")

        # Real dual-SHA CAS atomic merge!
        pre = self.scheduler.merge_service.validate_candidate_merge_preconditions(mission.mission_id, cand_v2.candidate_id)
        auth = self.scheduler.merge_service.execute_candidate_merge(
            mission.mission_id,
            cand_v2.candidate_id,
            expected_receipt_id=rev2.receipt_id,
            expected_binding_snapshot_sha256=pre["binding_snapshot_sha256"],
            expected_target_base_commit_sha=cand_v2.target_base_commit_sha,
            expected_candidate_ref=f"refs/heads/{cand_v2.branch_name}",
            expected_reviewed_candidate_sha=cand_v2.candidate_head_sha,
            expected_target_ref="refs/heads/main",
            expected_old_target_sha=rev2.target_head_sha_at_review,
            expected_diff_sha256=rev2.diff_sha256,
            expected_gate_receipt_ids_sha256=gate_ids_sha2,
        )
        self.assertEqual(auth.status, "merged")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 99\n")
        self.assertTrue((self.repo / ".github" / "workflows" / "ci.yml").exists())
        merged_cand = self.store.get_workflow_candidate(cand_v2.candidate_id)
        assert merged_cand is not None
        self.assertEqual(merged_cand.status, "merged")

    def test_c3_serial_chaining_preserves_target_base_and_parallel_merge_handles_clean_and_conflict(self) -> None:
        # 1. Serial relay A(codex) -> review -> B(antigravity): B inherits A1 while target_base_commit_sha remains H0!
        serial_graph = {
            "format_version": 2,
            "nodes": [
                _node("exec_a", "execute", "实现A", provider="codex", execution_mode="modify_code"),
                _node("rev_mid", "review", "中间审阅", provider="antigravity", native_model="gemini-4-hydrogen", review_target="candidate_diff"),
                _node("exec_b", "execute", "接力实现B", provider="antigravity", native_model="gemini-4-hydrogen", execution_mode="modify_code"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "exec_a", "target_node_id": "rev_mid"},
                {"edge_id": "e2", "source_node_id": "rev_mid", "target_node_id": "exec_b"},
            ],
        }
        m_serial, wf_serial = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Serial Relay Test",
            prompt="串行接力测试",
            workflow=serial_graph,
            gate_commands=[("py-ok", [sys.executable, "-c", "print('ok')"])],
        )

        async def _serial_exec(msn, spec, sources, cwd):
            if spec.node_id == "exec_a":
                (cwd / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="A done")
            if spec.node_id == "rev_mid":
                candidate = next(c for c in self.store.list_workflow_candidates(msn.mission_id) if c.node_id == "exec_a")
                return _formal_code_review(candidate)
            # exec_b sees A's worktree state!
            assert (cwd / "app.py").read_text(encoding="utf-8") == "VALUE = 10\n"
            (cwd / "helper.py").write_text("HELPER = 'v2'\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="B done")

        done_serial = asyncio.run(self.scheduler.run_workflow(m_serial.mission_id, node_executor=_serial_exec))
        self.assertEqual(done_serial.status, "completed")
        node_b = self.store.get_workflow_node_run(m_serial.mission_id, "exec_b")
        assert node_b is not None and node_b.candidate_id is not None
        cand_b = self.store.get_workflow_candidate(node_b.candidate_id)
        assert cand_b is not None
        # B's worktree_start_commit_sha == A1, target_base_commit_sha == H0, contributing_providers == ["codex", "antigravity"]!
        node_a = self.store.get_workflow_node_run(m_serial.mission_id, "exec_a")
        assert node_a is not None
        self.assertEqual(cand_b.target_base_commit_sha, self.base_sha)
        self.assertEqual(cand_b.worktree_start_commit_sha, node_a.candidate_head_sha)
        self.assertEqual(json.loads(cand_b.contributing_providers_json), ["codex", "antigravity"])
        self.assertEqual(sorted(json.loads(cand_b.files_changed_json)), ["app.py", "helper.py"])

        # 2. Parallel diamond clean auto-merge: A (app.py) + B (helper.py) -> C
        clean_graph = {
            "format_version": 2,
            "nodes": [
                _node("p_a", "execute", "并行A", provider="codex", execution_mode="modify_code"),
                _node("p_b", "execute", "并行B", provider="codex", execution_mode="modify_code"),
                _node("p_c", "execute", "汇合C", provider="antigravity", native_model="gemini-4-hydrogen", execution_mode="modify_code"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "p_a", "target_node_id": "p_c"},
                {"edge_id": "e2", "source_node_id": "p_b", "target_node_id": "p_c"},
            ],
        }
        m_clean, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Parallel Clean", prompt="并行无冲突", workflow=clean_graph
        )

        async def _parallel_clean_exec(msn, spec, sources, cwd):
            if spec.node_id == "p_a":
                (cwd / "app.py").write_text("VALUE = 111\n", encoding="utf-8")
            elif spec.node_id == "p_b":
                (cwd / "helper.py").write_text("HELPER = 'clean_b'\n", encoding="utf-8")
            elif spec.node_id == "p_c":
                assert (cwd / "app.py").read_text(encoding="utf-8") == "VALUE = 111\n"
                assert (cwd / "helper.py").read_text(encoding="utf-8") == "HELPER = 'clean_b'\n"
                (cwd / "combined.txt").write_text("merged ok\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text=f"{spec.node_id} done")

        done_clean = asyncio.run(self.scheduler.run_workflow(m_clean.mission_id, node_executor=_parallel_clean_exec))
        clean_nodes = [(n.node_id, n.status, n.error_code, n.error_message) for n in self.store.list_workflow_node_runs(m_clean.mission_id)]
        self.assertEqual(done_clean.status, "completed", f"node states: {clean_nodes}")
        node_pc = self.store.get_workflow_node_run(m_clean.mission_id, "p_c")
        assert node_pc is not None and node_pc.candidate_id is not None
        cand_pc = self.store.get_workflow_candidate(node_pc.candidate_id)
        assert cand_pc is not None
        self.assertEqual(cand_pc.target_base_commit_sha, self.base_sha)
        self.assertEqual(len(json.loads(cand_pc.parent_candidate_ids_json)), 2)

        # 3. Parallel conflict: A & B both edit app.py differently -> C pauses (`paused_conflict`), A & B candidates stay intact, pick_candidate recovers!
        m_conf, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Parallel Conflict", prompt="并行冲突保现场", workflow=clean_graph
        )

        async def _parallel_conflict_exec(msn, spec, sources, cwd):
            if spec.node_id == "p_a":
                (cwd / "app.py").write_text("VALUE = 777\n", encoding="utf-8")
            elif spec.node_id == "p_b":
                (cwd / "app.py").write_text("VALUE = 888\n", encoding="utf-8")
            elif spec.node_id == "p_c":
                # After picking p_a cleanly
                assert (cwd / "app.py").read_text(encoding="utf-8") == "VALUE = 777\n"
                (cwd / "extra.py").write_text("OK = True\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text=f"{spec.node_id} done")

        progress = {"tests_requested": True, "l2_self_heal_round": 1}
        self.store.update_workflow_node_run(m_conf.mission_id, "p_c", conflict_info_json=progress)
        paused_conf = asyncio.run(self.scheduler.run_workflow(m_conf.mission_id, node_executor=_parallel_conflict_exec))
        self.assertEqual(paused_conf.status, "paused_for_human")
        node_conf_c = self.store.get_workflow_node_run(m_conf.mission_id, "p_c")
        assert node_conf_c is not None
        self.assertEqual(node_conf_c.status, "paused_conflict")
        self.assertEqual(node_conf_c.error_code, "CANDIDATE_MERGE_CONFLICT")
        conf_info = json.loads(node_conf_c.conflict_info_json)
        self.assertIn("app.py", conf_info["conflicted_files"])

        # Original A & B candidates MUST still be active & intact!
        cands_conf = self.store.list_workflow_candidates(m_conf.mission_id)
        self.assertEqual(len(cands_conf), 2)
        self.assertTrue(all(c.status == "active" for c in cands_conf))
        cand_a = next(c for c in cands_conf if c.node_id == "p_a")

        # Resolve by `pick_candidate` selecting A -> resumes & completes C from A!
        resolved = self.scheduler.resolve_write_conflict(
            m_conf.mission_id, "p_c", action="pick_candidate", candidate_id=cand_a.candidate_id
        )
        self.assertEqual(resolved["workflow_status"], "running")
        # Simulate a shutdown before the worktree path was saved on the selected branch.
        self.store.update_workflow_node_run(m_conf.mission_id, "p_c", attempt_no=2, status="running")
        self.scheduler.suspend_for_shutdown(m_conf.mission_id, reason="WINDOW_CLOSED")
        paused = self.store.get_workflow_node_run(m_conf.mission_id, "p_c", attempt_no=2)
        self.assertEqual(json.loads(paused.conflict_info_json)["probe_state"], "worktree_missing")
        # An insert failure must leave the paused attempt recoverable.
        with patch.object(self.store, "_insert_workflow_node_run_locked", side_effect=RuntimeError("insert failed")):
            with self.assertRaisesRegex(RuntimeError, "insert failed"):
                self.scheduler.recover_write_node(m_conf.mission_id, "p_c", action="retry_clean")
        self.assertEqual(self.store.get_workflow_node_run(m_conf.mission_id, "p_c", attempt_no=2).status, "paused_unknown")
        self.scheduler.recover_write_node(m_conf.mission_id, "p_c", action="retry_clean")
        retried = self.store.get_workflow_node_run(m_conf.mission_id, "p_c", attempt_no=3)
        self.assertEqual(json.loads(retried.conflict_info_json), {**progress, "picked_candidate_id": cand_a.candidate_id})
        final_conf = asyncio.run(self.scheduler.run_workflow(m_conf.mission_id, node_executor=_parallel_conflict_exec))
        self.assertEqual(final_conf.status, "completed")
        latest_c = self.store.get_workflow_node_run(m_conf.mission_id, "p_c", attempt_no=3)
        assert latest_c is not None and latest_c.candidate_id is not None
        self.assertEqual(latest_c.status, "completed")

    def test_c4_worker_ndjson_candidate_gates_review_diff_and_cas_merge_e2e(self) -> None:
        import time

        test_db = self.tmp / "worker_c4.db"
        worker_script = Path(__file__).resolve().parent.parent / "nice" / "desktop_workflow_worker.py"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-E",
                str(worker_script),
                "--unsafe-test-db",
                str(test_db),
                "--mock-mode",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.repo),
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(req_id: int, method: str, params: dict) -> dict:
            frame = (json.dumps({"id": req_id, "method": method, "params": params}) + "\n").encode("utf-8")
            proc.stdin.write(frame)
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError(f"Worker EOF before response {req_id}")
                msg = json.loads(line.decode("utf-8"))
                if msg.get("id") == req_id:
                    return msg

        try:
            bind_res = rpc(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_c4"})
            self.assertTrue(bind_res["ok"])

            dag = {
                "format_version": 2,
                "nodes": [
                    _node(
                        "exec_write",
                        "execute",
                        "隔离写入测试",
                        provider="codex",
                        execution_mode="modify_code",
                    )
                ],
                "edges": [],
            }
            start_res = rpc(
                2,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_c4",
                    "goal": "Worker C4 full E2E",
                    "workflow": dag,
                    "mock_mode": True,
                },
            )
            self.assertTrue(start_res["ok"], start_res)
            mid = start_res["result"]["summary"]["mission_id"]

            detail = start_res["result"]
            deadline = time.monotonic() + 15.0
            while detail["workflow_run"]["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
                det = rpc(3, "get_mission_detail", {"mission_id": mid})
                detail = det["result"]
            self.assertEqual(detail["workflow_run"]["status"], "completed")
            cands = detail["workflow_run"]["candidates"]
            self.assertEqual(len(cands), 1)
            cand = cands[0]
            cid = cand["candidate_id"]
            self.assertFalse(cand["gates_configured"])
            self.assertFalse(cand["ready_to_merge"])
            self.assertTrue(cand["has_code_changes"])

            # Diff pagination RPC
            diff_res = rpc(4, "get_workflow_candidate_diff", {"mission_id": mid, "candidate_id": cid, "limit_chars": 2000})
            self.assertTrue(diff_res["ok"])
            self.assertIn("mock_exec_write.txt", diff_res["result"]["files_changed"])

            # Configure gates -> Run gates -> Run independent review
            cfg_res = rpc(
                5,
                "configure_workflow_gates",
                {"mission_id": mid, "gate_commands": [[sys.executable, "-c", "print('gate ok')"]]},
            )
            self.assertTrue(cfg_res["ok"], cfg_res)
            gate_res = rpc(6, "run_workflow_candidate_gates", {"mission_id": mid, "candidate_id": cid})
            self.assertTrue(gate_res["ok"], gate_res)
            self.assertTrue(gate_res["result"]["gate_run_result"]["passed"])

            rev_res = rpc(
                7,
                "run_workflow_candidate_review",
                {
                    "mission_id": mid,
                    "candidate_id": cid,
                    "reviewer_provider": "antigravity",
                    "reviewer_model": "gemini-4-hydrogen",
                    "mock_mode": True,
                },
            )
            self.assertTrue(rev_res["ok"], rev_res)
            upd_cand = rev_res["result"]["workflow_run"]["candidates"][0]
            self.assertTrue(upd_cand["ready_to_merge"])
            snap = upd_cand["pending_merge_confirmation"]
            self.assertIsNotNone(snap)

            # Missing native confirmation MUST fail
            no_native = rpc(
                8,
                "confirm_workflow_candidate_merge",
                {**snap, "human_confirmed_native_dialog": False},
            )
            self.assertFalse(no_native["ok"])
            self.assertEqual(no_native["error"]["code"], "NATIVE_AUTH_REQUIRED")

            # Valid native confirmation + dual SHA snapshot MUST succeed and land file on main
            ok_merge = rpc(
                9,
                "confirm_workflow_candidate_merge",
                {**snap, "human_confirmed_native_dialog": True},
            )
            self.assertTrue(ok_merge["ok"], ok_merge)
            merged_cand = ok_merge["result"]["workflow_run"]["candidates"][0]
            self.assertEqual(merged_cand["status"], "merged")
            self.assertTrue((self.repo / "mock_exec_write.txt").exists())

            # The same desktop RPCs on an unchecked final review must never treat a click as L2/L3.
            dag["nodes"] = [
                _node("change", "execute", "Deliver", execution_mode="modify_code"),
                _node("verify", "review", "Verify", provider="antigravity", native_model="gemini-4-hydrogen",
                      review_target="candidate_diff", pause_after_complete=True),
            ]
            dag["edges"] = [{"edge_id": "verify_it", "source_node_id": "change", "target_node_id": "verify"}]
            start = rpc(11, "start_mission", {"repo_path": str(self.repo), "workspace_handle": "w_c4",
                        "goal": "Deliver with verification", "workflow": dag, "mock_mode": True})
            self.assertTrue(start["ok"], start)
            mid = start["result"]["summary"]["mission_id"]
            def settled():
                deadline = time.monotonic() + 15
                while True:
                    detail = rpc(12, "get_mission_detail", {"mission_id": mid})["result"]
                    if detail["workflow_run"]["status"] != "running" or time.monotonic() >= deadline:
                        return detail
                    time.sleep(.05)
            detail = settled()
            self.assertEqual(detail["workflow_run"]["status"], "paused_for_human")
            rev = next(n for n in detail["workflow_run"]["nodes"] if n["node_id"] == "verify")
            self.assertEqual(rev["error_code"], "GATES_NOT_CONFIGURED")
            cp = {"mission_id": mid, "node_id": "verify", "owner_generation": detail["summary"]["owner_generation"],
                  "attempt_no": rev["attempt_no"], "action": "continue"}
            cand = detail["workflow_run"]["candidates"][0]
            cid = cand["candidate_id"]
            self.assertEqual(rpc(13, "confirm_workflow_checkpoint", cp)["error"]["code"], "GATES_NOT_CONFIGURED")
            self.assertTrue(rpc(14, "configure_workflow_gates", {"mission_id": mid,
                                "gate_commands": [[sys.executable, "-c", "pass"]]})["ok"])
            self.assertEqual(rpc(15, "confirm_workflow_checkpoint", cp)["error"]["code"], "L2_GATE_EVIDENCE_INVALID")
            blocked = settled()["workflow_run"]
            self.assertEqual(blocked["status"], "paused_for_human")
            self.assertFalse(blocked["candidates"][0]["ready_to_merge"])
            self.assertFalse(blocked["candidates"][0]["merge_authorizations"])
            self.assertTrue(rpc(16, "run_workflow_candidate_gates",
                                {"mission_id": mid, "candidate_id": cid})["result"]["gate_run_result"]["passed"])
            retry = rpc(17, "confirm_workflow_checkpoint", cp)
            self.assertTrue(retry["ok"], retry)
            self.assertEqual(retry["result"]["checkpoint"]["workflow_status"], "running")
            paused = settled()["workflow_run"]
            reviewed = next(n for n in paused["nodes"] if n["node_id"] == "verify")
            self.assertEqual((reviewed["status"], reviewed["review_verdict"]), ("awaiting_human", "approved"))
            self.assertEqual(rpc(18, "confirm_workflow_checkpoint", cp)["result"]["checkpoint"]["workflow_status"], "completed")

            # Replacing a large tracked fixture stops inline review *before* the L2 check.
            (self.repo / "mock_change.txt").write_text("tracked sample line under review\n" * 12000, encoding="utf-8")
            _git_ok(self.repo, "add", "mock_change.txt")
            _git_ok(self.repo, "commit", "-m", "Seed large review fixture")
            large = rpc(19, "start_mission", {"repo_path": str(self.repo), "workspace_handle": "w_c4",
                        "goal": "Shorten the sample", "workflow": dag, "mock_mode": True})
            self.assertTrue(large["ok"], large)
            mid = large["result"]["summary"]["mission_id"]
            detail = settled()
            rev = next(n for n in detail["workflow_run"]["nodes"] if n["node_id"] == "verify")
            self.assertEqual((rev["status"], rev["error_code"]), ("awaiting_human", "FORMAL_REVIEW_REQUIRED"))
            blocked = rpc(20, "confirm_workflow_checkpoint", {**cp, "mission_id": mid,
                          "owner_generation": detail["summary"]["owner_generation"], "attempt_no": rev["attempt_no"]})
            self.assertEqual(blocked["error"]["code"], "CANDIDATE_REVIEW_NOT_APPROVED")
            after = settled()["workflow_run"]
            self.assertEqual(after["status"], "paused_for_human")
            self.assertEqual(next(n for n in after["nodes"] if n["node_id"] == "verify"), rev)
            self.assertFalse(after["candidates"][0]["gates_configured"])
            self.assertFalse(after["candidates"][0]["reviews"])
            self.assertFalse(after["candidates"][0]["merge_authorizations"])
        finally:
            try:
                rpc(99, "shutdown_graceful", {})
            except Exception:
                pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            proc.terminate()
            proc.wait(timeout=5)

    def test_requirements_only_restart_affected_work_at_handoff(self):
        from nice.core.rework import ledger, limits
        from nice.core.workflow_changes import continuation
        graph = {"format_version": 2, "nodes": [
            _node("plan", "plan", "Plan"),
            _node("write", "execute", "Write", execution_mode="modify_code"),
            _node("review", "review", "Review", provider="antigravity", native_model="gemini-4-hydrogen",
                  review_target="candidate_diff"),
        ], "edges": [{"edge_id": a, "source_node_id": a, "target_node_id": b}
                     for a, b in [("plan", "write"), ("write", "review")]]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Continue", prompt="Update app.py", workflow=graph,
            gate_commands=[("test", [sys.executable, "-c", "assert 1"])],
        )
        mid = mission.mission_id
        calls = []
        def add(text):
            return self.scheduler.add_requirement(mid, "write", mission.owner_generation, text)

        async def execute(m, spec, sources, cwd):
            calls.append(spec.kind)
            if spec.kind == "plan":
                self.assertEqual(add("保留原功能"), 1)
                return WorkflowNodeExecutionResult(output_text="Plan")
            self.assertIn("保留原功能", m.goal)
            if spec.kind == "review":
                self.assertIn("第二个要求", m.goal)
                if calls.count("review") == 1:
                    self.assertEqual(add("终审期间的新要求"), 3)
                else:
                    self.assertIn("终审期间的新要求", m.goal)
                return _formal_code_review(self.store.list_workflow_candidates(mid)[-1])
            attempt = calls.count("execute")
            if attempt == 1:
                self.assertEqual(add("第二个要求"), 2)
                self.assertEqual(add("一并处理"), 2)
                self.assertNotIn("第二个要求", m.goal)
            else:
                self.assertIn("一并处理", m.goal)
                self.assertEqual((cwd / "app.py").read_text(), str(attempt - 1))
            (cwd / "app.py").write_text(str(attempt))
            return WorkflowNodeExecutionResult(output_text=f"done {attempt}")

        run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        rows = self.store.list_workflow_node_runs(mid)
        self.assertEqual(run.status, "completed", [(n.title, n.error_message) for n in rows])
        self.assertEqual(calls, ["plan", "execute", "execute", "review", "execute", "review"])
        self.assertEqual(ledger(rows, limits())["total"], 0)
        self.assertEqual(len(self.store.workflow_requirements(mid)), 4)
        with self.assertRaises(MissionError):
            add("太晚")
        follow = continuation(self.store, self.repo, mid, mission.owner_generation, "调速")
        self.assertEqual(follow["workflow"], json.loads(run.snapshot_json)["workflow"])
        self.assertEqual(follow["gate_commands"][0]["argv"], [sys.executable, "-c", "assert 1"])
        self.assertIn("done 3", follow["prompt"])
        self.assertIn("终审期间的新要求", follow["prompt"])
        self.assertEqual(self.store.get_mission(mid).goal, "Update app.py")

        # Starting the child must resolve the current branch tip, not the parent's frozen SHA.
        import io
        from nice.desktop_workflow_worker import WorkflowWorkerServer
        worker = WorkflowWorkerServer(state_root=self.tmp, in_stream=io.BytesIO(), out_stream=io.BytesIO(),
                                      default_mock_mode=True, enable_live_discovery=False)
        worker._store, worker._dag_scheduler, worker._bound_repo_root = self.store, self.scheduler, self.repo
        (self.repo / "helper.py").write_text("v2")
        _git_ok(self.repo, "commit", "-am", "new baseline")
        args = dict(mission_id=mid, owner_generation=mission.owner_generation, request="继续改")
        with patch.object(worker, "_spawn_dag_mission_task") as launch:
            with self.assertRaises(MissionError):
                worker._handle_request(1, "continue_wish", {**args, "owner_generation": -1})
            result = worker._handle_request(2, "continue_wish", args)
            launch.assert_called_once()
        child = result["workflow_run"]
        self.assertEqual(child["base_commit_sha"], get_branch_head_sha(self.repo, "main"))
        self.assertNotEqual(child["base_commit_sha"], run.base_commit_sha)
        self.assertEqual(child["parent_mission_id"], mid)
        self.assertEqual(child["gate_commands_sha256"], run.gate_commands_sha256)
        self.assertEqual(child["snapshot"], json.loads(run.snapshot_json)["workflow"])
        self.assertEqual(self.store.get_workflow_run(mid).status, "completed")

    def test_review_pool_excludes_unavailable_apis_and_transient_throttling(self):
        from nice.core.workflow_changes import exhausted_quota, review_pool
        self.assertFalse(exhausted_quota("serverOverloaded", "retry later"))
        self.assertFalse(exhausted_quota("rate_limited_429", "429"))
        self.assertTrue(exhausted_quota("usageLimitExceeded", ""))
        self.assertEqual(review_pool([
            {"provider": "codex", "native_model": "gpt-6.2-sol", "available": False},
            {"provider": "opencode", "native_model": "external/paid", "available": True},
        ]), [])

    def test_substitute_is_independent_readonly_same_commit_and_one_retry(self):
        from nice.core.budget import QuotaBlockedBeforeDispatchError
        for failure in ("quota", "double", "timeout", "repeated", "verdict"):
            graph = {"format_version": 2, "nodes": [
                _node("write", "execute", "Write", provider="claude_code", native_model="sonnet",
                      execution_mode="modify_code"),
                _node("review", "review", "Review", provider="codex", native_model="gpt-6.2-sol",
                      review_target="candidate_diff"),
            ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "review"}]}
            mission, _ = self.scheduler.create_workflow_mission(
                repo_root=self.repo, title="Review recovery", prompt="Update app.py", workflow=graph,
                models_catalog=[{"provider": "codex", "native_model": "gpt-6.2-sol", "available": True},
                                {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "available": True}],
                gate_commands=[("test", [sys.executable, "-c", "assert 1"])],
            )
            mid = mission.mission_id
            calls = []
            async def execute(m, spec, sources, cwd):
                if spec.kind == "execute":
                    (cwd / "app.py").write_text("new")
                    return WorkflowNodeExecutionResult(output_text="implementation")
                cand, = self.store.list_workflow_candidates(mid)
                calls.append((spec.model.provider, cand.candidate_head_sha))
                if failure == "verdict":
                    return WorkflowNodeExecutionResult(output_text='{"verdict":"REVIEW_FAIL","approved":false}')
                if failure == "timeout" or (failure == "repeated" and len(calls) == 1) or (failure == "double" and len(calls) == 2):
                    raise TimeoutError()
                if len(calls) == 1:
                    raise QuotaBlockedBeforeDispatchError(reason_code="CODEX_ORDINARY_USAGE_DISALLOWED",
                                                          message="exhausted", provider="codex")
                return _formal_code_review(cand)
            run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
            rows = self.store.list_latest_workflow_node_runs(mid)
            self.assertEqual([p for p, _ in calls], {"quota": ["codex", "antigravity"],
                             "double": ["codex", "antigravity"], "timeout": ["codex", "codex"],
                             "repeated": ["codex", "antigravity"], "verdict": ["codex"]}[failure], [(r.title, r.error_message) for r in rows])
            self.assertEqual(len(set(sha for _, sha in calls)), 1)
            if failure in ("quota", "repeated"):
                self.assertEqual(run.status, "completed")
                self.assertEqual(self.store.list_workflow_candidate_reviews(
                    self.store.list_workflow_candidates(mid)[0].candidate_id)[0].reviewer_provider, "antigravity")
            else:
                self.assertEqual(run.status, "paused_for_human")

    def _start_timeout_workflow(self, timeouts):
        calls = []
        graph = {"format_version": 2, "nodes": [
            _node("write", "execute", "Write", execution_mode="modify_code"),
            _node("review", "review", "Review", provider="antigravity", native_model="gemini-4-hydrogen",
                  review_target="candidate_diff"),
        ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "review"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Review recovery", prompt="Update app.py", workflow=graph,
            gate_commands=[("test", [sys.executable, "-c", "assert 1"])],
        )
        mid = mission.mission_id

        async def execute(_mission, spec, sources, cwd):
            calls.append(spec.kind)
            if spec.kind == "review":
                if calls.count("review") <= timeouts:
                    raise TimeoutError()
                return _formal_code_review(self.store.list_workflow_candidates(mid)[0])
            (cwd / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Implementation ready")

        run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        self.assertEqual(calls, ["execute", "review", "review"])
        return mission, run, calls, execute

    def test_review_timeout_retry_keeps_candidate_and_can_resume(self) -> None:
        self.assertEqual(review_timeout_s("high", 0), 480)
        self.assertEqual(review_timeout_s("high", 100_000, retry=True), 900)
        m, run, calls, execute = self._start_timeout_workflow(2)
        mid = m.mission_id
        self.assertEqual(run.status, "paused_for_human")
        self.assertEqual(self.store.get_mission(mid).pause_reason, "REVIEW_TIMEOUT")
        self.scheduler.confirm_node_checkpoint(mid, "review", expected_attempt_no=1, expected_generation=m.owner_generation)
        self.assertEqual(self.store.get_workflow_node_run(mid, "review").status, "ready")
        done = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        self.assertEqual(done.status, "completed")
        self.assertEqual(calls, ["execute", "review", "review", "review"])
        self.assertEqual(len(self.store.list_workflow_candidates(mid)), 1)

    def test_transient_review_timeout_recovers_automatically(self) -> None:
        m, run, _, _ = self._start_timeout_workflow(1)
        self.assertEqual(run.status, "completed")
        self.assertEqual(self.store.get_workflow_node_run(m.mission_id, "review").review_verdict, "approved")
        self.assertEqual(len(self.store.list_workflow_candidates(m.mission_id)), 1)

    def test_manual_merge_after_review_timeout_completes_only_the_matching_workflow(self) -> None:
        mission, paused, _, _ = self._start_timeout_workflow(2)
        mid = mission.mission_id
        self.assertEqual(paused.status, "paused_for_human")
        candidate, = self.store.list_workflow_candidates(mid)

        async def review(_mission, cand, *_args):
            return {"output_text": _formal_code_review(cand).output_text}

        evidence = asyncio.run(run_candidate_review(
            self.store, mission, paused, candidate.candidate_id,
            reviewer_provider="antigravity", reviewer_model="gemini-4-hydrogen", reasoning_level="low",
            require_sandboxed_gates=False, review_executor=review,
        ))
        self.assertEqual(self.store.get_mission(mid).status, "paused_for_human")
        auth = self.scheduler.merge_service.execute_candidate_merge(mid, candidate.candidate_id)
        self.assertEqual(auth.status, "merged")
        self.assertEqual(self.store.get_mission(mid).status, "completed")
        self.assertEqual(self.store.get_mission(mid).pause_reason, "")
        self.assertEqual(self.store.get_workflow_run(mid).status, "completed")
        self.assertEqual(self.store.get_workflow_node_run(mid, "review").error_code, "REVIEW_TIMEOUT")
        recent = {n.node_id: n for n in self.store.list_latest_workflow_node_runs(mid)}
        self.assertEqual([n.status for n in recent.values()], ["completed", "completed"])
        retry = recent["review"]
        self.assertEqual((retry.attempt_no, retry.review_verdict, retry.reasoning_level), (2, "approved", "low"))
        self.assertEqual(json.loads(retry.output_json)["receipt_id"], evidence.receipt_id)
        self.assertEqual(self.store.reconcile_merged_reviews(), 0)

        # Recreate the old on-disk state: the merge was recorded but the node was never reconciled.
        self.store._conn.execute("DELETE FROM workflow_node_runs WHERE id = ?", (retry.id,))
        self.store.update_workflow_run_status(mid, "failed", pause_reason="WORKFLOW_NODE_FAILED")
        self.store.update_workflow_node_run(mid, "review", status="failed", error_code="TimeoutError")
        self.store.update_workflow_node_run(mid, "write", status="failed")
        self.assertEqual(self.store.reconcile_merged_reviews(mid), 0)
        self.store.update_workflow_node_run(mid, "write", status="completed")
        self.store.update_workflow_node_run(mid, "review", candidate_head_sha="f" * 40)
        self.assertEqual(self.store.reconcile_merged_reviews(mid), 0)
        self.store.update_workflow_node_run(mid, "review", candidate_head_sha=candidate.candidate_head_sha)
        self.assertEqual(self.store.reconcile_merged_reviews(), 1)
        self.assertEqual(self.store.get_workflow_run(mid).updated_at, auth.updated_at)
        self.assertEqual(self.store.reconcile_merged_reviews(), 0)

    def test_c5_terminal_dag_reconciles_inflight_merge_on_recover(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("impl", "execute", "写入主逻辑", provider="codex", execution_mode="modify_code"),
            ],
            "edges": [],
        }
        norm_gates = [("ok", [sys.executable, "-c", "print('ok')"])]
        mission, wf_run = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Completed DAG Merge Recovery",
            prompt="完成后合并崩坏恢复",
            workflow=graph,
            gate_commands=norm_gates,
        )

        async def _write_exec(msn, spec, sources, cwd):
            (cwd / "app.py").write_text("VALUE = 777\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Updated app.py")

        done_run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_write_exec))
        self.assertEqual(done_run.status, "completed")
        cand = self.store.list_workflow_candidates(mission.mission_id)[0]
        gates_ok, _, _ = asyncio.run(
            run_candidate_gates(
                self.store,
                done_run,
                cand,
                gate_runner=self.gate_runner,
                require_sandboxed_gates=False,
                expected_repo_root=self.repo,
                managed_worktree_root=self.wt_root,
            )
        )
        self.assertTrue(gates_ok)

        async def _ok_rev(msn, c, diff_b, target_sha, prov, model):
            return {
                "output_text": json.dumps(
                    {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": c.target_base_commit_sha,
                        "reviewed_head_sha": c.candidate_head_sha,
                        "full_diff_reviewed": True,
                    }
                )
            }

        asyncio.run(
            run_candidate_review(
                self.store,
                mission,
                done_run,
                cand.candidate_id,
                reviewer_provider="antigravity",
                reviewer_model="gemini-4-hydrogen",
                require_sandboxed_gates=False,
                review_executor=_ok_rev,
            )
        )

        # Simulate crash RIGHT AFTER git target ref updated, BEFORE SQLite transitions out of `executing_git`!
        orig_transition = self.store.transition_workflow_merge_authorization

        def _crash_at_ref_landed(approval_id: str, **kwargs):
            if kwargs.get("status") == "ref_landed":
                raise RuntimeError("Simulated crash right after git update-ref while stuck in executing_git")
            return orig_transition(approval_id, **kwargs)

        self.store.transition_workflow_merge_authorization = _crash_at_ref_landed  # type: ignore[method-assign]
        try:
            with self.assertRaises(RuntimeError):
                self.scheduler.merge_service.execute_candidate_merge(
                    mission.mission_id,
                    cand.candidate_id,
                )
        finally:
            self.store.transition_workflow_merge_authorization = orig_transition  # type: ignore[method-assign]

        auths = self.store.list_workflow_merge_authorizations(mission.mission_id)
        self.assertEqual(len(auths), 1)
        self.assertEqual(auths[0].status, "executing_git")
        wf_now = self.store.get_workflow_run(mission.mission_id)
        assert wf_now is not None
        self.assertEqual(wf_now.status, "completed")

        from nice.desktop_workflow_worker import _serialize_workflow_candidates_dto

        serialized_inflight = _serialize_workflow_candidates_dto(self.store, mission, wf_now)
        self.assertEqual(len(serialized_inflight), 1)
        self.assertTrue(serialized_inflight[0]["has_inflight_merge"])
        self.assertFalse(serialized_inflight[0]["ready_to_merge"])
        self.assertIsNone(serialized_inflight[0]["pending_merge_confirmation"])

        # Recovery MUST reconcile open merge even though DAG status is already `completed`!
        rec = self.scheduler.recover_workflow_run(mission.mission_id)
        self.assertTrue(rec["recovered"], rec)
        self.assertEqual(rec["merge_reconcile"]["outcome"], "LANDED")
        self.assertEqual(rec["status"], "completed")

        serialized_done = _serialize_workflow_candidates_dto(self.store, mission, self.store.get_workflow_run(mission.mission_id) or wf_now)
        self.assertFalse(serialized_done[0]["has_inflight_merge"])

        auths_after = self.store.list_workflow_merge_authorizations(mission.mission_id)
        self.assertEqual(auths_after[0].status, "merged")
        cand_after = self.store.get_workflow_candidate(cand.candidate_id)
        assert cand_after is not None
        self.assertEqual(cand_after.status, "merged")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 777\n")

        # Second recover with no open merge now reports ALREADY_TERMINAL
        rec2 = self.scheduler.recover_workflow_run(mission.mission_id)
        self.assertFalse(rec2["recovered"])
        self.assertEqual(rec2["reason"], "ALREADY_TERMINAL")

    def test_c6_shutdown_suspends_write_node_and_nonblocking_gates_with_recovery_guards(self) -> None:
        import queue
        import threading
        import time

        # 1. Worker shutdown MUST suspend in-flight write node as `paused_unknown` (never `cancelled`)
        dirty_started = threading.Event()

        async def _slow_dirty_write(msn, spec, sources, cwd):
            (cwd / "dirty_wip.txt").write_text("unsaved worktree edit\n", encoding="utf-8")
            dirty_started.set()
            await asyncio.sleep(30.0)
            return WorkflowNodeExecutionResult(output_text="unreachable")

        self.scheduler._custom_node_executor = _slow_dirty_write
        dag_dirty = {
            "format_version": 2,
            "nodes": [
                _node("write_wip", "execute", "持续写入", provider="codex", execution_mode="modify_code"),
            ],
            "edges": [],
        }
        m_dirty, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Shutdown Suspension Test",
            prompt="窗口关闭保留未提交写入现场",
            workflow=dag_dirty,
        )

        loop = asyncio.new_event_loop()
        done_flag = threading.Event()

        def _run_bg() -> None:
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self.scheduler.run_workflow(m_dirty.mission_id))
            except asyncio.CancelledError:
                pass
            finally:
                done_flag.set()

        t_bg = threading.Thread(target=_run_bg, daemon=True)
        t_bg.start()
        self.assertTrue(dirty_started.wait(timeout=5.0))
        susp = self.scheduler.suspend_for_shutdown(m_dirty.mission_id, reason="WINDOW_CLOSED")
        self.assertTrue(susp["suspended"])
        self.assertEqual(susp["status"], "paused_for_human")
        self.assertIn("write_wip", susp["paused_unknown_nodes"])
        self.assertTrue(done_flag.wait(timeout=5.0))
        loop.close()

        wf_after_shut = self.store.get_workflow_run(m_dirty.mission_id)
        nr_after_shut = self.store.get_workflow_node_run(m_dirty.mission_id, "write_wip")
        assert wf_after_shut is not None and nr_after_shut is not None
        self.assertEqual(wf_after_shut.status, "paused_for_human")
        self.assertEqual(nr_after_shut.status, "paused_unknown")
        probe_info = json.loads(nr_after_shut.conflict_info_json)
        self.assertEqual(probe_info["probe_state"], "dirty_uncommitted")

        # Create a second mission owned by an already-exited PID so we can also test full takeover -> recovery flow
        dead_p = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead_p.pid
        dead_p.wait(timeout=10)

        m_dead, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Dead Owner Shutdown Suspension Test",
            prompt="原 Worker 退出后接管并恢复未提交写入",
            workflow=dag_dirty,
            worker_pid=dead_pid,
            worker_create_time_ns=12345,
        )
        dead_started = threading.Event()

        async def _slow_dirty_write_dead(msn, spec, sources, cwd):
            (cwd / "dead_wip.txt").write_text("dead owner worktree edit\n", encoding="utf-8")
            dead_started.set()
            await asyncio.sleep(30.0)
            return WorkflowNodeExecutionResult(output_text="unreachable")

        self.scheduler._custom_node_executor = _slow_dirty_write_dead
        loop2 = asyncio.new_event_loop()
        done_flag2 = threading.Event()

        def _run_bg2() -> None:
            asyncio.set_event_loop(loop2)
            try:
                loop2.run_until_complete(self.scheduler.run_workflow(m_dead.mission_id))
            except asyncio.CancelledError:
                pass
            finally:
                done_flag2.set()

        threading.Thread(target=_run_bg2, daemon=True).start()
        self.assertTrue(dead_started.wait(timeout=5.0))
        susp2 = self.scheduler.suspend_for_shutdown(m_dead.mission_id, reason="WINDOW_CLOSED")
        self.assertTrue(susp2["suspended"])
        self.assertTrue(done_flag2.wait(timeout=5.0))
        loop2.close()

        # 2. Subprocess NDJSON Worker tests:
        #    (a) live owner still alive -> `recover_workflow_write_node` rejected with OWNER_TREE_STILL_ALIVE
        #    (b) dead owner without takeover -> rejected with OWNER_TAKEOVER_REQUIRED
        #    (c) after `resume` + `force_takeover`, enforces native confirmation, owner_generation, attempt_no
        #    (d) `run_workflow_candidate_gates` does NOT block `ping` control requests!
        worker_script = Path(__file__).resolve().parent.parent / "nice" / "desktop_workflow_worker.py"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-E",
                str(worker_script),
                "--unsafe-test-db",
                str(self.db_path),
                "--mock-mode",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.repo),
        )
        assert proc.stdin is not None and proc.stdout is not None
        resp_q: queue.Queue[dict] = queue.Queue()

        def _reader() -> None:
            while True:
                ln = proc.stdout.readline()
                if not ln:
                    break
                try:
                    msg = json.loads(ln.decode("utf-8"))
                except Exception:
                    continue
                if "id" in msg:
                    resp_q.put(msg)

        threading.Thread(target=_reader, daemon=True).start()

        def send(req_id: int, method: str, params: dict) -> None:
            proc.stdin.write((json.dumps({"id": req_id, "method": method, "params": params}) + "\n").encode("utf-8"))
            proc.stdin.flush()

        def wait_id(target_id: int, timeout_s: float = 15.0) -> dict:
            deadline = time.monotonic() + timeout_s
            deferred: list[dict] = []
            try:
                while time.monotonic() < deadline:
                    rem = max(0.05, deadline - time.monotonic())
                    item = resp_q.get(timeout=rem)
                    if item.get("id") == target_id:
                        return item
                    deferred.append(item)
                raise TimeoutError(f"Timed out waiting for response id={target_id}")
            finally:
                for d in deferred:
                    resp_q.put(d)

        try:
            send(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_c6"})
            self.assertTrue(wait_id(1)["ok"])

            # (a) Original creator process (`m_dirty.worker_pid == unittest PID`) is STILL ALIVE:
            # New Worker MUST refuse recovering/committing `m_dirty`'s worktree (`OWNER_TREE_STILL_ALIVE`)!
            det_live = (send(20, "get_mission_detail", {"mission_id": m_dirty.mission_id}), wait_id(20))[1]
            live_gen = det_live["result"]["summary"]["owner_generation"]
            send(21, "recover_workflow_write_node", {
                "mission_id": m_dirty.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": live_gen,
                "attempt_no": 1,
                "human_confirmed_native_dialog": True,
            })
            r_live_owner = wait_id(21)
            self.assertFalse(r_live_owner["ok"])
            self.assertEqual(r_live_owner["error"]["code"], "OWNER_TREE_STILL_ALIVE")

            # (b) Dead owner `m_dead`: before Worker completes takeover -> `OWNER_TAKEOVER_REQUIRED`!
            det = (send(2, "get_mission_detail", {"mission_id": m_dead.mission_id}), wait_id(2))[1]
            cur_gen = det["result"]["summary"]["owner_generation"]
            send(22, "recover_workflow_write_node", {
                "mission_id": m_dead.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": cur_gen,
                "attempt_no": 1,
                "human_confirmed_native_dialog": True,
            })
            r_no_takeover = wait_id(22)
            self.assertFalse(r_no_takeover["ok"])
            self.assertEqual(r_no_takeover["error"]["code"], "OWNER_TAKEOVER_REQUIRED")

            # (c) Perform owner tree verification + takeover (`resume` -> `OWNER_TREE_EXIT_UNPROVEN` -> `force_takeover`)
            send(23, "recover_mission", {"mission_id": m_dead.mission_id, "owner_generation": cur_gen, "action": "resume"})
            r_resume = wait_id(23)
            self.assertTrue(r_resume["ok"], r_resume)
            self.assertFalse(r_resume["result"]["recovered"])
            self.assertEqual(r_resume["result"]["reason"], "OWNER_TREE_EXIT_UNPROVEN")

            send(24, "recover_mission", {
                "mission_id": m_dead.mission_id,
                "owner_generation": cur_gen,
                "action": "force_takeover",
                "human_confirmed_native_dialog": True,
            })
            r_takeover = wait_id(24)
            self.assertTrue(r_takeover["ok"], r_takeover)
            self.assertTrue(r_takeover["result"]["recovered"])
            taken_gen = r_takeover["result"]["owner_generation"]
            self.assertGreater(taken_gen, cur_gen)

            send(3, "recover_workflow_write_node", {
                "mission_id": m_dead.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": taken_gen,
                "attempt_no": 1,
                "human_confirmed_native_dialog": False,
            })
            r_no_native = wait_id(3)
            self.assertFalse(r_no_native["ok"])
            self.assertEqual(r_no_native["error"]["code"], "NATIVE_AUTH_REQUIRED")

            send(4, "recover_workflow_write_node", {
                "mission_id": m_dead.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": taken_gen + 99,
                "attempt_no": 1,
                "human_confirmed_native_dialog": True,
            })
            r_stale_gen = wait_id(4)
            self.assertFalse(r_stale_gen["ok"])
            self.assertEqual(r_stale_gen["error"]["code"], "STALE_MISSION_GENERATION")

            send(5, "recover_workflow_write_node", {
                "mission_id": m_dead.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": taken_gen,
                "attempt_no": 9,
                "human_confirmed_native_dialog": True,
            })
            r_stale_att = wait_id(5)
            self.assertFalse(r_stale_att["ok"])
            self.assertEqual(r_stale_att["error"]["code"], "STALE_NODE_ATTEMPT")

            # Valid recovery AFTER takeover commits dirty WIP edit and creates candidate
            send(6, "recover_workflow_write_node", {
                "mission_id": m_dead.mission_id,
                "node_id": "write_wip",
                "action": "commit_and_continue",
                "owner_generation": taken_gen,
                "attempt_no": 1,
                "human_confirmed_native_dialog": True,
            })
            r_rec_ok = wait_id(6)
            self.assertTrue(r_rec_ok["ok"], r_rec_ok)
            cid = r_rec_ok["result"]["candidate_id"]

            # Configure a 1.5s sleeping gate, launch `run_workflow_candidate_gates`,
            # and verify `ping` completes IMMEDIATELY before the gate finishes!
            send(7, "configure_workflow_gates", {
                "mission_id": m_dead.mission_id,
                "gate_commands": [[sys.executable, "-c", "import time; time.sleep(1.5); print('slow ok')"]],
            })
            self.assertTrue(wait_id(7)["ok"])

            t_gate_start = time.monotonic()
            send(10, "run_workflow_candidate_gates", {"mission_id": m_dead.mission_id, "candidate_id": cid})
            send(11, "ping", {})

            first_msg = resp_q.get(timeout=1.0)
            ping_elapsed = time.monotonic() - t_gate_start
            self.assertEqual(first_msg["id"], 11, f"Expected immediate ping response first, got {first_msg}")
            self.assertLess(ping_elapsed, 1.0)

            gate_done = wait_id(10, timeout_s=15.0)
            self.assertTrue(gate_done["ok"], gate_done)
            self.assertTrue(gate_done["result"]["gate_run_result"]["passed"])
        finally:
            try:
                send(99, "shutdown_graceful", {})
                wait_id(99, timeout_s=3.0)
            except Exception:
                pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            proc.terminate()
            proc.wait(timeout=5)

    def test_c7_inflight_merge_on_candidate_a_blocks_candidate_b_until_reconciled(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("write_a", "execute", "分支A修改", provider="codex", execution_mode="modify_code"),
                _node("write_b", "execute", "分支B修改", provider="codex", execution_mode="modify_code"),
            ],
            "edges": [],
        }
        norm_gates = [("ok", [sys.executable, "-c", "print('gate ok')"])]
        mission, wf_run = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Dual Candidate Unresolved Merge Guard",
            prompt="双候选未结合并并发锁检查",
            workflow=graph,
            gate_commands=norm_gates,
        )

        async def _dual_exec(msn, spec, sources, cwd):
            if spec.node_id == "write_a":
                (cwd / "app.py").write_text("VALUE = 100\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="Edited app.py in A")
            (cwd / "helper.py").write_text("HELPER = 'vB'\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Edited helper.py in B")

        done_run = asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_dual_exec))
        self.assertEqual(done_run.status, "completed")
        cands = {c.node_id: c for c in self.store.list_workflow_candidates(mission.mission_id)}
        cand_a = cands["write_a"]
        cand_b = cands["write_b"]

        async def _ok_rev(msn, c, diff_b, target_sha, prov, model):
            return {
                "output_text": json.dumps(
                    {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": c.target_base_commit_sha,
                        "reviewed_head_sha": c.candidate_head_sha,
                        "full_diff_reviewed": True,
                    }
                )
            }

        for cand in (cand_a, cand_b):
            ok_g, _, _ = asyncio.run(
                run_candidate_gates(
                    self.store,
                    done_run,
                    cand,
                    gate_runner=self.gate_runner,
                    require_sandboxed_gates=False,
                    expected_repo_root=self.repo,
                    managed_worktree_root=self.wt_root,
                )
            )
            self.assertTrue(ok_g)
            asyncio.run(
                run_candidate_review(
                    self.store,
                    mission,
                    done_run,
                    cand.candidate_id,
                    reviewer_provider="antigravity",
                    reviewer_model="gemini-4-hydrogen",
                    require_sandboxed_gates=False,
                    review_executor=_ok_rev,
                )
            )

        # Simulate crash RIGHT AFTER git target ref updated for A, while A stays `executing_git`!
        orig_transition = self.store.transition_workflow_merge_authorization

        def _crash_at_ref_landed(approval_id: str, **kwargs):
            if kwargs.get("status") == "ref_landed":
                raise RuntimeError("Simulated crash right after git update-ref for A")
            return orig_transition(approval_id, **kwargs)

        self.store.transition_workflow_merge_authorization = _crash_at_ref_landed  # type: ignore[method-assign]
        try:
            with self.assertRaises(RuntimeError):
                self.scheduler.merge_service.execute_candidate_merge(mission.mission_id, cand_a.candidate_id)
        finally:
            self.store.transition_workflow_merge_authorization = orig_transition  # type: ignore[method-assign]

        # Mission-wide serializer MUST hide `ready_to_merge` & `pending_merge_confirmation` for BOTH A and B!
        from nice.desktop_workflow_worker import _serialize_workflow_candidates_dto

        wf_now = self.store.get_workflow_run(mission.mission_id)
        assert wf_now is not None
        serialized = {
            item["candidate_id"]: item
            for item in _serialize_workflow_candidates_dto(self.store, mission, wf_now)
        }
        self.assertTrue(serialized[cand_a.candidate_id]["has_inflight_merge"])
        self.assertFalse(serialized[cand_a.candidate_id]["ready_to_merge"])
        self.assertIsNone(serialized[cand_a.candidate_id]["pending_merge_confirmation"])

        self.assertFalse(serialized[cand_b.candidate_id]["has_inflight_merge"])
        self.assertFalse(serialized[cand_b.candidate_id]["ready_to_merge"])
        self.assertIsNone(serialized[cand_b.candidate_id]["pending_merge_confirmation"])

        # Attempting to validate or merge Candidate B MUST be blocked (`UNRESOLVED_MERGE_AUTHORIZATION`)!
        with self.assertRaises(MissionError) as blk_pre:
            self.scheduler.merge_service.validate_candidate_merge_preconditions(
                mission.mission_id, cand_b.candidate_id
            )
        self.assertEqual(blk_pre.exception.code, "UNRESOLVED_MERGE_AUTHORIZATION")

        with self.assertRaises(MissionError) as blk_exec:
            self.scheduler.merge_service.execute_candidate_merge(
                mission.mission_id, cand_b.candidate_id
            )
        self.assertEqual(blk_exec.exception.code, "UNRESOLVED_MERGE_AUTHORIZATION")
        self.assertEqual((self.repo / "helper.py").read_text(encoding="utf-8"), "HELPER = 'v0'\n")

        # Reconcile Candidate A first -> A lands & resolves, then B can rebase -> gate -> review -> merge cleanly!
        rec = self.scheduler.recover_workflow_run(mission.mission_id)
        self.assertTrue(rec["recovered"], rec)
        self.assertEqual(rec["merge_reconcile"]["outcome"], "LANDED")
        cand_a_done = self.store.get_workflow_candidate(cand_a.candidate_id)
        assert cand_a_done is not None
        self.assertEqual(cand_a_done.status, "merged")

        cand_b_v2 = rebase_workflow_candidate(
            self.store,
            WorkspaceManager(),
            mission,
            done_run,
            cand_b.candidate_id,
            managed_worktree_root=self.wt_root,
        )
        ok_gb2, _, _ = asyncio.run(
            run_candidate_gates(
                self.store,
                done_run,
                cand_b_v2,
                gate_runner=self.gate_runner,
                require_sandboxed_gates=False,
                expected_repo_root=self.repo,
                managed_worktree_root=self.wt_root,
            )
        )
        self.assertTrue(ok_gb2)
        asyncio.run(
            run_candidate_review(
                self.store,
                mission,
                done_run,
                cand_b_v2.candidate_id,
                reviewer_provider="antigravity",
                reviewer_model="gemini-4-hydrogen",
                require_sandboxed_gates=False,
                review_executor=_ok_rev,
            )
        )
        auth_b = self.scheduler.merge_service.execute_candidate_merge(
            mission.mission_id, cand_b_v2.candidate_id
        )
        self.assertEqual(auth_b.status, "merged")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 100\n")
        self.assertEqual((self.repo / "helper.py").read_text(encoding="utf-8"), "HELPER = 'vB'\n")

    def test_c8_dag_write_node_tool_approval_binds_actual_node_model_and_target_paths(self) -> None:
        import io
        import textwrap
        import threading
        import time

        from nice.core.approval import ApprovalBroker
        from nice.desktop_workflow_worker import WorkflowWorkerServer, _serialize_mission_bundle

        # Mock Codex app-server (under tests/fakes/) that sends `item/started` with fileChange `changes` paths,
        # then sends `item/fileChange/requestApproval` WITHOUT repeating `paths` (real Codex behavior!).
        codex_apr_argv = [
            sys.executable,
            str(Path(__file__).resolve().parent / "fakes" / "legacy_adapter_mocks.py"),
            "--protocol",
            "codex",
            "--behavior",
            "dag_approval",
        ]

        # Configure mission with intentionally DIFFERENT plan stage model (`codex / gpt-5.4` or `gemini-4-neon`)
        # vs actual write node (`codex / gpt-6.2-sol`) so stale stage_models fallback would be caught immediately!
        dag = {
            "format_version": 2,
            "nodes": [
                _node(
                    "impl_write",
                    "execute",
                    "实际写入节点",
                    provider="codex",
                    native_model="gpt-6.2-sol",
                    execution_mode="modify_code",
                ),
            ],
            "edges": [],
        }
        wrong_stage_models = {
            "1": {"stage": 1, "provider": "codex", "native_model": "gemini-4-neon", "reasoning_level": "medium", "required_permission_mode": "read_only"},
            "2": {"stage": 2, "provider": "codex", "native_model": "gemini-4-neon", "reasoning_level": "medium", "required_permission_mode": "read_only"},
            "3": {"stage": 3, "provider": "codex", "native_model": "gemini-4-neon", "reasoning_level": "medium", "required_permission_mode": "read_only"},
            "4": {"stage": 4, "provider": "codex", "native_model": "gemini-4-neon", "reasoning_level": "medium", "required_permission_mode": "read_only"},
        }

        io_lock = threading.RLock()
        srv = WorkflowWorkerServer(
            out_stream=io.BytesIO(),
            unsafe_test_db=self.db_path,
            default_mock_mode=False,
            enable_live_discovery=False,
        )
        srv._start_async_loop()
        srv._writer.start()
        try:
            srv._handle_request(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_c8"})
            assert srv._dag_scheduler is not None
            srv._dag_scheduler.codex_custom_argv = codex_apr_argv
            mission, _ = srv._dag_scheduler.create_workflow_mission(
                repo_root=self.repo,
                title="DAG Real Approval Identity",
                prompt="测试 DAG 写入节点审批身份绑定",
                workflow=dag,
                stage_models=wrong_stage_models,
            )
            srv._spawn_dag_mission_task(
                srv._store, srv._dag_scheduler, mission.mission_id, mock_mode=False, mock_scenario="standard"
            )

            # Wait until Codex tool approval is pending
            deadline = time.monotonic() + 15.0
            pending_apr = None
            bundle = None
            while time.monotonic() < deadline:
                bundle = _serialize_mission_bundle(srv._store, mission.mission_id, workspace_handle="w_c8")
                if bundle.get("pending_approval") is not None:
                    pending_apr = bundle["pending_approval"]
                    break
                time.sleep(0.05)

            assert pending_apr is not None, f"Timed out waiting for pending DAG approval; bundle={bundle}"
            self.assertEqual(pending_apr["provider"], "codex")
            self.assertEqual(pending_apr["native_model"], "gpt-6.2-sol")
            self.assertEqual(pending_apr["stage_id"], "execute")
            self.assertEqual(pending_apr["node_id"], "impl_write")
            self.assertEqual(pending_apr["node_title"], "实际写入节点")
            self.assertEqual(pending_apr["node_kind"], "execute")
            self.assertTrue(
                any(p.endswith("app.py") for p in pending_apr["target_paths"]),
                f"Expected target_paths to include app.py, got {pending_apr['target_paths']}",
            )

            # Resolve approval through Worker RPC (requiring native dialog confirmation!)
            res_apr = srv._handle_request(
                2,
                "resolve_approval",
                {
                    "mission_id": mission.mission_id,
                    "approval_id": pending_apr["approval_id"],
                    "owner_generation": pending_apr["owner_generation"],
                    "operation_summary_sha256": pending_apr["operation_summary_sha256"],
                    "decision": "approve",
                    "human_confirmed_native_dialog": True,
                },
            )
            self.assertTrue(res_apr["resolved"], res_apr)

            # Wait for DAG node to complete cleanly and create candidate with approved edit!
            t_task = srv._mission_tasks[mission.mission_id]
            deadline2 = time.monotonic() + 15.0
            while not t_task.done() and time.monotonic() < deadline2:
                time.sleep(0.05)
            self.assertTrue(t_task.done())
            wf_done = srv._store.get_workflow_run(mission.mission_id)
            assert wf_done is not None
            self.assertEqual(wf_done.status, "completed")
            cands = srv._store.list_workflow_candidates(mission.mission_id)
            self.assertEqual(len(cands), 1)
            self.assertIn("app.py", json.loads(cands[0].files_changed_json))
        finally:
            srv._shutdown_event.set()
            srv._suspend_or_cancel_tasks_on_shutdown("TEST_CLEANUP", wait_timeout_s=0.5)
            if srv._loop is not None:
                try:
                    srv._loop.call_soon_threadsafe(srv._loop.stop)
                except Exception:
                    pass
            if srv._loop_thread is not None:
                srv._loop_thread.join(timeout=2.0)
            if srv._store is not None:
                srv._store.close()
            srv._writer.stop()
            srv._writer.join(timeout=1.0)

    def test_c9_parallel_write_nodes_defer_gates_to_integration_and_merge_stays_fail_closed(self) -> None:
        # 1. Strict schema validation for gate_policy (only run|defer on execute(modify_code))
        valid_graph = parse_and_validate_workflow_graph(
            {
                "format_version": 2,
                "nodes": [
                    _node("fe", "execute", "前端实现", provider="antigravity", native_model="gemini-4-hydrogen", execution_mode="modify_code", gate_policy="defer"),
                    _node("be", "execute", "后端实现", provider="antigravity", native_model="gemini-4-neon", execution_mode="modify_code", gate_policy="defer"),
                    _node("integrate", "execute", "联调整合", provider="antigravity", native_model="gemini-4-neon", execution_mode="modify_code", candidate_source_policy="auto", gate_policy="run"),
                    _node("review", "review", "核验与合并", provider="codex", native_model="gpt-6.2-sol", review_target="candidate_diff"),
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "fe", "target_node_id": "integrate"},
                    {"edge_id": "e2", "source_node_id": "be", "target_node_id": "integrate"},
                    {"edge_id": "e3", "source_node_id": "integrate", "target_node_id": "review"},
                ],
            }
        )
        self.assertEqual(valid_graph.nodes[0].gate_policy, "defer")
        self.assertEqual(valid_graph.nodes[2].gate_policy, "run")
        self.assertEqual(valid_graph.to_dict()["nodes"][0]["gate_policy"], "defer")

        for bad_node in (
            _node("bad_val", "execute", "坏策略", execution_mode="modify_code", gate_policy="skip"),
            _node("bad_ans", "execute", "问答节点", execution_mode="answer", gate_policy="defer"),
            _node("bad_rev", "review", "审阅节点", review_target="candidate_diff", gate_policy="defer"),
            _node("bad_plan", "plan", "规划节点", gate_policy="defer"),
        ):
            with self.assertRaises(MissionError) as ctx:
                parse_and_validate_workflow_graph({"format_version": 2, "nodes": [bad_node], "edges": []})
            self.assertEqual(ctx.exception.code, "INVALID_WORKFLOW_GRAPH")

        # 2. Full-stack gate requires BOTH frontend.txt and backend.txt (would fail on isolated FE or BE worktree!)
        fullstack_gate = (
            "fullstack-check",
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; "
                "sys.exit(0 if Path('frontend.txt').exists() and Path('backend.txt').exists() else 1)",
            ],
        )
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="FE/BE Parallel Deferred Gates",
            prompt="前后端并行开发，中间分支暂缓全局门禁，交由联调整合节点统一校验",
            workflow=valid_graph,
            max_concurrency=2,
            gate_commands=[fullstack_gate],
        )

        async def _executor(_mission, spec, sources, cwd: Path) -> WorkflowNodeExecutionResult:
            if spec.node_id == "fe":
                (cwd / "frontend.txt").write_text("ui ok\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="前端实现完成")
            if spec.node_id == "be":
                (cwd / "backend.txt").write_text("api ok\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="后端实现完成")
            if spec.node_id == "integrate":
                # Both upstream parallel branches must already be merged in this worktree
                self.assertTrue((cwd / "frontend.txt").exists())
                self.assertTrue((cwd / "backend.txt").exists())
                (cwd / "integrated.txt").write_text("wired\n", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="联调整合完成")
            if spec.node_id == "review":
                diff_sources = [s for s in sources if s.get("kind") == "candidate_diff"]
                self.assertEqual(len(diff_sources), 1)
                candidate = next(c for c in self.store.list_workflow_candidates(mission.mission_id) if c.node_id == "integrate")
                return _formal_code_review(candidate)
            return WorkflowNodeExecutionResult(output_text="ok")

        asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=_executor))

        wf_done = self.store.get_workflow_run(mission.mission_id)
        assert wf_done is not None
        self.assertEqual(wf_done.status, "completed")

        latest_runs = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission.mission_id)}
        self.assertEqual(latest_runs["fe"].status, "completed")
        self.assertEqual(latest_runs["be"].status, "completed")
        self.assertEqual(latest_runs["integrate"].status, "completed")
        self.assertEqual(latest_runs["review"].status, "completed")
        self.assertTrue(json.loads(latest_runs["fe"].output_json).get("gates_deferred"))
        self.assertTrue(json.loads(latest_runs["be"].output_json).get("gates_deferred"))

        cands_by_node = {c.node_id: c for c in self.store.list_workflow_candidates(mission.mission_id)}
        fe_cand = cands_by_node["fe"]
        be_cand = cands_by_node["be"]
        int_cand = cands_by_node["integrate"]

        # Deferred branch candidates skipped L2 gate execution, while integrated candidate ran & passed L2 gate
        self.assertEqual(len(self.store.list_workflow_candidate_gates(fe_cand.candidate_id)), 0)
        self.assertEqual(len(self.store.list_workflow_candidate_gates(be_cand.candidate_id)), 0)
        int_gates = self.store.list_workflow_candidate_gates(int_cand.candidate_id)
        self.assertEqual(len(int_gates), 1)
        self.assertTrue(int_gates[0].passed)

        # Emitted deferred events for fe & be
        events = self.store.list_mission_events(mission.mission_id)
        deferred_nodes = {e.step_id for e in events if e.kind == "workflow_candidate_gates_deferred"}
        self.assertEqual(deferred_nodes, {"fe", "be"})

        # Security invariant: attempting to formally review or merge a deferred-gate candidate directly MUST fail closed!
        with self.assertRaises(MissionError) as rev_ctx:
            asyncio.run(
                run_candidate_review(
                    self.store,
                    mission,
                    wf_done,
                    fe_cand.candidate_id,
                    reviewer_provider="codex",
                    reviewer_model="gpt-6.2-sol",
                    require_sandboxed_gates=False,
                )
            )
        self.assertEqual(rev_ctx.exception.code, "L2_GATE_EVIDENCE_INVALID")

        with self.assertRaises(MissionError) as merge_ctx:
            self.scheduler.merge_service.validate_candidate_merge_preconditions(mission.mission_id, fe_cand.candidate_id)
        self.assertEqual(merge_ctx.exception.code, "L2_GATE_EVIDENCE_INVALID")

    def test_c10_unified_four_stage_dag_rework_checkpoint_defer_and_fail_closed_merge(self) -> None:
        import io
        import time
        from nice.desktop_workflow_worker import WorkflowWorkerServer

        four_stage_deferred = {
            "format_version": 2,
            "nodes": [
                _node("node_plan", "plan", "需求规划", provider="antigravity", native_model="gemini-4-neon"),
                _node(
                    "node_plan_review",
                    "review",
                    "方案审阅",
                    provider="codex",
                    native_model="gpt-6.2-sol",
                    review_target="plan",
                    rework_target_node_id="node_plan",
                    max_rework_rounds=2,
                ),
                _node(
                    "node_implement",
                    "execute",
                    "实现与门禁",
                    provider="antigravity",
                    native_model="gemini-4-hydrogen",
                    execution_mode="modify_code",
                    gate_policy="defer",
                ),
                _node(
                    "node_code_review",
                    "review",
                    "核验与合并",
                    provider="codex",
                    native_model="gpt-6.2-sol",
                    review_target="candidate_diff",
                ),
            ],
            "edges": [
                {"edge_id": "edge_1", "source_node_id": "node_plan", "target_node_id": "node_plan_review"},
                {"edge_id": "edge_2", "source_node_id": "node_plan_review", "target_node_id": "node_implement"},
                {"edge_id": "edge_3", "source_node_id": "node_implement", "target_node_id": "node_code_review"},
            ],
        }
        parse_and_validate_workflow_graph(four_stage_deferred)

        srv = WorkflowWorkerServer(
            out_stream=io.BytesIO(),
            unsafe_test_db=self.db_path,
            default_mock_mode=True,
            enable_live_discovery=False,
        )
        srv._start_async_loop()
        srv._writer.start()
        try:
            srv._handle_request(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_c10"})
            res = srv._handle_request(
                2,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_c10",
                    "goal": "Unified 4-stage DAG with plan rework, human checkpoint, and deferred implement gate",
                    "workflow": four_stage_deferred,
                    "pause_after_plan_approved": True,
                    "gate_commands": [[sys.executable, "-c", "import pathlib; assert pathlib.Path('mock_node_implement.txt').exists()"]],
                    "mock_mode": True,
                    "mock_scenario": "plan_rework_once",
                },
            )
            self.assertTrue(res["summary"]["workflow_is_dag"])
            self.assertIsNotNone(res.get("workflow_run"))
            mid = res["summary"]["mission_id"]

            assert srv._store is not None and srv._dag_scheduler is not None
            t1 = srv._mission_tasks[mid]
            deadline = time.monotonic() + 15.0
            while not t1.done() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(t1.done())

            # 1. Codex rejected round 1 -> Neon revised round 2 -> Codex approved round 2 -> paused at awaiting_human!
            m_mid = srv._store.get_mission(mid)
            assert m_mid is not None
            self.assertEqual(m_mid.status, "paused_for_human")
            self.assertEqual(m_mid.pause_reason, "PLAN_CHECKPOINT_AWAITING_HUMAN")

            all_runs = srv._store.list_workflow_node_runs(mid)
            plan_runs = [r for r in all_runs if r.node_id == "node_plan"]
            rev_runs = [r for r in all_runs if r.node_id == "node_plan_review"]
            impl_runs = [r for r in all_runs if r.node_id == "node_implement"]
            self.assertEqual(len(plan_runs), 2)
            self.assertEqual(len(rev_runs), 2)
            self.assertEqual(rev_runs[0].review_verdict, "changes_requested")
            self.assertEqual(rev_runs[1].review_verdict, "approved")
            self.assertEqual(rev_runs[1].status, "awaiting_human")
            self.assertEqual(impl_runs[-1].status, "pending")

            # Plain recover_mission(resume) must NOT bypass the awaiting_human checkpoint!
            rec_blocked = srv._handle_request(
                3,
                "recover_mission",
                {"mission_id": mid, "action": "resume", "owner_generation": m_mid.owner_generation},
            )
            self.assertEqual(rec_blocked["status"], "paused_for_human")
            m_after_rec = srv._store.get_mission(mid)
            assert m_after_rec is not None
            self.assertEqual(m_after_rec.pause_reason, "PLAN_CHECKPOINT_AWAITING_HUMAN")

            # 2. Human can explicitly request one more rework round with comment
            rw_res = srv._handle_request(
                4,
                "confirm_workflow_checkpoint",
                {
                    "mission_id": mid,
                    "node_id": "node_plan_review",
                    "owner_generation": m_after_rec.owner_generation,
                    "attempt_no": 2,
                    "action": "rework",
                    "comment": "请补充错误日志埋点",
                },
            )
            self.assertEqual(rw_res["checkpoint"]["action"], "rework")
            t2 = srv._mission_tasks[mid]
            deadline2 = time.monotonic() + 15.0
            while not t2.done() and time.monotonic() < deadline2:
                time.sleep(0.05)
            self.assertTrue(t2.done())

            all_runs_after_rw = srv._store.list_workflow_node_runs(mid)
            plan_runs_3 = [r for r in all_runs_after_rw if r.node_id == "node_plan"]
            rev_runs_3 = [r for r in all_runs_after_rw if r.node_id == "node_plan_review"]
            self.assertEqual(len(plan_runs_3), 3)
            third_plan_sources = json.loads(plan_runs_3[2].input_sources_json)
            self.assertIn("请补充错误日志埋点", plan_runs_3[2].input_sources_json)
            self.assertEqual(
                [src["rework_round"] for src in third_plan_sources if src["kind"] == "review_feedback"],
                [1, 2],
            )
            self.assertEqual(
                [src["output_text"] for src in third_plan_sources if src["kind"] == "previous_attempt"],
                [plan_runs_3[1].output_text],
            )
            self.assertEqual(rev_runs_3[-1].status, "awaiting_human")
            self.assertEqual(rev_runs_3[-1].attempt_no, 3)

            # 3. Human confirms checkpoint -> implement runs with full plan context & defers gates
            m_cp = srv._store.get_mission(mid)
            assert m_cp is not None
            cont_res = srv._handle_request(
                5,
                "confirm_workflow_checkpoint",
                {
                    "mission_id": mid,
                    "node_id": "node_plan_review",
                    "owner_generation": m_cp.owner_generation,
                    "attempt_no": 3,
                    "action": "continue",
                },
            )
            self.assertEqual(cont_res["checkpoint"]["action"], "continue")
            t3 = srv._mission_tasks[mid]
            deadline3 = time.monotonic() + 15.0
            while not t3.done() and time.monotonic() < deadline3:
                time.sleep(0.05)
            self.assertTrue(t3.done())

            latest = {r.node_id: r for r in srv._store.list_latest_workflow_node_runs(mid)}
            self.assertEqual(latest["node_implement"].status, "completed")
            impl_sources = json.loads(latest["node_implement"].input_sources_json)
            self.assertIn("node_plan", {s["source_node_id"] for s in impl_sources})
            self.assertIn("node_plan_review", {s["source_node_id"] for s in impl_sources})

            # Deferred gates: 0 gate records, event emitted, fail-closed merge rejects until gates & formal review run
            cands = srv._store.list_workflow_candidates(mid)
            self.assertEqual(len(cands), 1)
            cand = cands[0]
            self.assertEqual(len(srv._store.list_workflow_candidate_gates(cand.candidate_id)), 0)
            self.assertTrue(
                any(e.kind == "workflow_candidate_gates_deferred" for e in srv._store.list_mission_events(mid))
            )
            with self.assertRaises(MissionError) as merge_ctx:
                srv._dag_scheduler.merge_service.validate_candidate_merge_preconditions(mid, cand.candidate_id)
            self.assertEqual(merge_ctx.exception.code, "L2_GATE_EVIDENCE_INVALID")

            # 4. Run candidate gates + formal review manually -> now ready to merge!
            wf_cur = srv._store.get_workflow_run(mid)
            assert wf_cur is not None
            gates_ok, gate_evs, _ = asyncio.run(
                run_candidate_gates(
                    srv._store,
                    wf_cur,
                    cand,
                    gate_runner=srv._dag_scheduler.gate_runner,
                    require_sandboxed_gates=False,
                )
            )
            self.assertTrue(gates_ok)
            self.assertEqual(len(gate_evs), 1)
            cand_fresh = srv._store.get_workflow_candidate(cand.candidate_id)
            assert cand_fresh is not None
            rev_ev = asyncio.run(
                run_candidate_review(
                    srv._store,
                    srv._store.get_mission(mid),  # type: ignore[arg-type]
                    wf_cur,
                    cand_fresh.candidate_id,
                    reviewer_provider="codex",
                    reviewer_model="gpt-6.2-sol",
                    require_sandboxed_gates=False,
                    review_executor=lambda *_args: asyncio.sleep(
                        0,
                        result={
                            "output_text": json.dumps(
                                {
                                    "verdict": "REVIEW_PASS",
                                    "approved": True,
                                    "blocking_issues": [],
                                    "acceptance_results": [{
                                        "requirement": srv._store.get_mission(mid).goal,
                                        "status": "passed",
                                        "evidence": "Three plan attempts, manual checkpoint and one deferred gate recorded",
                                        "verification": "Read the persisted attempts and the passing gate receipt",
                                    }],
                                    "reviewed_base_sha": cand_fresh.target_base_commit_sha,
                                    "reviewed_head_sha": cand_fresh.candidate_head_sha,
                                    "full_diff_reviewed": True,
                                }
                            )
                        },
                    ),
                )
            )
            self.assertEqual(rev_ev.verdict, "approved")
            srv._dag_scheduler.merge_service.validate_candidate_merge_preconditions(mid, cand.candidate_id)
        finally:
            srv._shutdown_event.set()
            srv._suspend_or_cancel_tasks_on_shutdown("TEST_CLEANUP", wait_timeout_s=0.5)
            if srv._loop is not None:
                try:
                    srv._loop.call_soon_threadsafe(srv._loop.stop)
                except Exception:
                    pass
            if srv._loop_thread is not None:
                srv._loop_thread.join(timeout=2.0)
            if srv._store is not None:
                srv._store.close()
            srv._writer.stop()
            srv._writer.join(timeout=1.0)

    def test_plan_review_fails_closed_and_plan_risk_survives_candidate_registration(self) -> None:
        target = build_default_four_stage_workflow().to_dict()
        # A persisted template from before rework fields existed still has a plan gate.
        target["nodes"][1].pop("rework_target_node_id")
        target["nodes"][1].pop("max_rework_rounds")
        target["nodes"][1]["model"] = target["nodes"][0]["model"]
        reached = []
        for case in ("invalid", "rejected", "same-provider"):
            with self.subTest(case=case):
                m, _ = self.scheduler.create_workflow_mission(
                    repo_root=self.repo, title="Plan gate", prompt="Update the sample", workflow=target,
                )
                async def executor(_m, node, sources, _cwd):
                    reached.append(node.node_id)
                    if node.kind == "plan":
                        return WorkflowNodeExecutionResult(output_text=json.dumps({
                            "summary": "Sample", "risk_notes": ["high risk"] if case == "same-provider" else [],
                        }))
                    if case == "invalid":
                        return WorkflowNodeExecutionResult(output_text='{"verdict":')
                    return _formal_plan_review(sources, "NEEDS_REVISION" if case == "rejected" else "APPROVED")

                result = asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=executor))
                self.assertEqual(result.status, "paused_for_human")
                self.assertNotIn("node_implement", reached)
                with self.assertRaises(MissionError) as ctx:
                    self.scheduler.confirm_node_checkpoint(
                        m.mission_id, "node_plan_review", expected_generation=1, expected_attempt_no=1,
                    )
                self.assertEqual(ctx.exception.code, "PLAN_APPROVAL_REQUIRED")

        target = build_default_four_stage_workflow()
        m, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Candidate risk", prompt="Update the sample", workflow=target,
        )
        async def approved_plan(_m, node, sources, cwd):
            if node.kind == "plan":
                return WorkflowNodeExecutionResult(output_text='{"risk_notes":["high risk"]}')
            if node.review_target == "plan":
                return _formal_plan_review(sources)
            if node.kind == "execute":
                (cwd / "app.py").write_text("VALUE = 3", encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="Updated sample.")
            return _formal_code_review(self.store.list_workflow_candidates(m.mission_id)[0])

        wf = asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=approved_plan))
        self.assertEqual(wf.status, "paused_for_human")
        self.assertFalse(self.store.list_workflow_candidates(m.mission_id))
        self.scheduler.confirm_node_checkpoint(
            m.mission_id, "node_plan_review", expected_generation=1, expected_attempt_no=1,
        )
        asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=approved_plan))
        self.assertTrue(self.store.list_workflow_candidates(m.mission_id)[0].is_high_risk)

    def test_checkpoint_attempt_and_generation_checks_survive_cancel_race(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("plan", "plan", "Plan"),
                _node("review", "review", "Review", review_target="plan", rework_target_node_id="plan",
                      pause_after_complete=True),
                _node("end", "summarize", "End"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "review"},
                {"edge_id": "e2", "source_node_id": "review", "target_node_id": "end"},
            ],
        }
        m, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Checkpoint", prompt="Update the sample", workflow=graph,
        )
        def run():
            return asyncio.run(self.scheduler.run_workflow(m.mission_id, mock_mode=True))

        self.assertEqual(run().status, "paused_for_human")
        self.scheduler.confirm_node_checkpoint(
            m.mission_id, "review", action="rework", expected_generation=1, expected_attempt_no=1,
        )
        self.assertEqual(run().status, "paused_for_human")
        with self.assertRaises(MissionError) as stale:
            self.scheduler.confirm_node_checkpoint(
                m.mission_id, "review", expected_generation=1, expected_attempt_no=1,
            )
        self.assertEqual(stale.exception.code, "STALE_NODE_ATTEMPT")

        other = NiceStore(self.db_path)
        complete = self.store.complete_review_and_schedule_rework_atomic
        def abort_before_write(*args, **kwargs):
            other.cancel_workflow_run_if_active(m.mission_id)
            return complete(*args, **kwargs)
        try:
            with patch.object(self.store, "complete_review_and_schedule_rework_atomic", side_effect=abort_before_write):
                with self.assertRaises(MissionError):
                    self.scheduler.confirm_node_checkpoint(
                        m.mission_id, "review", action="rework", expected_generation=1, expected_attempt_no=2,
                    )
            self.assertEqual(run().status, "cancelled")
            records = self.store.list_latest_workflow_node_runs(m.mission_id)
            self.assertEqual({r.node_id: r.attempt_no for r in records}, {"plan": 2, "review": 2, "end": 1})
            self.assertEqual(next(r.status for r in records if r.node_id == "review"), "cancelled")
        finally:
            other.close()

    def test_registered_candidate_recovery_and_protected_authorization_reenter_gates(self) -> None:
        graph = {"format_version": 2, "nodes": [
            _node("write", "execute", "Write", execution_mode="modify_code", pause_after_complete=True),
        ], "edges": []}
        m, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Recover candidate", prompt="Update the sample", workflow=graph,
            gate_commands=[("check", [sys.executable, "-c", "pass"])],
        )
        async def edit(_m, _node_spec, _sources, cwd):
            protected = cwd / ".github" / "workflows" / "sample.yml"
            protected.parent.mkdir(parents=True)
            protected.write_text("name: Sample fixture\n", encoding="utf-8")
            return WorkflowNodeExecutionResult(output_text="Updated fixture.")
        async def should_not_run(*args):
            self.fail("Registered candidate must never run its executor again.")

        self.assertEqual(asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=edit)).status, "paused_for_human")
        candidate = self.store.list_workflow_candidates(m.mission_id)[0]
        authorize_candidate_protected_paths(
            self.store, m.mission_id, candidate.candidate_id, approved=True,
            expected_candidate_head_sha=candidate.candidate_head_sha,
            expected_target_base_sha=candidate.target_base_commit_sha,
        )
        self.store.update_workflow_node_run(m.mission_id, "write", status="running")
        recovery = self.scheduler.recover_workflow_run(m.mission_id)
        self.assertTrue(recovery["recovered"])
        self.assertEqual(recovery["status"], "running")
        self.assertEqual(asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=should_not_run)).status, "paused_for_human")
        gates = self.store.list_workflow_candidate_gates(candidate.candidate_id)
        self.assertEqual(len(gates), 1)
        self.assertTrue(gates[0].passed)
        node = self.store.get_workflow_node_run(m.mission_id, "write")
        self.assertEqual(node.status, "awaiting_human")
        result = self.scheduler.confirm_node_checkpoint(
            m.mission_id, "write", expected_generation=recovery["owner_generation"], expected_attempt_no=1,
        )
        self.assertEqual(result["workflow_status"], "completed")

    def test_inline_review_cannot_certify_truncated_diff(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("write", "execute", "Write", execution_mode="modify_code"),
                _node("review", "review", "Review", review_target="candidate_diff"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "write", "target_node_id": "review"}],
        }
        m, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Large diff", prompt="Update the sample", workflow=graph,
            gate_commands=[("check", [sys.executable, "-c", "pass"])],
        )
        async def execute(_m, node, _sources, cwd):
            if node.kind == "execute":
                (cwd / "app.py").write_text("# sample fixture text under review\n" * 12000, encoding="utf-8")
                return WorkflowNodeExecutionResult(output_text="Updated sample.")
            return _formal_code_review(self.store.list_workflow_candidates(m.mission_id)[0])

        self.assertEqual(asyncio.run(self.scheduler.run_workflow(m.mission_id, node_executor=execute)).status, "paused_for_human")
        candidate = self.store.list_workflow_candidates(m.mission_id)[0]
        self.assertFalse(self.store.list_workflow_candidate_reviews(candidate.candidate_id))
        with self.assertRaises(MissionError) as ctx:
            self.scheduler.merge_service.validate_candidate_merge_preconditions(m.mission_id, candidate.candidate_id)
        self.assertEqual(ctx.exception.code, "L3_REVIEW_EVIDENCE_INVALID")

    def test_parallel_reviews_share_one_light_rework_and_manual_resume_preserves_it(self):
        from nice.core.rework import ledger

        graph = {"format_version": 2, "review_mode": "light", "nodes": [], "edges": []}
        for i in range(2):
            graph["nodes"].extend([
                _node(f"p{i}", "plan", "规划"),
                _node(f"r{i}", "review", "审阅", review_target="plan",
                      rework_target_node_id=f"p{i}", max_rework_rounds=5),
            ])
            graph["edges"].append({"edge_id": f"e{i}", "source_node_id": f"p{i}", "target_node_id": f"r{i}"})
        mission, run = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Parallel", prompt="画一个戴头盔的鹈鹕骑自行车，可以自由调速",
            workflow=graph, max_concurrency=2, mock_mode=True,
        )
        mid = mission.mission_id
        caps = json.loads(run.snapshot_json)["rework_limits"]
        self.assertEqual(caps, {"review": 1, "test": 0, "candidate": 1, "total": 1})
        first = asyncio.run(self.scheduler.run_workflow(mid, mock_mode=True, mock_scenario="review_changes_requested"))
        self.assertEqual(first.status, "paused_for_human")
        rows = self.store.list_workflow_node_runs(mid)
        self.assertEqual(ledger(rows, caps)["review"], 1)
        self.assertEqual(sum(n.kind == "plan" for n in rows), 3)
        paused = next(n for n in rows if n.status == "awaiting_human")
        self.scheduler.confirm_node_checkpoint(mid, paused.node_id, action="rework",
            expected_attempt_no=paused.attempt_no, expected_generation=mission.owner_generation)
        restored = WorkflowDagScheduler(store=self.store, gate_runner=self.gate_runner, require_sandboxed_gates=False)
        asyncio.run(restored.run_workflow(mid, mock_mode=True, mock_scenario="review_changes_requested"))
        book = ledger(self.store.list_workflow_node_runs(mid), caps)
        self.assertEqual((book["review"], book["manual"]), (1, 1))

    def test_c11_review_rework_exhausted_parallel_branch_guard_and_validation(self) -> None:
        # 1. Static validator rejects non-parent rework target, non-review rework target, and invalid max_rework_rounds
        bad_non_parent = {
            "format_version": 2,
            "nodes": [
                _node("p1", "plan", "P1"),
                _node("p2", "plan", "P2"),
                _node("rev", "review", "Rev", review_target="plan", rework_target_node_id="p1", max_rework_rounds=2),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "p2", "target_node_id": "rev"}],
        }
        with self.assertRaises(MissionError) as ctx1:
            parse_and_validate_workflow_graph(bad_non_parent)
        self.assertEqual(ctx1.exception.code, "INVALID_WORKFLOW_GRAPH")

        bad_bounds = {
            "format_version": 2,
            "nodes": [
                _node("p1", "plan", "P1"),
                _node("rev", "review", "Rev", review_target="plan", rework_target_node_id="p1", max_rework_rounds=9),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "p1", "target_node_id": "rev"}],
        }
        with self.assertRaises(MissionError) as ctx2:
            parse_and_validate_workflow_graph(bad_bounds)
        self.assertEqual(ctx2.exception.code, "INVALID_WORKFLOW_GRAPH")

        # 2. Rework rounds exhausted -> pauses at awaiting_human(REVIEW_REWORK_EXHAUSTED) without running downstream
        graph_ex = {
            "format_version": 2,
            "nodes": [
                _node("p1", "plan", "规划"),
                _node("rev", "review", "审阅", review_target="plan", rework_target_node_id="p1", max_rework_rounds=1),
                _node("sum", "summarize", "汇总"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "p1", "target_node_id": "rev"},
                {"edge_id": "e2", "source_node_id": "rev", "target_node_id": "sum"},
            ],
        }
        m_ex, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Rework exhausted test",
            prompt="Test rework exhaustion",
            workflow=graph_ex,
            target_branch="main",
            mock_mode=True,
        )
        wf_ex = asyncio.run(
            self.scheduler.run_workflow(
                m_ex.mission_id, mock_mode=True, mock_scenario="review_changes_requested"
            )
        )
        self.assertEqual(wf_ex.status, "paused_for_human")
        m_ex_after = self.store.get_mission(m_ex.mission_id)
        assert m_ex_after is not None
        self.assertEqual(m_ex_after.pause_reason, "REVIEW_REWORK_EXHAUSTED")
        all_ex = self.store.list_workflow_node_runs(m_ex.mission_id)
        self.assertEqual(len([r for r in all_ex if r.node_id == "p1"]), 2)
        self.assertEqual(len([r for r in all_ex if r.node_id == "rev"]), 2)
        latest_ex = {r.node_id: r for r in self.store.list_latest_workflow_node_runs(m_ex.mission_id)}
        self.assertEqual(latest_ex["rev"].status, "awaiting_human")
        self.assertEqual(latest_ex["sum"].status, "pending")

        # Human continues past exhausted rework -> downstream summarize completes
        cp = self.scheduler.confirm_node_checkpoint(
            m_ex.mission_id, "rev", action="continue",
            expected_generation=m_ex_after.owner_generation, expected_attempt_no=latest_ex["rev"].attempt_no,
        )
        self.assertTrue(cp["should_resume"])
        wf_ex2 = asyncio.run(self.scheduler.run_workflow(m_ex.mission_id, mock_mode=True))
        self.assertEqual(wf_ex2.status, "completed")
        latest_ex2 = {r.node_id: r for r in self.store.list_latest_workflow_node_runs(m_ex.mission_id)}
        self.assertEqual(latest_ex2["sum"].status, "completed")

        # 3. Parallel sibling branch already completed -> rework pauses cleanly instead of mutating sibling lineage
        graph_par = {
            "format_version": 2,
            "nodes": [
                _node("p1", "plan", "规划"),
                _node("sib", "execute", "并行分支", execution_mode="answer"),
                _node("rev", "review", "审阅", review_target="plan", rework_target_node_id="p1", max_rework_rounds=2),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "p1", "target_node_id": "sib"},
                {"edge_id": "e2", "source_node_id": "p1", "target_node_id": "rev"},
            ],
        }
        m_par, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Parallel sibling guard test",
            prompt="Test parallel sibling guard",
            workflow=graph_par,
            target_branch="main",
            max_concurrency=2,
            mock_mode=True,
        )

        async def _par_exec(mission, spec, sources, cwd):
            if spec.node_id == "rev":
                await asyncio.sleep(0.08)
                return _formal_plan_review(sources, "NEEDS_REVISION")
            return WorkflowNodeExecutionResult(output_text=f"done {spec.node_id}", output_json={})

        wf_par = asyncio.run(self.scheduler.run_workflow(m_par.mission_id, node_executor=_par_exec))
        self.assertEqual(wf_par.status, "paused_for_human")
        m_par_after = self.store.get_mission(m_par.mission_id)
        assert m_par_after is not None
        self.assertEqual(m_par_after.pause_reason, "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH")
        latest_par = {r.node_id: r for r in self.store.list_latest_workflow_node_runs(m_par.mission_id)}
        self.assertEqual(latest_par["sib"].status, "completed")
        self.assertEqual(latest_par["rev"].status, "awaiting_human")
        self.assertEqual(latest_par["p1"].attempt_no, 1)


if __name__ == "__main__":
    unittest.main()
