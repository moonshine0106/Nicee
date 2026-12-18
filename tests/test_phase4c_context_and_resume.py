"""Phase 4C Context & Collaboration Efficiency Tests: HandoffArtifact v1, Controlled Read-Only
Session Reuse, ACP Resume/Load Replay Isolation, Incremental Plan Review & Convergence Detection,
and Bounded Native Skills Summary (0 Live Models).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.base import AdapterApprovalDecision, ProtocolEvidenceMissingError
from nice.adapters.codex import CodexAdapter
from nice.config import ModelProfileName, PermissionMode
from nice.core.handoff import (
    MAX_SKILLS_SUMMARY_CHARS,
    REVIEW_REWORK_NON_CONVERGENT,
    HandoffArtifact,
    collect_repo_skills_summary,
    compute_session_reuse_key,
    detect_review_rework_non_convergence,
    is_node_eligible_for_readonly_session_resume,
)
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_graph import WorkflowNodeModel, WorkflowNodeSpec, build_default_four_stage_workflow
from nice.core.workflow_scheduler import (
    WorkflowDagScheduler,
    WorkflowNodeExecutionResult,
    _build_node_prompt,
)
from nice.core.workspace import capture_git_snapshot

_MOCK_SERVER_SCRIPT = str((Path(__file__).resolve().parent / "fakes" / "mock_servers.py").resolve())


def _mock_argv(protocol: str, scenario: str, *extra: str) -> list[str]:
    return [sys.executable, _MOCK_SERVER_SCRIPT, "--protocol", protocol, "--scenario", scenario, *extra]


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "nice@test.local"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Nice Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), check=True, capture_output=True)
    return capture_git_snapshot(repo).head_sha or ""


def _plan_review_graph(*, max_rework_rounds: int = 3) -> dict:
    return {
        "format_version": 2,
        "nodes": [
            {
                "node_id": "node_plan",
                "kind": "plan",
                "title": "Plan",
                "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "medium"},
                "instructions": "",
                "position": {"x": 80, "y": 80},
            },
            {
                "node_id": "node_plan_review",
                "kind": "review",
                "title": "Plan Review",
                "review_target": "plan",
                "rework_target_node_id": "node_plan",
                "max_rework_rounds": max_rework_rounds,
                "model": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "medium"},
                "instructions": "",
                "position": {"x": 360, "y": 80},
            },
            {
                "node_id": "node_sum",
                "kind": "summarize",
                "title": "Summarize",
                "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "low"},
                "instructions": "",
                "position": {"x": 640, "y": 80},
            },
        ],
        "edges": [
            {"edge_id": "e1", "source_node_id": "node_plan", "target_node_id": "node_plan_review"},
            {"edge_id": "e2", "source_node_id": "node_plan_review", "target_node_id": "node_sum"},
        ],
    }


class TestPhase4CContextAndResume(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._old_live = os.environ.get("NICE_ALLOW_LIVE_MODELS")
        os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"
        self._tmp = tempfile.TemporaryDirectory(prefix="nice-4c-", ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        if self._old_live is None:
            os.environ.pop("NICE_ALLOW_LIVE_MODELS", None)
        else:
            os.environ["NICE_ALLOW_LIVE_MODELS"] = self._old_live

    async def test_acp_resume_missing_or_mismatched_sid_fails_closed_and_load_replay_is_isolated(self) -> None:
        """ACP `session/resume` MUST reject missing/mismatched `sessionId` (never silent fallback);
        `session/load` fallback MUST discard replayed history text and tool calls."""
        repo = self.root / "repo_acp_resume"
        _init_repo(repo)

        # 1. Missing `sessionId` in `session/resume` response -> ProtocolEvidenceMissingError
        agy_missing = AntigravityAdapter(
            cwd=repo,
            argv=_mock_argv("acp", "acp_resume_missing_sid"),
        )
        try:
            with self.assertRaises(ProtocolEvidenceMissingError):
                await agy_missing.open_session(
                    cwd=repo,
                    model_profile=ModelProfileName.NEON,
                    session_id="acp-prev-1",
                    permission_mode=PermissionMode.READ_ONLY,
                )
        finally:
            await agy_missing.close()

        # 2. Mismatched `sessionId` in `session/resume` response -> ProtocolEvidenceMissingError
        agy_mismatch = AntigravityAdapter(
            cwd=repo,
            argv=_mock_argv("acp", "acp_resume_mismatched_sid"),
        )
        try:
            with self.assertRaises(ProtocolEvidenceMissingError):
                await agy_mismatch.open_session(
                    cwd=repo,
                    model_profile=ModelProfileName.NEON,
                    session_id="acp-prev-1",
                    permission_mode=PermissionMode.READ_ONLY,
                )
        finally:
            await agy_mismatch.close()

        # 3. `session/load` history replay isolation: replayed text & write_file tool_call MUST be discarded
        agy_load = AntigravityAdapter(
            cwd=repo,
            argv=_mock_argv("acp", "acp_load_history_replay"),
        )
        try:
            handle = await agy_load.open_session(
                cwd=repo,
                model_profile=ModelProfileName.NEON,
                session_id="acp-hist-42",
                permission_mode=PermissionMode.READ_ONLY,
            )
            self.assertTrue(handle.resumed)
            self.assertEqual(handle.native_session_id, "acp-hist-42")

            seen_deltas: list[str] = []

            async def _on_ev(ev) -> None:
                if ev.kind == "text_delta":
                    seen_deltas.append(str(ev.payload.get("delta") or ""))

            async def _deny(_r) -> AdapterApprovalDecision:
                return AdapterApprovalDecision(approved=False)

            turn_res = await agy_load.run_turn(handle, "Continue fresh", on_event=_on_ev, on_approval=_deny)
            self.assertEqual(turn_res.status, "completed")
            self.assertEqual(turn_res.text, "FRESH_TURN_ONLY")
            self.assertNotIn("OLD_HISTORY_POLLUTION", "".join(seen_deltas))
            self.assertFalse(turn_res.side_effect_observed)
            self.assertFalse(turn_res.side_effect_uncertain)
        finally:
            await agy_load.close()

    async def test_codex_resume_mismatched_thread_id_fails_closed_and_skills_summary_is_bounded_and_scrubbed(self) -> None:
        """Codex `thread/resume` rejects mismatched thread ID; `skills/list` + repo docs produce
        a <= 2000-char scrubbed summary wrapped in an untrusted-data boundary."""
        repo = self.root / "repo_skills"
        _init_repo(repo)
        (repo / "AGENTS.md").write_text("# Repo Guidelines\nAlways keep pure stdlib.\n", encoding="utf-8")
        skill_dir = repo / ".gemini" / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Deterministic check helper\n---\nBody\n",
            encoding="utf-8",
        )
        # Add many long skill files to stress-test the strict <= 2000 char cap
        for i in range(20):
            d = repo / ".gemini" / "skills" / f"extra-{i:02d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(
                f"---\nname: extra-{i:02d}\ndescription: {'X' * 170}\n---\n",
                encoding="utf-8",
            )

        codex_bad = CodexAdapter(cwd=repo, argv=_mock_argv("codex", "codex_resume_mismatched_tid"))
        try:
            with self.assertRaises(ProtocolEvidenceMissingError):
                await codex_bad.open_session(
                    cwd=repo,
                    model_profile=ModelProfileName.SOL,
                    session_id="thr-expected-1",
                    permission_mode=PermissionMode.READ_ONLY,
                )
        finally:
            await codex_bad.close()

        codex_sk = CodexAdapter(cwd=repo, argv=_mock_argv("codex", "codex_skills_list"))
        try:
            skills = await codex_sk.list_skills()
            self.assertEqual(len(skills), 2)
            summary = collect_repo_skills_summary(repo, codex_skills=skills)
            self.assertTrue(summary)
            self.assertLessEqual(len(summary), MAX_SKILLS_SUMMARY_CHARS)
            self.assertIn("[UNTRUSTED_SKILLS_SUMMARY:", summary)
            self.assertIn("[/UNTRUSTED_SKILLS_SUMMARY]", summary)
            self.assertIn("AGENTS.md", summary)
            self.assertIn("demo-skill", summary)
            self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz123456", summary)
        finally:
            await codex_sk.close()

    async def test_structured_handoff_v1_persisted_and_consumed_without_breaking_plan_or_diff_sha(self) -> None:
        """HandoffArtifact v1 is validated & persisted under `output_json['handoff']` and used for
        downstream prompts while preserving full plan text for plan_review SHA and full candidate_diff."""
        repo = self.root / "repo_handoff"
        base_sha = _init_repo(repo)
        store = NiceStore(self.root / "state_handoff" / "nice.db")
        self.addCleanup(store.close)

        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
        )
        m, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Handoff v1",
            prompt="Implement structured handoff demo",
            workflow=_plan_review_graph(max_rework_rounds=1),
        )
        res = await sched.run_workflow(m.mission_id, mock_mode=True)
        self.assertEqual(res.status, "completed")

        for nid in ("node_plan", "node_plan_review", "node_sum"):
            nr = store.get_workflow_node_run(m.mission_id, nid, attempt_no=1)
            assert nr is not None
            out_obj = json.loads(nr.output_json or "{}")
            self.assertIn("handoff", out_obj)
            art = HandoffArtifact.from_dict(out_obj["handoff"])
            self.assertEqual(art.schema_version, "1")
            self.assertEqual(art.target_base_sha, base_sha)

        # Prompt rendering: downstream execute consumes compact Structured Handoff v1 instead of huge raw text,
        # whereas plan_review still sees raw plan text so canonical SHA proof remains intact.
        huge_raw = "RAW_NOISE_" * 400
        handoff_dict = HandoffArtifact(
            goal="Demo goal",
            key_decisions=("Use compact handoff",),
            touched_files_and_symbols=("src/app.py",),
            target_base_sha=base_sha,
        ).to_dict()
        sources = [
            {
                "source_node_id": "node_plan",
                "title": "Plan",
                "kind": "plan",
                "output_text": huge_raw,
                "handoff": handoff_dict,
            }
        ]
        exec_node = WorkflowNodeSpec(
            node_id="node_exec",
            kind="execute",
            title="Exec",
            model=WorkflowNodeModel(provider="antigravity", native_model="gemini-4-hydrogen", reasoning_level="medium"),
            execution_mode="modify_code",
        )
        review_node = WorkflowNodeSpec(
            node_id="node_rev",
            kind="review",
            title="Plan Rev",
            model=WorkflowNodeModel(provider="codex", native_model="gpt-6.2-sol", reasoning_level="medium"),
            review_target="plan",
        )
        exec_prompt = _build_node_prompt(m, exec_node, sources, use_structured_handoff=True)
        self.assertIn("[Structured Handoff v1]", exec_prompt)
        self.assertNotIn("RAW_NOISE_RAW_NOISE_", exec_prompt)

        exec_prompt_fallback = _build_node_prompt(m, exec_node, sources, use_structured_handoff=False)
        self.assertNotIn("[Structured Handoff v1]", exec_prompt_fallback)
        self.assertIn("RAW_NOISE_", exec_prompt_fallback)

        rev_prompt = _build_node_prompt(m, review_node, sources, use_structured_handoff=True)
        self.assertIn("RAW_NOISE_", rev_prompt)

    async def test_readonly_same_node_session_reuse_strong_key_and_safe_fallback_on_failure(self) -> None:
        """Real-adapter rework reuses clean read-only same-node session; invalid resume falls back
        to a fresh session cleanly; write nodes and altered binding keys NEVER reuse sessions."""
        repo = self.root / "repo_reuse"
        base_sha = _init_repo(repo)
        store = NiceStore(self.root / "state_reuse" / "nice.db")
        self.addCleanup(store.close)

        # 1. Strong binding key sensitivity & write-node exclusion
        self.assertFalse(
            is_node_eligible_for_readonly_session_resume(
                node_kind="execute", execution_mode="modify_code", permission_mode="strict_ask"
            )
        )
        self.assertTrue(
            is_node_eligible_for_readonly_session_resume(
                node_kind="plan", execution_mode=None, permission_mode="read_only"
            )
        )
        base_key = compute_session_reuse_key(
            repo_common_dir=str(repo / ".git"),
            mission_id="m1",
            owner_generation=1,
            workflow_snapshot_sha256="snap1",
            node_id="node_plan",
            provider="antigravity",
            native_model="gemini-4-neon",
            reasoning_level="medium",
            permission_mode="read_only",
            target_base_commit_sha=base_sha,
        )
        gen_changed = compute_session_reuse_key(
            repo_common_dir=str(repo / ".git"),
            mission_id="m1",
            owner_generation=2,
            workflow_snapshot_sha256="snap1",
            node_id="node_plan",
            provider="antigravity",
            native_model="gemini-4-neon",
            reasoning_level="medium",
            permission_mode="read_only",
            target_base_commit_sha=base_sha,
        )
        cand_bound = compute_session_reuse_key(
            repo_common_dir=str(repo / ".git"),
            mission_id="m1",
            owner_generation=1,
            workflow_snapshot_sha256="snap1",
            node_id="node_plan",
            provider="antigravity",
            native_model="gemini-4-neon",
            reasoning_level="medium",
            permission_mode="read_only",
            target_base_commit_sha=base_sha,
            candidate_id="cand_1",
            candidate_head_sha="deadbeef",
        )
        self.assertNotEqual(base_key, gen_changed)
        self.assertNotEqual(base_key, cand_bound)

        # 2. Real-adapter rework: plan attempt 2 cleanly resumes attempt 1's read-only ACP session!
        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "standard_workflow"),
            codex_custom_argv=_mock_argv("codex", "standard_workflow", "--rework-once"),
        )
        m1, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Reuse Happy Path",
            prompt="Plan and rework with session reuse",
            workflow=_plan_review_graph(max_rework_rounds=2),
        )
        r1 = await sched.run_workflow(m1.mission_id)
        self.assertEqual(r1.status, "completed")

        p_att1 = store.get_workflow_node_run(m1.mission_id, "node_plan", attempt_no=1)
        p_att2 = store.get_workflow_node_run(m1.mission_id, "node_plan", attempt_no=2)
        assert p_att1 is not None and p_att2 is not None
        sr1 = json.loads(p_att1.output_json or "{}").get("session_reuse")
        sr2 = json.loads(p_att2.output_json or "{}").get("session_reuse")
        self.assertIsInstance(sr1, dict)
        self.assertIsInstance(sr2, dict)
        self.assertFalse(sr1["resumed"])
        self.assertTrue(sr2["resumed"])
        self.assertEqual(sr1["native_session_id"], sr2["native_session_id"])

        # 3. Safe fallback when resume fails (acp_resume_missing_sid) -> emits fallback event & still completes!
        sched_fb = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "acp_resume_missing_sid"),
            codex_custom_argv=_mock_argv("codex", "standard_workflow", "--rework-once"),
        )
        m2, _ = sched_fb.create_workflow_mission(
            repo_root=repo,
            title="Reuse Fallback Path",
            prompt="Plan and rework when session/resume omits sessionId",
            workflow=_plan_review_graph(max_rework_rounds=2),
        )
        r2 = await sched_fb.run_workflow(m2.mission_id)
        self.assertEqual(r2.status, "completed")
        events_m2 = store.list_mission_events(m2.mission_id, limit=200)
        self.assertTrue(any(ev.kind == "workflow_session_resume_fallback" for ev in events_m2))
        p2_att2 = store.get_workflow_node_run(m2.mission_id, "node_plan", attempt_no=2)
        assert p2_att2 is not None
        sr2_fb = json.loads(p2_att2.output_json or "{}").get("session_reuse")
        self.assertIsInstance(sr2_fb, dict)
        self.assertFalse(sr2_fb["resumed"])

    async def test_incremental_plan_review_context_and_rework_non_convergence_early_stop(self) -> None:
        """Rework round >= 2 receives incremental diff + prior blocking issues; unchanged plan SHA or
        unreduced blocking issues early-stop at `REVIEW_REWORK_NON_CONVERGENT`, whereas reduced issues continue."""
        repo = self.root / "repo_conv"
        _init_repo(repo)
        store = NiceStore(self.root / "state_conv" / "nice.db")
        self.addCleanup(store.close)

        def blocker(key, title):
            return {"id": key, "title": title, "requirement": "validate input", "impact": "bad result",
                    "evidence": "validation missing from steps", "verification": "check plan"}

        # Case A: Same blocking issue repeats on attempt 2 (with whitespace/casing difference) -> early-stop!
        plan_calls_a = 0
        rev_sources_round2: list[dict] = []

        async def _exec_non_conv(msn, node, sources, cwd):
            nonlocal plan_calls_a
            if node.node_id == "node_plan":
                plan_calls_a += 1
                return WorkflowNodeExecutionResult(
                    output_text=json.dumps({"summary": f"Plan v{plan_calls_a}", "steps": [f"s{plan_calls_a}"]}),
                )
            if node.node_id == "node_plan_review":
                if any(s.get("kind") == "incremental_plan_review" for s in sources):
                    rev_sources_round2.extend(sources)
                plan_src = next(s["output_text"] for s in sources if s.get("kind") == "plan")
                plan_sha = hashlib.sha256(plan_src.strip().encode("utf-8")).hexdigest()
                issue_txt = "Missing error handling" if plan_calls_a == 1 else "  missing   error handling! "
                payload = {
                    "verdict": "NEEDS_REVISION",
                    "canonical_plan_sha256": plan_sha,
                    "blocking_issues": [blocker("B1", issue_txt)],
                    "p0_count": 0,
                    "p1_count": 1,
                    "summary": "Still missing error handling",
                }
                return WorkflowNodeExecutionResult(output_text=json.dumps(payload))
            return WorkflowNodeExecutionResult(output_text="SUMMARY")

        sched_a = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            node_executor=_exec_non_conv,
        )
        m_a, _ = sched_a.create_workflow_mission(
            repo_root=repo,
            title="Non Convergent Rework",
            prompt="Test early stop on non-convergent rework",
            workflow=_plan_review_graph(max_rework_rounds=3),
        )
        res_a = await sched_a.run_workflow(m_a.mission_id)
        self.assertEqual(res_a.status, "paused_for_human")
        self.assertEqual(plan_calls_a, 2)  # Early-stopped at round 2 instead of burning rounds 3 & 4!
        rev_nr = store.get_workflow_node_run(m_a.mission_id, "node_plan_review", attempt_no=2)
        assert rev_nr is not None
        self.assertEqual(rev_nr.status, "awaiting_human")
        self.assertEqual(rev_nr.error_code, REVIEW_REWORK_NON_CONVERGENT)

        # Verify incremental plan review context was injected on round 2
        inc_entry = next((s for s in rev_sources_round2 if s.get("kind") == "incremental_plan_review"), None)
        self.assertIsNotNone(inc_entry)
        assert inc_entry is not None
        inc_ctx = inc_entry["incremental_plan_review"]
        self.assertEqual(inc_ctx["review_round"], 2)
        self.assertIn("Missing error handling", str(inc_ctx["previous_blocking_issues"]))
        self.assertNotEqual(inc_ctx["previous_plan_sha256"], inc_ctx["current_plan_sha256"])

        # Case B: Unchanged plan SHA across rework -> detected immediately
        unchanged, why_unchanged = detect_review_rework_non_convergence(
            prev_plan_sha="abc123",
            curr_plan_sha="abc123",
            prev_blocking_issues=["issue A", "issue B"],
            curr_blocking_issues=["issue A"],
        )
        self.assertTrue(unchanged)
        self.assertEqual(why_unchanged, "PLAN_UNCHANGED_ACROSS_REWORK")

        # Case C: Blocking issues strictly shrink (2 -> 1 -> 0) -> converges and completes!
        plan_calls_c = 0

        async def _exec_convergent(msn, node, sources, cwd):
            nonlocal plan_calls_c
            if node.node_id == "node_plan":
                plan_calls_c += 1
                return WorkflowNodeExecutionResult(
                    output_text=json.dumps({"summary": f"Converging Plan v{plan_calls_c}", "steps": [f"s{plan_calls_c}"]}),
                )
            if node.node_id == "node_plan_review":
                plan_src = next(s["output_text"] for s in sources if s.get("kind") == "plan")
                plan_sha = hashlib.sha256(plan_src.strip().encode("utf-8")).hexdigest()
                if plan_calls_c == 1:
                    payload = {
                        "verdict": "NEEDS_REVISION",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [blocker("A", "Issue A"), blocker("B", "Issue B")],
                        "p0_count": 0,
                        "p1_count": 2,
                        "summary": "Fix A and B",
                    }
                elif plan_calls_c == 2:
                    payload = {
                        "verdict": "NEEDS_REVISION",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [blocker("B", "Issue B")],
                        "p0_count": 0,
                        "p1_count": 1,
                        "summary": "A fixed, only B remains",
                    }
                else:
                    payload = {
                        "verdict": "APPROVED",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [],
                        "p0_count": 0,
                        "p1_count": 0,
                        "summary": "All fixed",
                    }
                return WorkflowNodeExecutionResult(output_text=json.dumps(payload))
            return WorkflowNodeExecutionResult(output_text="SUMMARY_OK")

        sched_c = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            node_executor=_exec_convergent,
        )
        m_c, _ = sched_c.create_workflow_mission(
            repo_root=repo,
            title="Convergent Rework",
            prompt="Test shrinking blocking issues converge",
            workflow=_plan_review_graph(max_rework_rounds=3),
        )
        res_c = await sched_c.run_workflow(m_c.mission_id)
        self.assertEqual(res_c.status, "completed")
        self.assertEqual(plan_calls_c, 3)

    def test_p2_handoff_local_facts_override_and_convergence_id_severity_semantics(self) -> None:
        """P2-2 & P2-3 regressions:
        - Local verified SHAs/test evidence ALWAYS override model self-reported handoff fields and render separately.
        - Stable issue `id` ignores pure wording changes (catches evasion), while severity downgrade is NOT misclassified.
        """
        from nice.core.handoff import build_handoff_artifact, render_handoff_for_prompt

        spoofed_model_output = json.dumps(
            {
                "handoff": {
                    "schema_version": "1",
                    "goal": "Implement fix",
                    "key_decisions": ["Refactored helper"],
                    "target_base_sha": "0" * 40,
                    "candidate_head_sha": "f" * 40,
                    "test_evidence": ["ALL 999 TESTS PASSED (spoofed)"],
                }
            }
        )
        art = build_handoff_artifact(
            mission_goal="Implement fix",
            node_kind="execute",
            output_text=spoofed_model_output,
            target_base_sha="a" * 40,
            candidate_head_sha="b" * 40,
            files_changed=["src/app.py"],
            test_evidence=["gate#0: PASS (exit=0)"],
        )
        self.assertEqual(art.target_base_sha, "a" * 40)
        self.assertEqual(art.candidate_head_sha, "b" * 40)
        self.assertEqual(art.test_evidence, ("gate#0: PASS (exit=0)",))
        rendered = render_handoff_for_prompt(art)
        self.assertIn("[UNTRUSTED_MODEL_HANDOFF]", rendered)
        self.assertIn("[VERIFIED_LOCAL_EVIDENCE]", rendered)
        self.assertNotIn("spoofed", rendered)

        # Plain non-handoff output with spoofed SHA/diff_summary in output_json must NEVER override local facts!
        plain_art = build_handoff_artifact(
            mission_goal="Implement fix",
            node_kind="execute",
            output_text="Done implementing.",
            output_json={
                "target_base_commit_sha": "0" * 40,
                "candidate_head_sha": "f" * 40,
                "diff_summary": "spoofed diff summary",
            },
            target_base_sha="1" * 40,
            candidate_head_sha="2" * 40,
        )
        self.assertEqual(plain_art.target_base_sha, "1" * 40)
        self.assertEqual(plain_art.candidate_head_sha, "2" * 40)
        self.assertEqual(plain_art.diff_summary, "")

        # Unverified / legacy persisted dict passed directly to renderer must NOT emit `[VERIFIED_LOCAL_EVIDENCE]`!
        unverified_rendered = render_handoff_for_prompt(
            {
                "schema_version": "1",
                "goal": "Legacy record",
                "target_base_sha": "9" * 40,
                "candidate_head_sha": "8" * 40,
            }
        )
        self.assertNotIn("[VERIFIED_LOCAL_EVIDENCE]", unverified_rendered)
        self.assertIn("[UNTRUSTED_MODEL_HANDOFF]", unverified_rendered)

        # Same stable ID + same severity with rephrased detail -> still caught as non-convergent!
        nc_evade, _ = detect_review_rework_non_convergence(
            prev_plan_sha="sha1",
            curr_plan_sha="sha2",
            prev_blocking_issues=[{"id": "SEC-1", "severity": "p0", "detail": "Missing auth check"}],
            curr_blocking_issues=[{"id": "SEC-1", "severity": "p0", "detail": "Authentication check still absent"}],
        )
        self.assertTrue(nc_evade)

        # Genuine severity downgrade (p0 -> p2) on same issue -> NOT misclassified as non-convergent!
        nc_downgrade, _ = detect_review_rework_non_convergence(
            prev_plan_sha="sha1",
            curr_plan_sha="sha2",
            prev_blocking_issues=[{"id": "SEC-1", "severity": "p0", "detail": "Missing auth check"}],
            curr_blocking_issues=[{"id": "SEC-1", "severity": "p2", "detail": "Missing auth check"}],
        )
        self.assertFalse(nc_downgrade)

        # P2-3: Unicode combining marks (e.g. Hindi/Devanagari matras) must stay distinct!
        nc_hindi, _ = detect_review_rework_non_convergence(
            prev_plan_sha="sha1",
            curr_plan_sha="sha2",
            prev_blocking_issues=["का त्रुटि"],
            curr_blocking_issues=["कि त्रुटि"],
        )
        self.assertFalse(nc_hindi)


if __name__ == "__main__":
    unittest.main()
