"""Phase 4B.2 BudgetManager, Quota Guard, Rate-Limit Backoff, and Recovery Tests (0 Live Models)."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from nice.adapters.base import MissionError
from nice.core.budget import (
    PAUSE_REASON_QUOTA_EXHAUSTED,
    BudgetManager,
    BudgetPolicy,
    RateLimitedNodeError,
    make_budget_scope_key,
)
from nice.core.models import (
    NodeTelemetryRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    WorkflowCandidateRecord,
)
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_candidates import run_candidate_gates, run_candidate_review
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import capture_git_snapshot
from nice.desktop_workflow_worker import _serialize_mission_bundle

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


def _single_node_graph(
    *,
    node_id: str = "node_a",
    kind: str = "plan",
    execution_mode: str | None = None,
    review_target: str | None = None,
    provider: str = "codex",
    native_model: str = "gpt-6.2-sol",
) -> dict:
    node: dict = {
        "node_id": node_id,
        "kind": kind,
        "title": f"Node {node_id}",
        "model": {"provider": provider, "native_model": native_model, "reasoning_level": "medium"},
        "instructions": "",
        "position": {"x": 80, "y": 80},
    }
    if execution_mode is not None:
        node["execution_mode"] = execution_mode
    if review_target is not None:
        node["review_target"] = review_target
    return {"format_version": 2, "nodes": [node], "edges": []}


class TestPhase4BBudgetManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._old_live = os.environ.get("NICE_ALLOW_LIVE_MODELS")
        os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"
        self._tmp = tempfile.TemporaryDirectory(prefix="nice-4b2-", ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        if self._old_live is None:
            os.environ.pop("NICE_ALLOW_LIVE_MODELS", None)
        else:
            os.environ["NICE_ALLOW_LIVE_MODELS"] = self._old_live

    async def test_reservation_lifecycle_generation_fencing_and_crash_recovery(self) -> None:
        """Verify 3-phase reservation protocol, owner_generation fencing, and crash recovery rules."""
        repo = self.root / "repo_life"
        _init_repo(repo)
        store = NiceStore(self.root / "state_life" / "nice.db")
        self.addCleanup(store.close)

        bm = BudgetManager(
            store,
            policy=BudgetPolicy(max_calls_per_mission=5, reserve_final_review_slot=False),
        )
        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
        )
        mission, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Reservation Lifecycle",
            prompt="Test reservations",
            workflow=_single_node_graph(node_id="n1"),
        )
        gen1 = mission.owner_generation

        # 1. Non-null deterministic scope_key + idempotent re-reserve while still `reserved`
        d1 = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen1,
            scope_kind="dag_node",
            node_id="n1",
            attempt_no=1,
            provider="codex",
            native_model="gpt-6.2-sol",
        )
        self.assertTrue(d1.allowed)
        self.assertIsNotNone(d1.reservation)
        assert d1.reservation is not None
        self.assertEqual(d1.reservation.scope_key, "dag:n1")
        self.assertEqual(d1.reservation.status, "reserved")

        d1_idem = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen1,
            scope_kind="dag_node",
            node_id="n1",
            attempt_no=1,
            provider="codex",
            native_model="gpt-6.2-sol",
        )
        self.assertTrue(d1_idem.allowed)
        self.assertEqual(d1_idem.reservation.reservation_id, d1.reservation.reservation_id)

        # 2. Stale owner_generation rejected across all operations
        d_stale = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen1 + 99,
            scope_kind="dag_node",
            node_id="n2",
            attempt_no=1,
            provider="codex",
        )
        self.assertFalse(d_stale.allowed)
        self.assertEqual(d_stale.reason_code, "STALE_MISSION_GENERATION")
        for action in (bm.mark_dispatched, bm.settle, bm.refund_if_undispatched):
            with self.subTest(action=action.__name__):
                self.assertEqual(action("missing", gen1), (False, "RESERVATION_NOT_FOUND"))
                self.assertEqual(action(d1.reservation.reservation_id, gen1 + 99), (False, "STALE_MISSION_GENERATION"))

        # 3. Advance n1 to `dispatched`; refund_if_undispatched MUST fail (never refunds dispatched!)
        ok_d, _ = bm.mark_dispatched(d1.reservation.reservation_id, gen1)
        self.assertTrue(ok_d)
        ok_ref_disp, why_ref_disp = bm.refund_if_undispatched(d1.reservation.reservation_id, gen1)
        self.assertFalse(ok_ref_disp)
        self.assertIn("NOT_UNDISPATCHED", why_ref_disp)

        # 4. Create a second reservation left at `reserved` (undispatched before crash)
        d2 = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen1,
            scope_kind="dag_node",
            node_id="n2",
            attempt_no=1,
            provider="antigravity",
            native_model="gemini-4-hydrogen",
        )
        self.assertTrue(d2.allowed)
        assert d2.reservation is not None

        # A third reservation settles once. Repeated settle is idempotent; neither
        # refund nor dispatch may convert the terminal state back to an active one.
        d3 = bm.try_reserve(
            mission_id=mission.mission_id, owner_generation=gen1, scope_kind="dag_node",
            node_id="n3", attempt_no=1, provider="codex",
        )
        self.assertTrue(d3.allowed)
        assert d3.reservation is not None
        rid3 = d3.reservation.reservation_id
        self.assertEqual(bm.settle(rid3, gen1), (True, "OK"))
        self.assertEqual(bm.settle(rid3, gen1), (True, "ALREADY_SETTLED"))
        self.assertEqual(bm.mark_dispatched(rid3, gen1), (False, "INVALID_STATE:settled"))
        self.assertEqual(bm.refund_if_undispatched(rid3, gen1), (False, "NOT_UNDISPATCHED:settled"))

        # 5. Simulate crash recovery via `recover_workflow_run` (advances owner_generation)
        rec = sched.recover_workflow_run(mission.mission_id)
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["owner_generation"], gen1 + 1)
        self.assertEqual(rec["budget_reconcile"]["refunded_count"], 1)
        self.assertEqual(rec["budget_reconcile"]["settled_dispatched_count"], 1)

        r1_after = store.get_budget_reservation(d1.reservation.reservation_id)
        r2_after = store.get_budget_reservation(d2.reservation.reservation_id)
        assert r1_after is not None and r2_after is not None
        self.assertEqual(r1_after.status, "settled")   # dispatched -> conservatively settled!
        self.assertEqual(r2_after.status, "refunded")  # reserved -> safely refunded!

        # Old generation can no longer settle or refund after recovery
        ok_old, why_old = bm.settle(d1.reservation.reservation_id, gen1)
        self.assertFalse(ok_old)
        self.assertEqual(why_old, "STALE_MISSION_GENERATION")

    async def test_codex_soft_headroom_vs_ordinary_usage_disallowed_and_verified_resets_at_refresh(self) -> None:
        """Codex 20% soft headroom pauses non-final-review only; ordinaryUsageAllowed=false pauses ALL;
        elapsed resetsAt requires verified accountId+limitId refresh before allowing resumption."""
        repo = self.root / "repo_codex_q"
        _init_repo(repo)
        store = NiceStore(self.root / "state_codex_q" / "nice.db")
        self.addCleanup(store.close)

        bm = BudgetManager(store, policy=BudgetPolicy(codex_soft_headroom_pct=20))
        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
        )
        mission, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Codex Headroom",
            prompt="Check quota",
            workflow=_single_node_graph(node_id="plan_codex", kind="plan", provider="codex"),
        )
        gen = mission.owner_generation
        future_reset = int(time.time()) + 3600

        # 1. 85% secondary used (>= 80% threshold for 20% soft headroom), ordinaryUsageAllowed=True
        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="pqs_soft_low",
                provider="codex",
                account_id="acct-real-001",
                limit_id="codex",
                plan_type="plus",
                primary_used_percent=10,
                primary_window_mins=300,
                primary_resets_at=future_reset,
                secondary_used_percent=85,
                secondary_window_mins=10080,
                secondary_resets_at=future_reset,
                ordinary_usage_allowed=True,
                observation=ObservationKind.OBSERVED.value,
            )
        )
        non_rev = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="dag_node",
            node_id="plan_codex",
            attempt_no=1,
            provider="codex",
            is_final_review=False,
        )
        self.assertFalse(non_rev.allowed)
        self.assertEqual(non_rev.reason_code, "CODEX_SOFT_HEADROOM_LOW")
        self.assertEqual(non_rev.pause_reason, PAUSE_REASON_QUOTA_EXHAUSTED)

        # Final review IS allowed under soft headroom low as long as ordinaryUsageAllowed != False
        fin_rev = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="candidate_review",
            node_id="plan_codex",
            candidate_id="cand_ok_1",
            attempt_no=1,
            provider="codex",
            is_final_review=True,
        )
        self.assertTrue(fin_rev.allowed)
        assert fin_rev.reservation is not None
        bm.refund_if_undispatched(fin_rev.reservation.reservation_id, gen)

        # 2. ordinaryUsageAllowed=False pauses ALL nodes including final review, even if resetsAt is in the past
        past_reset = int(time.time()) - 5
        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="pqs_disallowed",
                provider="codex",
                account_id="acct-real-001",
                limit_id="codex",
                plan_type="plus",
                primary_used_percent=100,
                primary_window_mins=300,
                primary_resets_at=past_reset,
                secondary_used_percent=95,
                secondary_window_mins=10080,
                secondary_resets_at=future_reset,
                ordinary_usage_allowed=False,
                rate_limit_reached_type="primary",
                observation=ObservationKind.OBSERVED.value,
            )
        )
        fin_blocked = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="candidate_review",
            node_id="plan_codex",
            candidate_id="cand_ok_1",
            attempt_no=2,
            provider="codex",
            is_final_review=True,
        )
        self.assertFalse(fin_blocked.allowed)
        self.assertEqual(fin_blocked.reason_code, "CODEX_ORDINARY_USAGE_DISALLOWED")
        self.assertTrue(fin_blocked.requires_quota_refresh)

        # 3. Scheduler refresh verification: wrong accountId MUST NOT resume; matching accountId+limitId resumes!
        refresh_calls = 0

        async def _wrong_account_refresher(_prov: str, _cwd: Path) -> list[ProviderQuotaSnapshotRecord]:
            nonlocal refresh_calls
            refresh_calls += 1
            return [
                ProviderQuotaSnapshotRecord(
                    id=f"pqs_wrong_{refresh_calls}",
                    provider="codex",
                    account_id="acct-WRONG-999",
                    limit_id="codex",
                    plan_type="plus",
                    primary_used_percent=5,
                    secondary_used_percent=10,
                    ordinary_usage_allowed=True,
                    observation=ObservationKind.OBSERVED.value,
                )
            ]

        sched_wrong = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
            quota_refresher=_wrong_account_refresher,
        )
        run_wrong = await sched_wrong.run_workflow(mission.mission_id, mock_mode=True)
        self.assertEqual(run_wrong.status, "paused_for_human")
        self.assertEqual(refresh_calls, 1)
        nr_w = store.get_workflow_node_run(mission.mission_id, "plan_codex", attempt_no=1)
        assert nr_w is not None
        self.assertEqual(nr_w.status, "awaiting_human")
        self.assertEqual(nr_w.error_code, PAUSE_REASON_QUOTA_EXHAUSTED)

        # Re-record disallowed snapshot for acct-real-001 (since wrong refresh wrote acct-WRONG-999),
        # then resume with matching acct-real-001 refreshed healthy snapshot.
        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="pqs_disallowed_again",
                provider="codex",
                account_id="acct-real-001",
                limit_id="codex",
                plan_type="plus",
                primary_used_percent=100,
                primary_resets_at=past_reset,
                secondary_used_percent=95,
                ordinary_usage_allowed=False,
                observation=ObservationKind.OBSERVED.value,
            )
        )
        resumed = sched_wrong.resume_quota_paused_node(
            mission.mission_id,
            "plan_codex",
            expected_generation=gen,
            expected_attempt_no=1,
        )
        self.assertEqual(resumed["node_status"], "ready")

        async def _good_refresher(_prov: str, _cwd: Path) -> list[ProviderQuotaSnapshotRecord]:
            return [
                ProviderQuotaSnapshotRecord(
                    id="pqs_refreshed_good",
                    provider="codex",
                    account_id="acct-real-001",
                    limit_id="codex",
                    plan_type="plus",
                    primary_used_percent=5,
                    secondary_used_percent=20,
                    ordinary_usage_allowed=True,
                    observation=ObservationKind.OBSERVED.value,
                )
            ]

        sched_good = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
            quota_refresher=_good_refresher,
        )
        run_ok = await sched_good.run_workflow(mission.mission_id, mock_mode=True)
        self.assertEqual(run_ok.status, "completed")

    async def test_final_review_slot_reservation_and_candidate_review_budget_accounting(self) -> None:
        """Reserve final-review slot for actual eligible independent reviewer provider, enforce
        observed next-turn token cap, and account `run_candidate_review` in `budget_reservations`."""
        repo = self.root / "repo_rev_slot"
        base_sha = _init_repo(repo)
        store = NiceStore(self.root / "state_rev_slot" / "nice.db")
        self.addCleanup(store.close)

        bm = BudgetManager(
            store,
            policy=BudgetPolicy(
                max_calls_per_mission=3,
                max_calls_per_provider={"codex": 2, "antigravity": 3},
                reserve_final_review_slot=True,
            ),
        )
        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
        )
        mission, wf_run = sched.create_workflow_mission(
            repo_root=repo,
            title="Final Review Slot",
            prompt="Modify auth/login.py safely",
            workflow=_single_node_graph(
                node_id="impl_1",
                kind="execute",
                execution_mode="modify_code",
                provider="antigravity",
                native_model="gemini-4-hydrogen",
            ),
            gate_commands=[("ok", [sys.executable, "-c", "print('ok')"])],
        )
        gen = mission.owner_generation

        # Consume 1 codex call for a non-final-review node (e.g. plan_review)
        r1 = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="dag_node",
            node_id="plan_rev",
            attempt_no=1,
            provider="codex",
            is_final_review=False,
            eligible_review_providers=("codex",),
        )
        self.assertTrue(r1.allowed)
        assert r1.reservation is not None
        bm.mark_dispatched(r1.reservation.reservation_id, gen)
        bm.settle(r1.reservation.reservation_id, gen)

        # Second non-final-review codex call MUST be blocked because codex is the ONLY eligible
        # independent reviewer (1/2 used, 1 reserved for final review)
        r2_blocked = bm.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="dag_node",
            node_id="extra_codex",
            attempt_no=1,
            provider="codex",
            is_final_review=False,
            eligible_review_providers=("codex",),
        )
        self.assertFalse(r2_blocked.allowed)
        self.assertEqual(r2_blocked.reason_code, "FINAL_REVIEW_SLOT_RESERVED")

        # Prepare a real committed candidate from antigravity so `run_candidate_review` uses the reserved codex slot
        run_res = await sched.run_workflow(mission.mission_id, mock_mode=True)
        self.assertEqual(run_res.status, "completed")
        cands = store.list_workflow_candidates(mission.mission_id)
        self.assertEqual(len(cands), 1)
        cand = cands[0]

        async def _mock_rev(msn, c, diff_b, target_sha, prov, model):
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

        # Total used so far: 2/3 (plan_rev codex + impl_1 antigravity); codex 1/2 -> final review consumes slot #3 (codex #2)
        rev_ev = await run_candidate_review(
            store,
            store.get_mission(mission.mission_id) or mission,
            store.get_workflow_run(mission.mission_id) or wf_run,
            cand.candidate_id,
            reviewer_provider="codex",
            reviewer_model="gpt-6.2-sol",
            require_sandboxed_gates=False,
            review_executor=_mock_rev,
            budget_manager=bm,
        )
        self.assertEqual(rev_ev.verdict, "approved")

        # Verify `candidate_review` reservation was recorded and settled
        rev_res = [
            r
            for r in store.list_budget_reservations(mission.mission_id)
            if r.scope_kind == "candidate_review" and r.candidate_id == cand.candidate_id
        ]
        self.assertEqual(len(rev_res), 1)
        self.assertEqual(rev_res[0].scope_key, f"rev:{cand.candidate_id}")
        self.assertEqual(rev_res[0].status, "settled")

        # Another candidate review exceeds hard budget (3/3) -> fail-closed MissionError
        with self.assertRaises(MissionError) as cm:
            await run_candidate_review(
                store,
                store.get_mission(mission.mission_id) or mission,
                store.get_workflow_run(mission.mission_id) or wf_run,
                cand.candidate_id,
                reviewer_provider="codex",
                reviewer_model="gpt-6.2-sol",
                require_sandboxed_gates=False,
                review_executor=_mock_rev,
                budget_manager=bm,
            )
        self.assertEqual(cm.exception.code, PAUSE_REASON_QUOTA_EXHAUSTED)

        # Next-turn observed token admission control check
        bm_tok = BudgetManager(
            store,
            policy=BudgetPolicy(max_observed_tokens_next_turn=500, reserve_final_review_slot=False),
        )
        store.upsert_node_telemetry(
            NodeTelemetryRecord(
                id="tel_obs_500",
                mission_id=mission.mission_id,
                owner_generation=gen,
                scope_kind="dag_node",
                node_id="impl_1",
                attempt_no=1,
                provider="antigravity",
                usage_observation=ObservationKind.OBSERVED.value,
                total_tokens=550,
            )
        )
        tok_dec = bm_tok.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=gen,
            scope_kind="dag_node",
            node_id="next_node",
            attempt_no=1,
            provider="antigravity",
        )
        self.assertFalse(tok_dec.allowed)
        self.assertEqual(tok_dec.reason_code, "OBSERVED_TOKEN_BUDGET_EXHAUSTED")

    async def test_rate_limit_backoff_releases_concurrency_slot_cancel_during_wait_and_restart_cooldown(self) -> None:
        """Rate-limited node exits active_tasks to free max_concurrency=1 slot for sibling provider;
        cancellation during wait terminates promptly; worker restart preserves persisted cooldown."""
        repo = self.root / "repo_backoff"
        _init_repo(repo)
        store = NiceStore(self.root / "state_backoff" / "nice.db")
        self.addCleanup(store.close)

        parallel_graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_agy",
                    "kind": "plan",
                    "title": "AGY Node",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "low"},
                    "instructions": "",
                    "position": {"x": 80, "y": 80},
                },
                {
                    "node_id": "node_codex",
                    "kind": "plan",
                    "title": "Codex Node",
                    "model": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "low"},
                    "instructions": "",
                    "position": {"x": 80, "y": 240},
                },
            ],
            "edges": [],
        }

        timeline: list[tuple[str, float]] = []
        agy_calls = 0

        async def _exec(msn, node, sources, cwd):
            nonlocal agy_calls
            timeline.append((f"start:{node.node_id}", time.monotonic()))
            if node.node_id == "node_agy":
                agy_calls += 1
                if agy_calls == 1:
                    raise RateLimitedNodeError(
                        provider="antigravity",
                        error_code="rate_limited_429",
                        message="429 Too Many Requests",
                        retry_after_s=0.35,
                    )
            await asyncio.sleep(0.03)
            timeline.append((f"done:{node.node_id}", time.monotonic()))
            return WorkflowNodeExecutionResult(output_text=f"OK:{node.node_id}")

        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_policy=BudgetPolicy(max_rate_limit_retries_per_attempt=2, max_auto_wait_cooldown_s=5.0),
            node_executor=_exec,
        )
        m1, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Slot Release Test",
            prompt="Run two roots with max_concurrency=1",
            workflow=parallel_graph,
            max_concurrency=1,
        )
        run1 = await sched.run_workflow(m1.mission_id)
        self.assertEqual(run1.status, "completed")
        self.assertEqual(agy_calls, 2)

        # Verify node_codex started AND finished while node_agy was cooling down (concurrency slot was released!)
        events_order = [label for label, _ in timeline]
        self.assertEqual(events_order[0], "start:node_agy")
        self.assertEqual(events_order[1], "start:node_codex")
        self.assertEqual(events_order[2], "done:node_codex")
        self.assertEqual(events_order[3], "start:node_agy")
        self.assertEqual(events_order[4], "done:node_agy")

        # Verify attempt_no stayed 1 (rework counter unpolluted) while both reservations were settled cleanly
        nr_agy = store.get_workflow_node_run(m1.mission_id, "node_agy", attempt_no=1)
        assert nr_agy is not None
        self.assertEqual(nr_agy.status, "completed")
        res_keys = sorted(r.scope_key for r in store.list_budget_reservations(m1.mission_id))
        self.assertEqual(res_keys, ["dag:node_agy", "dag:node_agy:rl1", "dag:node_codex"])

        # 2. Cancellation during cooldown wait must interrupt promptly (not sleep full 5.0s)
        async def _always_long_wait(msn, node, sources, cwd):
            raise RateLimitedNodeError(
                provider="antigravity",
                error_code="rate_limited_429",
                message="429 long wait",
                retry_after_s=5.0,
            )

        sched_cancel = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_policy=BudgetPolicy(max_rate_limit_retries_per_attempt=2, max_auto_wait_cooldown_s=10.0),
            node_executor=_always_long_wait,
        )
        m2, _ = sched_cancel.create_workflow_mission(
            repo_root=repo,
            title="Cancel During Wait",
            prompt="Cancel while waiting on cooldown",
            workflow=_single_node_graph(node_id="n_wait", provider="antigravity", native_model="gemini-4-neon"),
        )
        t0 = time.monotonic()

        async def _cancel_soon() -> None:
            await asyncio.sleep(0.15)
            sched_cancel.cancel(m2.mission_id)

        cancel_task = asyncio.create_task(_cancel_soon())
        run2 = await sched_cancel.run_workflow(m2.mission_id)
        await cancel_task
        elapsed = time.monotonic() - t0
        self.assertEqual(run2.status, "cancelled")
        self.assertLess(elapsed, 2.0)

        # 3. Worker restart preserves persisted cooldown (fresh scheduler sees active cooldown in SQLite)
        bm_restarted = BudgetManager(
            store,
            policy=BudgetPolicy(max_auto_wait_cooldown_s=0.05),
        )
        m3, _ = sched_cancel.create_workflow_mission(
            repo_root=repo,
            title="Restart Cooldown Check",
            prompt="Ensure cooldown survives restart",
            workflow=_single_node_graph(node_id="n_after_restart", provider="antigravity", native_model="gemini-4-neon"),
        )
        dec_restart = bm_restarted.try_reserve(
            mission_id=m3.mission_id,
            owner_generation=m3.owner_generation,
            scope_kind="dag_node",
            node_id="n_after_restart",
            attempt_no=1,
            provider="antigravity",
        )
        self.assertFalse(dec_restart.allowed)
        self.assertEqual(dec_restart.reason_code, "PROVIDER_COOLDOWN_ACTIVE")
        self.assertIsNotNone(dec_restart.cooldown_until_epoch_s)

    async def test_write_node_rate_limited_with_side_effects_never_retries_and_routes_to_paused_unknown(self) -> None:
        """T1 real-adapter check: write node receiving 429 after dirtying worktree MUST NOT retry;
        it must transition to `paused_unknown` with worktree preserved for reconciliation."""
        repo = self.root / "repo_write_429"
        _init_repo(repo)
        store = NiceStore(self.root / "state_write_429" / "nice.db")
        self.addCleanup(store.close)

        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "acp_429_after_write"),
            budget_policy=BudgetPolicy(max_rate_limit_retries_per_attempt=3, max_auto_wait_cooldown_s=10.0),
        )
        mission, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Write Node 429 Side Effect Guard",
            prompt="Edit file then hit 429",
            workflow=_single_node_graph(
                node_id="node_w",
                kind="execute",
                execution_mode="modify_code",
                provider="antigravity",
                native_model="gemini-4-hydrogen",
            ),
            gate_commands=[("ok", [sys.executable, "-c", "print('ok')"])],
        )

        res = await sched.run_workflow(mission.mission_id)
        self.assertEqual(res.status, "paused_for_human")

        nr = store.get_workflow_node_run(mission.mission_id, "node_w", attempt_no=1)
        assert nr is not None
        self.assertEqual(nr.status, "paused_unknown")
        self.assertEqual(nr.error_code, "WRITE_NODE_OUTCOME_UNKNOWN")
        self.assertTrue(nr.worktree_path and (Path(nr.worktree_path) / "partial_write.py").is_file())

        # Exactly 1 budget reservation (settled), ZERO automatic retry attempts!
        res_list = store.list_budget_reservations(mission.mission_id)
        self.assertEqual(len(res_list), 1)
        self.assertEqual(res_list[0].status, "settled")

        # Cooldown was still recorded for antigravity
        agy_snaps = store.list_provider_quota_snapshots("antigravity", limit=5)
        self.assertTrue(any(s.cooldown_until_epoch_s is not None for s in agy_snaps))

    async def test_dedicated_quota_resume_rejects_checkpoint_continue_and_supports_feature_flag_fallback(self) -> None:
        """Quota-paused nodes refuse generic `confirm_node_checkpoint(continue)` and require
        dedicated `resume_quota_paused_node` which resets to `ready` and re-runs `try_reserve`."""
        repo = self.root / "repo_q_resume"
        _init_repo(repo)
        store = NiceStore(self.root / "state_q_resume" / "nice.db")
        self.addCleanup(store.close)

        bm = BudgetManager(store, policy=BudgetPolicy(max_auto_wait_cooldown_s=0.05))
        bm.record_rate_limit_cooldown(
            "codex",
            cooldown_until_epoch_s=time.time() + 120.0,
            error_category="rateLimitExceeded",
            raw_message="Cooldown active",
        )

        executed_nodes: list[str] = []

        async def _track_exec(msn, node, sources, cwd):
            executed_nodes.append(node.node_id)
            return WorkflowNodeExecutionResult(output_text=f"DONE:{node.node_id}")

        sched = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm,
            node_executor=_track_exec,
        )
        mission, _ = sched.create_workflow_mission(
            repo_root=repo,
            title="Quota Resume Flow",
            prompt="Pause on quota then resume properly",
            workflow=_single_node_graph(node_id="node_q", provider="codex", native_model="gpt-6.2-sol"),
        )
        run_paused = await sched.run_workflow(mission.mission_id)
        self.assertEqual(run_paused.status, "paused_for_human")
        self.assertEqual(executed_nodes, [])

        m_now = store.get_mission(mission.mission_id)
        assert m_now is not None
        self.assertEqual(m_now.pause_reason, PAUSE_REASON_QUOTA_EXHAUSTED)

        # Generic `confirm_node_checkpoint(action="continue")` MUST fail closed!
        with self.assertRaises(MissionError) as cm:
            sched.confirm_node_checkpoint(
                mission.mission_id,
                "node_q",
                action="continue",
                expected_generation=m_now.owner_generation,
                expected_attempt_no=1,
            )
        self.assertEqual(cm.exception.code, "QUOTA_RESUME_ACTION_REQUIRED")

        # Dedicated `resume_quota_paused_node` resets to `ready` (NEVER `completed`) and clears cooldown when asked
        resumed = sched.resume_quota_paused_node(
            mission.mission_id,
            "node_q",
            expected_generation=m_now.owner_generation,
            expected_attempt_no=1,
            clear_cooldown=True,
        )
        self.assertEqual(resumed["node_status"], "ready")
        self.assertTrue(resumed["should_resume"])
        nr_ready = store.get_workflow_node_run(mission.mission_id, "node_q", attempt_no=1)
        assert nr_ready is not None
        self.assertEqual(nr_ready.status, "ready")

        run_done = await sched.run_workflow(mission.mission_id)
        self.assertEqual(run_done.status, "completed")
        self.assertEqual(executed_nodes, ["node_q"])

        # Bundle DTO includes read-only `budget_summary`
        bundle = _serialize_mission_bundle(store, mission.mission_id)
        self.assertIn("budget_summary", bundle)
        self.assertEqual(bundle["budget_summary"]["settled_calls"], 1)
        self.assertEqual(bundle["budget_summary"]["effective_used_calls"], 1)

        # Feature flag `BudgetPolicy(enabled=False)` falls back cleanly to v0.4.0 behavior
        bm_off = BudgetManager(
            store,
            policy=BudgetPolicy(enabled=False, max_calls_per_mission=0),
        )
        d_off = bm_off.try_reserve(
            mission_id=mission.mission_id,
            owner_generation=m_now.owner_generation,
            scope_kind="dag_node",
            node_id="node_off",
            attempt_no=1,
            provider="codex",
        )
        self.assertTrue(d_off.allowed)
        self.assertIsNone(d_off.reservation)

    async def test_codex_review_regressions_p0_1_p0_2_and_p1_1_to_p1_5_p1_8(self) -> None:
        """Direct regression coverage for Codex independent review findings:
        - P0-1: Quota resume while sibling node is running wakes active loop (never skips A and marks completed)
        - P0-2: Write node clean backoff preserves worktree (never force-deletes user edit) and routes dirty to paused_unknown
        - P1-1: Elapsed Codex cooldown requires verified explicit-allow refresh; concurrent newer cooldown preserved
        - P1-2: Pre-RPC Codex read returning `ordinaryUsageAllowed=false` blocks dispatch and refunds reservation
        - P1-3: Manual resume after settled dispatch allocates fresh persisted scope_key (no RESERVATION_ALREADY_CONSUMED)
        - P1-4: Read-only graphs do not reserve final-review slot
        - P1-5: Reactivating `refunded` reservation mints fresh lease ID invalidating stale holders
        - P1-8: Worker RPC `resume_workflow_quota_node` rejects non-boolean `clear_cooldown` string `"false"`
        """
        from nice.desktop_workflow_worker import WorkerProtocolError, WorkflowWorkerServer

        repo = self.root / "repo_codex_reg"
        _init_repo(repo)
        store = NiceStore(self.root / "state_codex_reg" / "nice.db")
        self.addCleanup(store.close)

        # ---- P0-1: Parallel A (quota paused) + B (running), resume A mid-flight -> both A and B MUST run & complete ----
        bm_p01 = BudgetManager(store, policy=BudgetPolicy(max_auto_wait_cooldown_s=0.05))
        bm_p01.record_rate_limit_cooldown(
            "codex",
            cooldown_until_epoch_s=time.time() + 180.0,
            error_category="rateLimitExceeded",
        )
        b_started = asyncio.Event()
        release_b = asyncio.Event()
        ran_nodes: list[str] = []

        async def _exec_p01(msn, node, sources, cwd):
            if node.node_id == "node_b":
                b_started.set()
                await release_b.wait()
            ran_nodes.append(node.node_id)
            return WorkflowNodeExecutionResult(output_text=f"OK:{node.node_id}")

        sched_p01 = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_manager=bm_p01,
            node_executor=_exec_p01,
        )
        par_graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "node_a",
                    "kind": "plan",
                    "title": "A",
                    "model": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "low"},
                    "instructions": "",
                    "position": {"x": 40, "y": 40},
                },
                {
                    "node_id": "node_b",
                    "kind": "plan",
                    "title": "B",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "low"},
                    "instructions": "",
                    "position": {"x": 40, "y": 160},
                },
            ],
            "edges": [],
        }
        m_p01, _ = sched_p01.create_workflow_mission(
            repo_root=repo, title="P0-1 Concurrent Resume", prompt="Run A & B", workflow=par_graph, max_concurrency=2
        )
        wf_task = asyncio.create_task(sched_p01.run_workflow(m_p01.mission_id))
        await asyncio.wait_for(b_started.wait(), timeout=5.0)
        # Wait briefly for node_a to pause on codex cooldown while node_b is still running
        for _ in range(50):
            nr_a = store.get_workflow_node_run(m_p01.mission_id, "node_a", attempt_no=1)
            if nr_a and nr_a.status == "awaiting_human":
                break
            await asyncio.sleep(0.02)
        nr_a = store.get_workflow_node_run(m_p01.mission_id, "node_a", attempt_no=1)
        assert nr_a is not None and nr_a.status == "awaiting_human"

        sched_p01.resume_quota_paused_node(
            m_p01.mission_id,
            "node_a",
            expected_generation=m_p01.owner_generation,
            expected_attempt_no=1,
            clear_cooldown=True,
        )
        release_b.set()
        run_p01 = await asyncio.wait_for(wf_task, timeout=5.0)
        self.assertEqual(run_p01.status, "completed")
        self.assertIn("node_a", ran_nodes)
        self.assertIn("node_b", ran_nodes)

        # ---- P0-2: Clean write backoff preserves worktree; user edit during backoff routes to paused_unknown ----
        wt_path_holder: list[Path] = []
        wt_ready = asyncio.Event()
        write_calls = 0

        async def _exec_p02(msn, node, sources, cwd):
            nonlocal write_calls
            write_calls += 1
            wt_path_holder.append(cwd)
            wt_ready.set()
            if write_calls == 1:
                raise RateLimitedNodeError(
                    provider="antigravity",
                    error_code="rate_limited_429",
                    message="clean 429 before any edits",
                    retry_after_s=0.45,
                    side_effect_observed=False,
                    side_effect_uncertain=False,
                )
            return WorkflowNodeExecutionResult(output_text="SHOULD_NOT_RUN_DIRTY")

        sched_p02 = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_policy=BudgetPolicy(max_rate_limit_retries_per_attempt=2, max_auto_wait_cooldown_s=5.0),
            node_executor=_exec_p02,
        )
        m_p02, _ = sched_p02.create_workflow_mission(
            repo_root=repo,
            title="P0-2 Preserve Worktree",
            prompt="Write node clean backoff then user edits",
            workflow=_single_node_graph(
                node_id="w_p02",
                kind="execute",
                execution_mode="modify_code",
                provider="antigravity",
                native_model="gemini-4-hydrogen",
            ),
            gate_commands=[("ok", [sys.executable, "-c", "print('ok')"])],
        )

        async def _inject_user_edit_during_backoff() -> None:
            await asyncio.wait_for(wt_ready.wait(), timeout=15.0)
            await asyncio.sleep(0.05)
            (wt_path_holder[0] / "user_edit.txt").write_text("KEEP_ME\n", encoding="utf-8")

        edit_task = asyncio.create_task(_inject_user_edit_during_backoff())
        run_p02 = await sched_p02.run_workflow(m_p02.mission_id)
        await edit_task
        self.assertEqual(run_p02.status, "paused_for_human")
        self.assertEqual(write_calls, 1)
        self.assertTrue((wt_path_holder[0] / "user_edit.txt").is_file())
        self.assertEqual((wt_path_holder[0] / "user_edit.txt").read_text(encoding="utf-8"), "KEEP_ME\n")
        nr_p02 = store.get_workflow_node_run(m_p02.mission_id, "w_p02", attempt_no=1)
        assert nr_p02 is not None
        self.assertEqual(nr_p02.status, "paused_unknown")

        # ---- P1-1 + P1-5: Elapsed codex cooldown requires refresh; verify_quota_refresh rejects unknown/spendControl;
        #                   reactivating refunded reservation mints fresh lease ID ----
        bm_chk = BudgetManager(store, policy=BudgetPolicy(max_calls_per_mission=5, reserve_final_review_slot=False))
        store.clear_provider_cooldown("codex")
        bm_chk.record_rate_limit_cooldown("codex", cooldown_until_epoch_s=time.time() - 2.0, error_category="rateLimitExceeded")
        dec_elapsed = bm_chk.try_reserve(
            mission_id=m_p01.mission_id,
            owner_generation=m_p01.owner_generation,
            scope_kind="dag_node",
            node_id="elapsed_cd_node",
            attempt_no=1,
            provider="codex",
        )
        self.assertFalse(dec_elapsed.allowed)
        self.assertEqual(dec_elapsed.reason_code, "PROVIDER_COOLDOWN_REQUIRES_REFRESH")
        self.assertTrue(dec_elapsed.requires_quota_refresh)

        ok_unk, why_unk, _ = bm_chk.verify_quota_refresh(
            None,
            [ProviderQuotaSnapshotRecord(id="p_unk", provider="codex", account_id="a1", limit_id="codex", ordinary_usage_allowed=None)],
        )
        self.assertFalse(ok_unk)
        self.assertEqual(why_unk, "CODEX_ORDINARY_USAGE_UNKNOWN")

        ok_sp, why_sp, _ = bm_chk.verify_quota_refresh(
            None,
            [
                ProviderQuotaSnapshotRecord(
                    id="p_sp",
                    provider="codex",
                    account_id="a1",
                    limit_id="codex",
                    ordinary_usage_allowed=True,
                    raw_sanitized_json=json.dumps({"spendControlReached": True}),
                )
            ],
        )
        self.assertFalse(ok_sp)
        self.assertEqual(why_sp, "CODEX_SPEND_CONTROL_REACHED")

        # P1-5 lease isolation on reactivated refunded reservation
        store.clear_provider_cooldown("codex")
        store.clear_provider_cooldown("antigravity")
        r_first = bm_chk.try_reserve(
            mission_id=m_p01.mission_id,
            owner_generation=m_p01.owner_generation,
            scope_kind="dag_node",
            node_id="lease_node",
            attempt_no=1,
            provider="antigravity",
        )
        assert r_first.allowed and r_first.reservation is not None
        old_lease = r_first.reservation.reservation_id
        self.assertTrue(bm_chk.refund_if_undispatched(old_lease, m_p01.owner_generation)[0])
        r_second = bm_chk.try_reserve(
            mission_id=m_p01.mission_id,
            owner_generation=m_p01.owner_generation,
            scope_kind="dag_node",
            node_id="lease_node",
            attempt_no=1,
            provider="antigravity",
        )
        assert r_second.allowed and r_second.reservation is not None
        self.assertNotEqual(old_lease, r_second.reservation.reservation_id)
        # Old holder cannot dispatch or refund the reactivated slot!
        self.assertFalse(bm_chk.mark_dispatched(old_lease, m_p01.owner_generation)[0])
        self.assertFalse(bm_chk.refund_if_undispatched(old_lease, m_p01.owner_generation)[0])

        # ---- P1-2: Pre-RPC Codex read returning ordinaryUsageAllowed=false refuses turn & refunds reservation ----
        sched_p12 = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            codex_custom_argv=_mock_argv("codex", "quota_disallowed"),
        )
        m_p12, _ = sched_p12.create_workflow_mission(
            repo_root=repo,
            title="P1-2 Pre-RPC Hard Deny",
            prompt="Deny before turn/start",
            workflow=_single_node_graph(node_id="n_p12", provider="codex", native_model="gpt-6.2-sol"),
        )
        run_p12 = await sched_p12.run_workflow(m_p12.mission_id)
        self.assertEqual(run_p12.status, "paused_for_human")
        res_p12 = store.list_budget_reservations(m_p12.mission_id)
        self.assertEqual(len(res_p12), 1)
        self.assertEqual(res_p12[0].status, "refunded")  # Never dispatched -> refunded!

        # ---- P1-3 + P1-4 + P1-8: Settled long-cooldown -> manual resume gets new scope_key; read-only 1-call budget runs;
        #                          Worker strictly rejects string `"false"` for clear_cooldown ----
        store.clear_provider_cooldown("antigravity")
        p13_calls = 0

        async def _exec_p13(msn, node, sources, cwd):
            nonlocal p13_calls
            p13_calls += 1
            if p13_calls == 1:
                raise RateLimitedNodeError(
                    provider="antigravity",
                    error_code="rate_limited_429",
                    message="long cooldown",
                    retry_after_s=120.0,
                )
            return WorkflowNodeExecutionResult(output_text="RESUMED_OK")

        sched_p13 = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_policy=BudgetPolicy(max_calls_per_mission=2, max_auto_wait_cooldown_s=1.0),
            node_executor=_exec_p13,
        )
        m_p13, _ = sched_p13.create_workflow_mission(
            repo_root=repo,
            title="P1-3 Manual Resume After Settled Dispatch",
            prompt="Read-only single node",
            workflow=_single_node_graph(node_id="n_p13", provider="antigravity", native_model="gemini-4-neon"),
        )
        r_p13_1 = await sched_p13.run_workflow(m_p13.mission_id)
        self.assertEqual(r_p13_1.status, "paused_for_human")

        # Worker strict boolean validation for `clear_cooldown` (P1-8)
        srv = WorkflowWorkerServer(unsafe_test_db=store.db_path, out_stream=io.BytesIO())
        srv._store = store
        srv._dag_scheduler = sched_p13
        srv._bound_workspace_handle = "w_test"
        with self.assertRaises(WorkerProtocolError) as cm_bool:
            srv._handle_request(
                1,
                "resume_workflow_quota_node",
                {
                    "mission_id": m_p13.mission_id,
                    "node_id": "n_p13",
                    "owner_generation": m_p13.owner_generation,
                    "attempt_no": 1,
                    "clear_cooldown": "false",
                },
            )
        self.assertEqual(cm_bool.exception.code, "INVALID_PARAMS")

        # Valid manual resume allocates fresh persisted scope_key (`dag:n_p13:rl1`) and succeeds!
        sched_p13.resume_quota_paused_node(
            m_p13.mission_id,
            "n_p13",
            expected_generation=m_p13.owner_generation,
            expected_attempt_no=1,
            clear_cooldown=True,
        )
        r_p13_2 = await sched_p13.run_workflow(m_p13.mission_id)
        self.assertEqual(r_p13_2.status, "completed")
        self.assertEqual(p13_calls, 2)
        p13_keys = sorted(r.scope_key for r in store.list_budget_reservations(m_p13.mission_id))
        self.assertEqual(p13_keys, ["dag:n_p13", "dag:n_p13:rl1"])

        # ---- P1-4: Read-only 1-call budget not blocked by final-review slot; truncated diff requires Codex ----
        bm_p14 = BudgetManager(store, policy=BudgetPolicy(max_calls_per_mission=1, reserve_final_review_slot=True))
        m_p14_ro, _ = sched_p13.create_workflow_mission(
            repo_root=repo,
            title="P1-4 Read-Only 1-Call",
            prompt="Read-only single call",
            workflow=_single_node_graph(node_id="n_ro", provider="antigravity", native_model="gemini-4-neon"),
        )
        dec_ro = bm_p14.try_reserve(
            mission_id=m_p14_ro.mission_id,
            owner_generation=m_p14_ro.owner_generation,
            scope_kind="dag_node",
            node_id="n_ro",
            attempt_no=1,
            provider="antigravity",
            has_review_obligation=False,
        )
        self.assertTrue(dec_ro.allowed)

        m_p14_trunc, _ = sched_p13.create_workflow_mission(
            repo_root=repo,
            title="P1-4 Truncated Diff Requires Codex",
            prompt="Truncated diff review",
            workflow=_single_node_graph(node_id="n_tr", provider="antigravity", native_model="gemini-4-neon"),
        )
        dec_trunc = bm_p14.try_reserve(
            mission_id=m_p14_trunc.mission_id,
            owner_generation=m_p14_trunc.owner_generation,
            scope_kind="dag_node",
            node_id="n_tr",
            attempt_no=1,
            provider="antigravity",
            is_final_review=True,
            has_review_obligation=True,
            eligible_review_providers=("antigravity",),
            diff_truncated_requires_codex=True,
        )
        self.assertFalse(dec_trunc.allowed)
        self.assertEqual(dec_trunc.reason_code, "INDEPENDENT_REVIEWER_UNAVAILABLE")

        # Empty eligible review pool on BOTH non-final reserve AND formal final review fails closed!
        dec_empty_pool = bm_p14.try_reserve(
            mission_id=m_p14_trunc.mission_id,
            owner_generation=m_p14_trunc.owner_generation,
            scope_kind="dag_node",
            node_id="n_tr_empty",
            attempt_no=1,
            provider="antigravity",
            is_final_review=False,
            has_review_obligation=True,
            eligible_review_providers=(),
            diff_truncated_requires_codex=True,
        )
        self.assertFalse(dec_empty_pool.allowed)
        self.assertEqual(dec_empty_pool.reason_code, "INDEPENDENT_REVIEWER_UNAVAILABLE")

        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="p14_codex_ok",
                provider="codex",
                account_id="acct-p14",
                limit_id="codex",
                ordinary_usage_allowed=True,
                primary_used_percent=5,
                secondary_used_percent=5,
            )
        )
        dec_final_empty_pool = bm_p14.try_reserve(
            mission_id=m_p14_trunc.mission_id,
            owner_generation=m_p14_trunc.owner_generation,
            scope_kind="candidate_review",
            candidate_id="cand_empty_pool",
            attempt_no=1,
            provider="codex",
            is_final_review=True,
            has_review_obligation=True,
            eligible_review_providers=(),
            diff_truncated_requires_codex=True,
        )
        self.assertFalse(dec_final_empty_pool.allowed)
        self.assertEqual(dec_final_empty_pool.reason_code, "INDEPENDENT_REVIEWER_UNAVAILABLE")

        # ---- Re-review P1-1: Anonymous refresh (`account_id=""`) is NEVER accepted as VERIFIED_AVAILABLE;
        #                      stale-generation manual resume does NOT clear provider cooldown;
        #                      valid manual resume clears ONLY the paused node's account/limit cooldown! ----
        ok_anon, why_anon, _ = bm_chk.verify_quota_refresh(
            None,
            [
                ProviderQuotaSnapshotRecord(
                    id="p_anon",
                    provider="codex",
                    account_id="",
                    limit_id="codex",
                    ordinary_usage_allowed=True,
                )
            ],
        )
        self.assertFalse(ok_anon)
        self.assertEqual(why_anon, "QUOTA_ACCOUNT_ID_MISSING")

        # Stale-generation resume_quota_paused_node(..., clear_cooldown=True) must roll back cooldown clear!
        store.clear_provider_cooldown("codex")
        bm_chk.record_rate_limit_cooldown("codex", cooldown_until_epoch_s=time.time() + 180.0, error_category="429")
        with self.assertRaises(MissionError) as cm_stale_cd:
            sched_p12.resume_quota_paused_node(
                m_p12.mission_id,
                "n_p12",
                expected_generation=m_p12.owner_generation + 99,
                expected_attempt_no=1,
                clear_cooldown=True,
            )
        self.assertEqual(cm_stale_cd.exception.code, "STALE_MISSION_GENERATION")
        cd_ids_still, _ = store.list_active_provider_cooldown_ids("codex")
        self.assertTrue(len(cd_ids_still) >= 1)
        store.clear_provider_cooldown("codex")

        # Cross-account / cross-limit isolation on manual `clear_cooldown=True`!
        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="cd_acct_a",
                provider="codex",
                account_id="acct-A",
                limit_id="codex",
                cooldown_until_epoch_s=time.time() + 300.0,
            )
        )
        store.record_provider_quota_snapshot(
            ProviderQuotaSnapshotRecord(
                id="cd_acct_b",
                provider="codex",
                account_id="acct-B",
                limit_id="codex-other",
                cooldown_until_epoch_s=time.time() + 300.0,
            )
        )
        m_scope, _ = sched_p13.create_workflow_mission(
            repo_root=repo,
            title="Scoped Manual Cooldown Clear",
            prompt="Clear only acct-A cooldown",
            workflow=_single_node_graph(node_id="n_scope", provider="codex", native_model="gpt-6.2-sol"),
        )
        store.update_workflow_node_run(
            m_scope.mission_id,
            "n_scope",
            attempt_no=1,
            status="awaiting_human",
            error_code=PAUSE_REASON_QUOTA_EXHAUSTED,
            conflict_info_json={
                "provider": "codex",
                "account_id": "acct-A",
                "limit_id": "codex",
                "cooldown_snapshot_ids": ["cd_acct_a"],
            },
        )
        sched_p13.resume_quota_paused_node(
            m_scope.mission_id,
            "n_scope",
            expected_generation=m_scope.owner_generation,
            expected_attempt_no=1,
            clear_cooldown=True,
        )
        rem_a, _ = store.list_active_provider_cooldown_ids("codex", account_id="acct-A", limit_id="codex")
        rem_b, _ = store.list_active_provider_cooldown_ids("codex", account_id="acct-B", limit_id="codex-other")
        self.assertEqual(rem_a, [])
        self.assertEqual(rem_b, ["cd_acct_b"])
        store.clear_provider_cooldown("codex")

        # ---- Re-review P1-3: BudgetPolicy(enabled=False) STILL enforces max_rate_limit_retries_per_attempt
        #                      with 0 reservations, AND cooldown-refresh failure preserves both retry counters ----
        store.clear_provider_cooldown("antigravity")
        unbudgeted_calls = 0

        async def _exec_always_429(msn, node, sources, cwd):
            nonlocal unbudgeted_calls
            unbudgeted_calls += 1
            raise RateLimitedNodeError(
                provider="antigravity",
                error_code="rate_limited_429",
                message="persistent 429",
                retry_after_s=0.02,
            )

        sched_unbudgeted = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            budget_policy=BudgetPolicy(
                enabled=False,
                max_rate_limit_retries_per_attempt=1,
                max_auto_wait_cooldown_s=5.0,
            ),
            node_executor=_exec_always_429,
        )
        m_unb, _ = sched_unbudgeted.create_workflow_mission(
            repo_root=repo,
            title="Unbudgeted Retry Cap",
            prompt="Ensure retry cap works with enabled=False and 0 reservations",
            workflow=_single_node_graph(node_id="n_unb", provider="antigravity", native_model="gemini-4-neon"),
        )
        run_unb = await sched_unbudgeted.run_workflow(m_unb.mission_id)
        self.assertEqual(run_unb.status, "paused_for_human")
        self.assertEqual(unbudgeted_calls, 2)  # 1 initial + 1 retry max!
        self.assertEqual(len(store.list_budget_reservations(m_unb.mission_id)), 0)

        # Cooldown expiry -> Codex refresh failure must preserve `manual_resume_count` & `auto_rate_limit_retries`
        # AND on a fresh DB where account identity is genuinely unknown (`account_id == ""`), a concurrent cooldown
        # from ANOTHER account on the SAME `limit_id="codex"` must NEVER be swept into `cooldown_snapshot_ids`
        # or cleared by manual resume!
        fresh_store = NiceStore(self.root / "unknown_acct_refresh_fail.db")
        try:
            async def _fail_refresh(_prov: str, _cwd: Path) -> list[ProviderQuotaSnapshotRecord]:
                # Concurrent cooldown recorded by ANOTHER account (`acct-other`) on the SAME `limit_id="codex"` during refresh!
                fresh_store.record_provider_quota_snapshot(
                    ProviderQuotaSnapshotRecord(
                        id="cd_other_acct_same_limit",
                        provider="codex",
                        account_id="acct-other",
                        limit_id="codex",
                        cooldown_until_epoch_s=time.time() + 600.0,
                    )
                )
                return [
                    ProviderQuotaSnapshotRecord(
                        id="ref_deny",
                        provider="codex",
                        account_id="acct-ref",
                        limit_id="codex",
                        ordinary_usage_allowed=False,
                    )
                ]

            async def _exec_codex_rl(msn, node, sources, cwd):
                raise RateLimitedNodeError(
                    provider="codex",
                    error_code="rateLimitExceeded",
                    message="short rl then refresh fails",
                    retry_after_s=0.02,
                )

            sched_ref_fail = WorkflowDagScheduler(
                store=fresh_store,
                gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
                require_sandboxed_gates=False,
                budget_policy=BudgetPolicy(enabled=False, max_rate_limit_retries_per_attempt=2, max_auto_wait_cooldown_s=5.0),
                node_executor=_exec_codex_rl,
                quota_refresher=_fail_refresh,
            )
            m_rf, _ = sched_ref_fail.create_workflow_mission(
                repo_root=repo,
                title="Refresh Fail Preserves Counters",
                prompt="Verify conflict_info merge and unknown-account cooldown isolation on refresh failure",
                workflow=_single_node_graph(node_id="n_rf", provider="codex", native_model="gpt-6.2-sol"),
            )
            fresh_store.update_workflow_node_run(
                m_rf.mission_id,
                "n_rf",
                attempt_no=1,
                conflict_info_json={"manual_resume_count": 2},
            )
            run_rf = await sched_ref_fail.run_workflow(m_rf.mission_id)
            self.assertEqual(run_rf.status, "paused_for_human")
            nr_rf = fresh_store.get_workflow_node_run(m_rf.mission_id, "n_rf", attempt_no=1)
            assert nr_rf is not None
            rf_ci = json.loads(nr_rf.conflict_info_json or "{}")
            self.assertEqual(rf_ci.get("manual_resume_count"), 2)
            self.assertEqual(rf_ci.get("auto_rate_limit_retries"), 1)
            self.assertEqual(rf_ci.get("account_id"), "")
            self.assertNotIn("cd_other_acct_same_limit", rf_ci.get("cooldown_snapshot_ids") or [])

            # Manual resume with `clear_cooldown=True` must NOT clear `cd_other_acct_same_limit` belonging to `acct-other`!
            sched_ref_fail.resume_quota_paused_node(
                m_rf.mission_id,
                "n_rf",
                expected_generation=m_rf.owner_generation,
                expected_attempt_no=1,
                clear_cooldown=True,
            )
            other_cd_after, _ = fresh_store.list_active_provider_cooldown_ids(
                "codex", account_id="acct-other", limit_id="codex"
            )
            self.assertIn("cd_other_acct_same_limit", other_cd_after)
        finally:
            fresh_store.close()

        # ---- Re-review P0-1 / #6: Confirming an `awaiting_human` checkpoint while loop is STILL active
        #                           succeeds immediately (no MISSION_ALREADY_RUNNING) and unlocks downstream! ----
        release_sib = asyncio.Event()
        sib_started = asyncio.Event()
        cp_ran: list[str] = []

        async def _exec_cp_live(msn, node, sources, cwd):
            cp_ran.append(node.node_id)
            if node.node_id == "n_sib":
                sib_started.set()
                await release_sib.wait()
                return WorkflowNodeExecutionResult(output_text="SIB_DONE")
            if node.node_id == "n_cp":
                return WorkflowNodeExecutionResult(output_text="Need human sign-off", review_verdict="needs_human")
            return WorkflowNodeExecutionResult(output_text=f"{node.node_id}_DONE")

        cp_live_graph = {
            "format_version": 2,
            "nodes": [
                {
                    "node_id": "n_cp",
                    "kind": "review",
                    "title": "Review CP",
                    "review_target": "plan",
                    "pause_after_complete": True,
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "medium"},
                    "position": {"x": 100, "y": 100},
                },
                {
                    "node_id": "n_down",
                    "kind": "summarize",
                    "title": "Downstream",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "medium"},
                    "position": {"x": 360, "y": 100},
                },
                {
                    "node_id": "n_sib",
                    "kind": "summarize",
                    "title": "Sibling Active",
                    "model": {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "medium"},
                    "position": {"x": 100, "y": 260},
                },
            ],
            "edges": [{"edge_id": "e_cp_down", "source_node_id": "n_cp", "target_node_id": "n_down"}],
        }
        sched_cp = WorkflowDagScheduler(
            store=store,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            node_executor=_exec_cp_live,
        )
        m_cp, _ = sched_cp.create_workflow_mission(
            repo_root=repo,
            title="Live Loop Checkpoint Confirm",
            prompt="Confirm awaiting_human while sibling keeps loop active",
            workflow=cp_live_graph,
            max_concurrency=2,
        )
        cp_task = asyncio.create_task(sched_cp.run_workflow(m_cp.mission_id))
        await asyncio.wait_for(sib_started.wait(), timeout=5.0)
        for _ in range(200):
            nr_cp = store.get_workflow_node_run(m_cp.mission_id, "n_cp", attempt_no=1)
            if nr_cp is not None and nr_cp.status == "awaiting_human":
                break
            await asyncio.sleep(0.01)
        self.assertTrue(sched_cp.is_mission_loop_active(m_cp.mission_id))

        # Verify Worker `confirm_workflow_checkpoint` RPC also succeeds (NO `MISSION_ALREADY_RUNNING`) while loop is active!
        srv_cp = WorkflowWorkerServer(unsafe_test_db=store.db_path, out_stream=io.BytesIO())
        srv_cp._store = store
        srv_cp._dag_scheduler = sched_cp
        srv_cp._bound_workspace_handle = "w_cp_live"
        srv_cp._mission_tasks[m_cp.mission_id] = cp_task
        cp_rpc_res = srv_cp._handle_request(
            99,
            "confirm_workflow_checkpoint",
            {
                "mission_id": m_cp.mission_id,
                "node_id": "n_cp",
                "action": "continue",
                "owner_generation": m_cp.owner_generation,
                "attempt_no": 1,
            },
        )
        self.assertTrue(cp_rpc_res["checkpoint"]["woke_active_loop"])
        release_sib.set()
        run_cp = await asyncio.wait_for(cp_task, timeout=5.0)
        self.assertEqual(run_cp.status, "completed")
        self.assertIn("n_down", cp_ran)


if __name__ == "__main__":
    unittest.main()
