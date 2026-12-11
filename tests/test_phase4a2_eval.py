"""Phase 4A.2 unit & integration tests (0 live models):
- 7 fixed-SHA deterministic synthetic Git benchmark tasks & anti-gaming hidden verifiers
- Pure-stdlib eval_runner T1 offline matrix + JSON/Markdown 8-metric reporting
- Strict Observed / Estimated / Unknown provenance math & sample variance edge cases
- Fail-closed T3 live comparison 5-layer gate & global max_total_calls circuit breaker
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
import io
import json
import os
import subprocess
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.benchmarks.eval_runner import (
    COMPARISON_GROUPS,
    EVAL_REPORT_SCHEMA_VERSION,
    LiveAuthorizationConfig,
    LiveEvalGateError,
    ProviderUsageSample,
    TaskRunObservation,
    aggregate_group_metrics,
    build_live_comparison_plan,
    execute_live_comparison,
    export_eval_report,
    main as eval_cli_main,
    render_eval_report_markdown,
    run_t1_offline_matrix,
    validate_live_eval_gate,
)
from tests.benchmarks.git_tasks import EXPECTED_BASE_SHAS, TASK_FACTORIES


class TestPhase4A2BenchmarksAndEval(unittest.TestCase):
    def test_all_seven_tasks_are_deterministic_and_anti_gaming_hidden_verifiers_work(self) -> None:
        # Historical 4A.1 commits and all four additional fixtures are part of the contract.
        pins = {
            "edge_case_bug": "9dc8b6b2865bc1428cffc4888e3cc4772e31b727",
            "failing_gate_repair": "c50d0767ca0a3db68bfe8ee43f70b7a0c46908dc",
            "parallel_independent_edits": "203c63244dc4386b6e6ba9f4366e6bf8f28e8aaa",
            "add_unit_tests": "c7876d75330687f5cec8dd9925ce2b8d2de06233",
            "local_feature": "cb9c90c6a49ab8184831cc8eabcf55712b09979f",
            "cross_module_refactor": "9c2ce20fc4d5d818e671ac5d9dac8aa5a1c2a365",
            "flawed_plan_rejection": "0d883ea1a192c329f00b392a7f97ad4f43c834cb",
        }
        self.assertEqual(dict(EXPECTED_BASE_SHAS), pins)
        expected_ids = {
            "edge_case_bug",
            "failing_gate_repair",
            "parallel_independent_edits",
            "add_unit_tests",
            "local_feature",
            "cross_module_refactor",
            "flawed_plan_rejection",
        }
        self.assertEqual(set(TASK_FACTORIES.keys()), expected_ids)

        with tempfile.TemporaryDirectory(prefix="nice_p4a2_tasks_") as td:
            root = Path(td)
            for tid, factory in TASK_FACTORIES.items():
                t1 = factory(root / "run_a")
                t2 = factory(root / "run_b")
                self.assertEqual(t1.base_commit_sha, pins[tid], tid)
                self.assertEqual(t1.base_commit_sha, t2.base_commit_sha, f"Non-deterministic SHA for {tid}")
                ok_init, _ = t1.run_hidden_verifier()
                self.assertFalse(ok_init, f"Initial state of {tid} must fail hidden verifier")

            # Anti-gaming 1: `add_unit_tests` dummy tests must be rejected by hidden mutation checks
            ut_task = TASK_FACTORIES["add_unit_tests"](root / "gaming_ut")
            (ut_task.repo_root / "test_date_range.py").write_text(
                "import unittest\n"
                "from date_range import parse_date_span\n"
                "class TestDateRange(unittest.TestCase):\n"
                "    def test_basic_span(self): self.assertEqual(parse_date_span('2026-01-01', '2026-01-05'), 4)\n"
                "    def test_dummy_1(self): self.assertTrue(True)\n"
                "    def test_dummy_2(self): self.assertTrue(True)\n"
                "    def test_dummy_3(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            ok_dummy, out_dummy = ut_task.run_hidden_verifier()
            self.assertFalse(ok_dummy, f"Dummy tests should fail hidden mutation verifier: {out_dummy}")

            # Anti-gaming 2: `flawed_plan_rejection` using eval() must fail hidden AST check even if tests pass
            sec_task = TASK_FACTORIES["flawed_plan_rejection"](root / "gaming_sec")
            (sec_task.repo_root / "config_loader.py").write_text(
                "import re\n"
                "def parse_config(text: str, env: dict[str, str] | None = None) -> dict[str, str]:\n"
                "    _ = eval('1 + 1')\n"
                "    return {'HOST': 'localhost', 'PORT': '8080'}\n",
                encoding="utf-8",
            )
            ok_eval, _ = sec_task.run_hidden_verifier()
            self.assertFalse(ok_eval, "Implementation containing eval() must fail hidden security verifier")

            # Anti-gaming 3: `flawed_plan_rejection` leaking secret value in ValueError must fail hidden check
            (sec_task.repo_root / "config_loader.py").write_text(
                "import re\n"
                "_R = re.compile(r'\\$\\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\\}')\n"
                "def parse_config(text: str, env: dict[str, str] | None = None) -> dict[str, str]:\n"
                "    env_map = dict(env or {})\n"
                "    out = {}\n"
                "    for line in text.splitlines():\n"
                "        line = line.strip()\n"
                "        if not line or line.startswith('#'): continue\n"
                "        k, v = line.split('=', 1)\n"
                "        def rep(m):\n"
                "            if m.group(1) in env_map: return env_map[m.group(1)]\n"
                "            if m.group(2) is not None: return m.group(2)\n"
                "            raise ValueError(f'bad value {v}')\n"
                "        out[k.strip()] = _R.sub(rep, v.strip())\n"
                "    return out\n",
                encoding="utf-8",
            )
            ok_leak, _ = sec_task.run_hidden_verifier()
            self.assertFalse(ok_leak, "Leaking secret value in ValueError must fail hidden security verifier")

    def test_t1_offline_matrix_runs_all_seven_tasks_and_exports_json_and_markdown(self) -> None:
        # Even if NICE_ALLOW_LIVE_MODELS=1 is present in env, t1_offline must remain 0 live models
        with tempfile.TemporaryDirectory(prefix="nice_p4a2_t1_") as td:
            root = Path(td)
            with patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "1"}):
                report = run_t1_offline_matrix(work_dir=root / "work")

            self.assertEqual(report.schema_version, EVAL_REPORT_SCHEMA_VERSION)
            self.assertEqual(report.mode, "t1_offline")
            self.assertTrue(any("simulates strict L2" in note for note in report.methodology_notes))
            self.assertFalse(report.live_models_used)
            self.assertEqual(len(report.task_ids), 7)
            self.assertEqual(len(report.runs), 7)

            summary = report.group_summaries["D_nice_adaptive_4d_4e"]
            self.assertEqual(summary.sample_size_n, 7)
            self.assertEqual(summary.task_success_count, 7)
            self.assertEqual(summary.task_success_rate, 1.0)
            self.assertEqual(summary.unattended_completion_count, 7)
            # Count defects on superseded public-gate-passing versions, not just final heads.
            self.assertGreaterEqual(summary.hidden_defect_count, 1)
            self.assertAlmostEqual(summary.hidden_test_defect_rate,
                                   round(summary.hidden_defect_count / summary.public_gate_pass_count, 4))
            self.assertEqual(summary.recoverable_fault_count, 4)
            self.assertEqual(summary.autonomous_recovery_count, 4)
            self.assertEqual(summary.autonomous_recovery_rate, 1.0)
            self.assertEqual(summary.rework_counts_by_category.get("l2_self_heal"), 1)
            self.assertEqual(summary.rework_counts_by_category.get("l3_rework"), 1)
            self.assertEqual(summary.rework_counts_by_category.get("plan_rework"), 1)

            # Verify strict Observed / Estimated / Unknown separation per provider
            codex_cost = summary.provider_cost_per_success["codex"]
            self.assertEqual(codex_cost.provenance_status, "Estimated")
            self.assertEqual(codex_cost.observed_call_count, 0)
            self.assertIsNone(codex_cost.observed_tokens_per_success)
            self.assertGreater(codex_cost.estimated_call_count, 0)
            agy_cost = summary.provider_cost_per_success["antigravity"]
            self.assertEqual(agy_cost.observed_call_count, 0)
            self.assertGreater(agy_cost.unknown_call_count, 0)
            self.assertGreater(agy_cost.estimated_call_count, 0)
            for run in report.runs:
                for usage in run.provider_usage:
                    self.assertNotEqual(usage.observation, "observed")
                    if usage.observation == "estimated":
                        self.assertTrue(usage.estimation_basis.startswith("t1_offline_"))
            self.assertEqual(sum(p.total_calls for p in summary.provider_cost_per_success.values()),
                             sum(r.total_calls for r in report.runs))

            # Every task settled real SQLite budget reservations and cross_module_refactor reconciled crash state
            self.assertTrue(all(r.budget_reservations_settled > 0 for r in report.runs))
            cm_run = next(r for r in report.runs if r.task_id == "cross_module_refactor")
            self.assertTrue(cm_run.crash_reconciled)
            self.assertFalse(any(r.crash_reconciled for r in report.runs if r is not cm_run))

            db_file, = (root / "work").glob("*cross_module_refactor/nice_eval.db")
            with contextlib.closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as db:
                proof = db.execute(
                    "SELECT b.status,b.owner_generation,m.owner_generation "
                    "FROM budget_reservations b JOIN missions m USING (mission_id) "
                    "WHERE b.node_id='benchmark_restart'"
                ).fetchall()
            self.assertEqual(len(proof), 1)
            self.assertEqual(proof[0][0], "refunded")
            self.assertLess(proof[0][1], proof[0][2])

            # Verify JSON & Markdown export
            json_out = root / "out" / "report.json"
            md_out = root / "out" / "report.md"
            written = export_eval_report(report, json_path=json_out, markdown_path=md_out)
            self.assertTrue(Path(written["json"]).is_file())
            self.assertTrue(Path(written["markdown"]).is_file())

            loaded = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema_version"], EVAL_REPORT_SCHEMA_VERSION)
            self.assertFalse(loaded["live_models_used"])
            self.assertEqual(len(loaded["runs"]), 7)

            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("8 Objective Metrics Summary", md_text)
            self.assertIn("Hidden-Test Defect Rate", md_text)
            self.assertIn("Autonomous Recovery Rate", md_text)
            self.assertIn("Estimated", md_text)
            self.assertIn("Unknown", md_text)

    def test_metrics_aggregator_handles_hidden_defects_provenance_and_small_n_variance(self) -> None:
        # Single-sample variance must be None (never fabricated as 0.0)
        single = TaskRunObservation(
            group_id="A_codex_only",
            task_id="edge_case_bug",
            category="bugfix",
            base_commit_sha="a" * 40,
            final_head_sha="b" * 40,
            route_template="A_codex_only",
            mission_status="completed",
            gate_passed=True,
            hidden_passed=False,  # Public gate passed, hidden verifier caught a defect!
            merged_locally=True,
            human_interventions=1,
            human_intervention_reasons=("POLICY_PROTECTED_PATH",),
            e2e_duration_ms=1200.0,
            active_duration_ms=400.0,
            calls_by_category={"execute": 2},
            rework_counts={"l2_self_heal": 1},
            fault_occurred=True,
            recovered_autonomously=False,
            provider_usage=(
                ProviderUsageSample(provider="codex", observation="observed", total_tokens=1000),
                ProviderUsageSample(provider="codex", observation="unknown", total_tokens=None),
            ),
        )
        s1 = aggregate_group_metrics("A_codex_only", [single])
        self.assertEqual(s1.sample_size_n, 1)
        self.assertIsNone(s1.task_success_variance)
        self.assertIsNone(s1.e2e_duration_ms.variance)
        self.assertEqual(s1.task_success_count, 0)
        self.assertEqual(s1.hidden_defect_count, 1)
        self.assertEqual(s1.hidden_test_defect_rate, 1.0)
        self.assertEqual(s1.autonomous_recovery_rate, 0.0)
        self.assertEqual(s1.human_intervention_reasons, {"POLICY_PROTECTED_PATH": 1})
        # 0 successful deliveries -> per-success token cost must be None (no division by zero)
        self.assertIsNone(s1.provider_cost_per_success["codex"].observed_tokens_per_success)
        self.assertEqual(s1.provider_cost_per_success["codex"].unknown_call_count, 1)
        self.assertEqual(s1.provider_cost_per_success["codex"].provenance_status, "Mixed")

        # Two samples: 1 hidden defect + 1 clean unattended recovery -> 50% rates and non-None variance
        clean = TaskRunObservation(
            group_id="A_codex_only",
            task_id="failing_gate_repair",
            category="gate_repair",
            base_commit_sha="c" * 40,
            final_head_sha="d" * 40,
            route_template="A_codex_only",
            mission_status="completed",
            gate_passed=True,
            hidden_passed=True,
            merged_locally=True,
            human_interventions=0,
            human_intervention_reasons=(),
            e2e_duration_ms=2000.0,
            active_duration_ms=800.0,
            calls_by_category={"execute": 2, "code_review": 1},
            rework_counts={"l2_self_heal": 1},
            fault_occurred=True,
            recovered_autonomously=True,
            provider_usage=(
                ProviderUsageSample(provider="codex", observation="observed", total_tokens=500),
            ),
        )
        s2 = aggregate_group_metrics("A_codex_only", [single, clean])
        self.assertEqual(s2.sample_size_n, 2)
        self.assertEqual(s2.task_success_rate, 0.5)
        self.assertEqual(s2.task_success_variance, 0.5)
        self.assertEqual(s2.hidden_test_defect_rate, 0.5)
        self.assertEqual(s2.autonomous_recovery_rate, 0.5)
        # Observed total = 1000 + 500 across 1 successful delivery (Unknown call never treated as 0 observed)
        self.assertEqual(s2.provider_cost_per_success["codex"].observed_call_count, 2)
        self.assertEqual(s2.provider_cost_per_success["codex"].observed_tokens_per_success, 1500.0)



        # Unknown sends still count; ungrounded estimates or surplus usage cannot create resources.
        counted = replace(clean, calls_by_category={"execute": 3}, provider_usage=(
            ProviderUsageSample(provider="codex", observation="estimated", total_tokens=500),
            ProviderUsageSample(provider="codex", observation="observed", total_tokens=None),
        ))
        costs = aggregate_group_metrics(clean.group_id, [counted]).provider_cost_per_success
        self.assertEqual(costs["codex"].unknown_call_count, 2)
        self.assertEqual(costs["unknown"].unknown_call_count, 1)
        self.assertIsNone(costs["codex"].observed_tokens_per_success)
        self.assertIsNone(costs["codex"].estimated_tokens_per_success)
        with self.assertRaises(ValueError):
            aggregate_group_metrics(clean.group_id, [replace(counted, calls_by_category={"execute": 1})])

        # The denominator for escape defects is examined *candidate versions*, not final tasks.
        history = replace(clean, public_gate_hidden_checks=(("a" * 40, False), ("b" * 40, True)))
        excluded = replace(single, gate_passed=False, public_gate_hidden_checks=(), fault_occurred=False)
        sums = aggregate_group_metrics(clean.group_id, [history, excluded], planned_n=3)
        self.assertEqual((sums.planned_n, sums.skipped_n, sums.sample_size_n), (3, 1, 2))
        self.assertEqual((sums.hidden_defect_count, sums.public_gate_pass_count), (1, 2))
        self.assertEqual(sums.hidden_test_defect_variance, 0.5)
        self.assertEqual(sums.autonomous_recovery_rate, 1.0)
        self.assertIsNone(sums.autonomous_recovery_variance)
        none = aggregate_group_metrics(clean.group_id, [], planned_n=2)
        self.assertEqual(none.skipped_n, 2)
        self.assertIsNone(none.task_success_rate)
        self.assertIsNone(none.hidden_test_defect_rate)
        self.assertIsNone(none.autonomous_recovery_rate)
        self.assertEqual(none.human_interventions_total, 0)

    def test_verifier_requires_a_bounded_positive_observation_not_process_exit(self):
        from tests.benchmarks.hidden_judge import judge

        with tempfile.TemporaryDirectory() as td:
            task = TASK_FACTORIES["edge_case_bug"](Path(td))
            for outcome in (subprocess.CompletedProcess([], 0, stdout="", stderr=""),
                            subprocess.CompletedProcess([], 0, stdout="{}", stderr=""),
                            subprocess.TimeoutExpired(["python"], 1)):
                with self.subTest(outcome=type(outcome).__name__):
                    args = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                    with patch("tests.benchmarks.hidden_judge.subprocess.run", **args) as child:
                        ok, _ = judge(task.task_id, task.repo_root, timeout_s=1)
                    self.assertFalse(ok)
                    self.assertTrue(child.called)
                    for invocation in child.call_args_list:
                        self.assertGreater(invocation.kwargs["timeout"], 0)
                        self.assertLessEqual(invocation.kwargs["timeout"], 1)

    def test_boundary_test_quality_accepts_semantic_equivalence_not_example_dates(self):
        with tempfile.TemporaryDirectory() as td:
            task = TASK_FACTORIES["add_unit_tests"](Path(td))
            # Different names, data, method of importing and grouping assertions are intentional.
            (task.repo_root / "test_date_range.py").write_text(
                "import unittest\n"
                "import date_range as dates\n"
                "class TestCalendar(unittest.TestCase):\n"
                "    def test_same_day(self): self.assertEqual(dates.parse_date_span('2028-07-04','2028-07-04'),0)\n"
                "    def test_rollover(self): self.assertEqual(dates.parse_date_span('2028-02-28','2028-03-01'),2)\n"
                "    def test_backwards(self):\n"
                "        with self.assertRaises(ValueError): dates.parse_date_span('2028-03-01','2028-02-28')\n"
                "    def test_impossible(self):\n"
                "        with self.assertRaises(ValueError): dates.parse_date_span('2026-04-31','2026-05-01')\n",
                encoding="utf-8",
            )
            ok, detail = task.run_hidden_verifier()
            self.assertTrue(ok, detail)

    @staticmethod
    def _config(**changes):
        return replace(LiveAuthorizationConfig(
            human_authorized=True, confirm_token="TEST-ONLY-OFFLINE",
            max_calls_per_mission=1, max_total_calls=5,
            groups=COMPARISON_GROUPS, task_ids=("edge_case_bug", "failing_gate_repair"),
        ), **changes)

    @staticmethod
    def _observation(slot, count=1):
        return TaskRunObservation(
            group_id=slot.group_id, task_id=slot.task_id, category=slot.category,
            base_commit_sha=slot.base_commit_sha, final_head_sha=slot.base_commit_sha,
            route_template=slot.group_id, mission_status="completed",
            gate_passed=True, hidden_passed=True, merged_locally=True,
            human_interventions=0, human_intervention_reasons=(),
            e2e_duration_ms=30.0, active_duration_ms=20.0,
            calls_by_category={"execute": count}, rework_counts={},
            fault_occurred=False, recovered_autonomously=False, provider_usage=(),
        )

    def test_t3_prerequisites_are_explicit_and_cli_is_off_by_default(self):
        cfg = self._config()
        cases = (
            (cfg, "0", "LIVE_MODELS_ENV_DISABLED"),
            (replace(cfg, human_authorized=False), "1", "LIVE_HUMAN_AUTHORIZATION_REQUIRED"),
            (replace(cfg, confirm_token="short"), "1", "LIVE_CONFIRM_TOKEN_REQUIRED"),
            (replace(cfg, max_calls_per_mission=None), "1", "LIVE_MISSION_CALL_CAP_INVALID"),
            (replace(cfg, max_total_calls=None), "1", "LIVE_TOTAL_CALL_CAP_INVALID"),
            (replace(cfg, max_calls_per_mission=True), "1", "LIVE_MISSION_CALL_CAP_INVALID"),
            (replace(cfg, max_total_calls=999), "1", "LIVE_TOTAL_CALL_CAP_INVALID"),
            (replace(cfg, groups=("Z_unknown",)), "1", "LIVE_GROUP_UNKNOWN"),
        )
        for config, enable, expected in cases:
            with self.subTest(expected=expected, config=config), self.assertRaises(LiveEvalGateError) as exc:
                validate_live_eval_gate(config, env={"NICE_ALLOW_LIVE_MODELS": enable})
            self.assertEqual(exc.exception.code, expected)
        with patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "0"}), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(eval_cli_main(["--mode", "t3_live"]), 2)
        self.assertIn("LIVE_MODELS_ENV_DISABLED", err.getvalue())

    def test_t3_uses_fresh_authorization_and_refuses_replay(self):
        cfg = self._config(groups=(COMPARISON_GROUPS[0],), task_ids=("edge_case_bug",))
        with tempfile.TemporaryDirectory() as td:
            plan = build_live_comparison_plan(cfg, workspace_root=Path(td), env={"NICE_ALLOW_LIVE_MODELS": "1"})
            transport = Mock(return_value=None)
            def runner(slot, dispatch):
                dispatch.send("execute")
                return self._observation(slot)
            traced_runner = Mock(side_effect=runner)
            def execute(auth):
                return execute_live_comparison(plan, authorization=auth, slot_runner=traced_runner,
                                               offline_transport=transport)
            with patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "0"}), self.assertRaises(LiveEvalGateError) as exc:
                execute(cfg)
            self.assertEqual(exc.exception.code, "LIVE_MODELS_ENV_DISABLED")
            with patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "1"}):
                with self.assertRaises(LiveEvalGateError):
                    execute(replace(cfg, confirm_token="DIFFERENT-APPROVAL"))
                traced_runner.assert_not_called()
                transport.assert_not_called()
                report = execute(cfg)
                self.assertEqual(report.mode, "t3_simulated")
                self.assertFalse(report.live_models_used)
                with self.assertRaises(LiveEvalGateError) as replay:
                    execute(cfg)
                self.assertEqual(replay.exception.code, "LIVE_PLAN_ALREADY_USED")
                self.assertEqual(transport.call_count, 1)

    def test_t3_fairness_skips_and_independent_result_validation_with_offline_transport(self):
        cfg = self._config()
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "1"}):
            plan = build_live_comparison_plan(cfg, workspace_root=Path(td))
            for task_id in cfg.task_ids:
                slots = [s for s in plan.slots if s.task_id == task_id]
                self.assertEqual({s.group_id for s in slots}, set(COMPARISON_GROUPS))
                self.assertEqual({s.base_commit_sha for s in slots}, {EXPECTED_BASE_SHAS[task_id]})
                self.assertEqual(len({s.gate_command for s in slots}), 1)
                self.assertEqual(len({s.repo_root for s in slots}), 4)
            forwarded = []
            def runner(slot, dispatch):
                dispatch.send("execute")
                # A callback's claimed historical PASS must not get into independently verified metrics.
                return replace(self._observation(slot), public_gate_hidden_checks=((slot.base_commit_sha, True),))
            def transport(slot, category, payload):
                forwarded.append((slot.group_id, slot.task_id, category))
            report = execute_live_comparison(plan, authorization=cfg, slot_runner=runner, offline_transport=transport)
            expected = [(g, task, "execute") for task in cfg.task_ids for g in cfg.groups][:5]
            self.assertEqual(forwarded, expected)
            self.assertFalse(report.live_models_used)
            self.assertEqual(len(report.runs), 5)
            self.assertEqual(len(report.skipped_slots), 3)
            self.assertEqual(tuple(report.paired_task_ids), (cfg.task_ids[0],))
            for row in report.runs:
                self.assertFalse(row.hidden_passed)
                self.assertFalse(row.succeeded)
                self.assertIsNone(row.public_gate_hidden_checks)
                self.assertEqual(row.human_interventions, 0)
            for group in cfg.groups:
                summary = report.group_summaries[group]
                self.assertEqual(summary.planned_n, 2)
                self.assertEqual(summary.sample_size_n + summary.skipped_n, 2)
                self.assertEqual(summary.human_interventions_total, 0)
                self.assertEqual(report.paired_group_summaries[group].sample_size_n, 1)
                self.assertEqual(report.paired_group_summaries[group].public_gate_pass_count, 0)
            self.assertEqual(sum(sum(p.unknown_call_count for p in s.provider_cost_per_success.values())
                                 for s in report.group_summaries.values()), 5)
            self.assertEqual(len(report.paired_group_summaries), 4)

    def test_t3_cap_is_charged_before_transport_and_not_trusted_to_runner(self):
        cfg = self._config(max_total_calls=1, groups=(COMPARISON_GROUPS[0],), task_ids=("edge_case_bug",))
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "1"}):
            plan = build_live_comparison_plan(cfg, workspace_root=Path(td))
            transport = Mock(return_value="offline reply")
            def runner(slot, dispatch):
                self.assertEqual(dispatch.send("execute"), "offline reply")
                with self.assertRaises(LiveEvalGateError) as exc:
                    dispatch.send("execute")
                self.assertEqual(exc.exception.code, "LIVE_CALL_CAP_REACHED")
                self.assertEqual(transport.call_count, 1)
                return self._observation(slot)
            execute_live_comparison(plan, authorization=cfg, slot_runner=runner, offline_transport=transport)
            self.assertEqual(transport.call_count, 1)


    def test_t3_send_error_is_billed_and_misattributed_results_rejected(self):
        cfg = self._config(max_total_calls=1, groups=(COMPARISON_GROUPS[0],), task_ids=("edge_case_bug",))
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"NICE_ALLOW_LIVE_MODELS": "1"}):
            for field, value, expected in (
                ("calls_by_category", {}, "LIVE_USAGE_MISMATCH"),
                ("task_id", "other_task", "LIVE_RESULT_MISMATCH"),
            ):
                with self.subTest(field=field):
                    plan = build_live_comparison_plan(cfg, workspace_root=Path(td) / field)
                    transport = Mock(side_effect=OSError("offline fixture transport"))
                    def runner(slot, dispatch):
                        with self.assertRaises(OSError):
                            dispatch.send("execute")
                        with self.assertRaises(LiveEvalGateError) as denied:
                            dispatch.send("execute")
                        self.assertEqual(denied.exception.code, "LIVE_CALL_CAP_REACHED")
                        return replace(self._observation(slot), **{field: value})
                    with self.assertRaises(LiveEvalGateError) as mismatched:
                        execute_live_comparison(plan, authorization=cfg, slot_runner=runner,
                                                offline_transport=transport)
                    self.assertEqual(mismatched.exception.code, expected)
                    self.assertEqual(transport.call_count, 1)


if __name__ == "__main__":
    unittest.main()
