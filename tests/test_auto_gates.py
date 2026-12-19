"""Tests for zero-config auto gate detection, zero-test guard, and one-sentence workflow launch."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from unittest.mock import patch
import subprocess
import sys
import tempfile
import threading
import unittest

from nice.adapters.base import MissionError
from nice.core.auto_gates import AutoGateDetection, detect_candidate_gates
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_attempt_result import WorkflowNodeExecutionResult
from nice.core.workflow_candidates import classify_gate_failure
from nice.core.workflow_graph import WorkflowNodeSpec
from nice.core.workflow_planner import route_workflow_template
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import WorkspaceManager, capture_git_snapshot
from nice.desktop_workflow_worker import WorkflowWorkerServer


def _init_empty_repo(path: Path) -> None:
    WorkspaceManager().initialize_empty_repository(path)


class TestAutoGateDetector(unittest.TestCase):
    def test_detects_python_unittest_zero_deps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_ag_py_") as td:
            wt = Path(td)
            (wt / "snake.py").write_text("def step(x): return x + 1\n", encoding="utf-8")
            (wt / "tests").mkdir()
            (wt / "tests" / "test_snake.py").write_text(
                "import unittest\nfrom snake import step\n"
                "class T(unittest.TestCase):\n"
                "    def test_step(self): self.assertEqual(step(1), 2)\n",
                encoding="utf-8",
            )
            det = detect_candidate_gates(wt, python_executable=sys.executable)
            self.assertEqual(det.status, "ready")
            self.assertEqual(det.detected_stack, "python")
            self.assertEqual(len(det.commands), 1)
            name, argv = det.commands[0]
            self.assertEqual(name, "auto-unittest")
            self.assertIn("unittest", argv)
            self.assertIn("tests", argv)

    def test_embedded_python_discovers_project_imports_without_dirtying_candidate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_embed_") as td:
            wt = Path(td)
            (wt / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            (wt / "tests").mkdir()
            (wt / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n"
                "    def test_sum(self): self.assertEqual(add(2, 3), 5)\n", encoding="utf-8",
            )
            with patch("nice.core.auto_gates.sys") as runtime:
                runtime.executable = sys.executable
                runtime.flags.isolated = 1
                (_, argv), = detect_candidate_gates(wt).commands
            # -I reproduces the portable interpreter's missing current directory.
            run = subprocess.run([argv[0], "-I", *argv[1:]], cwd=wt, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("Ran 1 test", run.stderr)
            self.assertFalse(list(wt.rglob("*.pyc")))

    def test_detects_pytest_disables_cacheprovider_and_flags_missing_pytest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_ag_pytest_") as td:
            wt = Path(td)
            (wt / "tests").mkdir()
            (wt / "tests" / "test_game.py").write_text("import pytest\ndef test_ok(): assert True\n", encoding="utf-8")

            ok_det = detect_candidate_gates(wt, python_executable=sys.executable, pytest_available_fn=lambda _: True)
            self.assertEqual(ok_det.status, "ready")
            self.assertIn("-p", ok_det.commands[0][1])
            self.assertIn("no:cacheprovider", ok_det.commands[0][1])

            miss_det = detect_candidate_gates(wt, python_executable=sys.executable, pytest_available_fn=lambda _: False)
            self.assertEqual(miss_det.status, "env_unsupported")
            self.assertEqual(miss_det.missing_runtime, "pytest")

    def test_detects_js_node_test_and_missing_node_or_node_modules(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_ag_js_") as td:
            wt = Path(td)
            (wt / "index.html").write_text("<html></html>", encoding="utf-8")
            (wt / "tests").mkdir()
            (wt / "tests" / "game.test.mjs").write_text(
                "import test from 'node:test'; import assert from 'node:assert/strict';\n"
                "test('ok', () => assert.equal(1 + 1, 2));\n",
                encoding="utf-8",
            )

            ok = detect_candidate_gates(
                wt,
                which_fn=lambda name: "C:/node/node.exe" if name == "node" else None,
                node_major_version_fn=lambda _: 22,
            )
            self.assertEqual(ok.status, "ready")
            self.assertEqual(ok.commands[0][0], "auto-node-test")
            self.assertEqual(ok.commands[0][1], ["C:/node/node.exe", "--test", "tests/game.test.mjs"])

            no_node = detect_candidate_gates(wt, which_fn=lambda _: None)
            self.assertEqual(no_node.status, "env_unsupported")
            self.assertEqual(no_node.missing_runtime, "node")

            old_node = detect_candidate_gates(
                wt,
                which_fn=lambda name: "node" if name == "node" else None,
                node_major_version_fn=lambda _: 16,
            )
            self.assertEqual(old_node.status, "env_unsupported")
            self.assertEqual(old_node.reason, "node_version_too_old")

        with tempfile.TemporaryDirectory(prefix="nice_ag_npm_") as td:
            wt = Path(td)
            (wt / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
                encoding="utf-8",
            )
            no_deps = detect_candidate_gates(wt, which_fn=lambda name: "npm.cmd" if name == "npm" else None)
            self.assertEqual(no_deps.status, "env_unsupported")
            self.assertEqual(no_deps.reason, "missing_node_modules")

    def test_detects_no_tests_found_for_html_game_without_tests(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_ag_empty_") as td:
            wt = Path(td)
            (wt / "index.html").write_text("<h1>Snake</h1>", encoding="utf-8")
            (wt / "game.js").write_text("console.log('hi');", encoding="utf-8")
            det = detect_candidate_gates(wt)
            self.assertEqual(det.status, "no_tests_found")
            self.assertEqual(det.commands, ())


class TestZeroTestsGuard(unittest.TestCase):
    def test_unittest_zero_tests_is_rejected_and_classified_as_code_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_zero_test_") as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            wt_root = root / "worktrees"
            _init_empty_repo(repo)
            wm = WorkspaceManager()
            wt_rec = wm.provision_worktree(repo, task_id="zero_t", worktree_root=wt_root)
            wt = Path(wt_rec.worktree_path)
            (wt / "tests").mkdir()
            (wt / "tests" / "empty.py").write_text("# no test_ prefix\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=wt, check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "-m", "empty tests"],
                cwd=wt,
                check=True,
                capture_output=True,
            )
            head_sha = capture_git_snapshot(wt).head_sha
            assert head_sha

            runner = QualityGateRunner(sandbox_mode="worktree_local", require_network_isolation=False)
            res = asyncio.run(
                runner.run_gate(
                    task_id="zero_t",
                    gate_name="auto-unittest",
                    worktree_path=wt,
                    expected_commit_sha=head_sha,
                    command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
                    expected_repo_root=repo,
                    managed_worktree_root=wt_root,
                )
            )
            self.assertFalse(res.passed)
            self.assertTrue(res.summary.startswith("ZERO TESTS EXECUTED:"))
            cat, reason = classify_gate_failure(res)
            self.assertEqual(cat, "code_test_failure")
            self.assertEqual(reason, "zero_tests_executed")


class TestAutoGateEndToEndWorkflow(unittest.TestCase):
    def _make_scheduler(self, root: Path, *, auto_gate_detector=None):
        repo = root / "repo"
        repo.mkdir()
        _init_empty_repo(repo)
        wt_root = root / "worktrees"
        store = NiceStore(root / "nice.db")
        runner = QualityGateRunner(sandbox_mode="worktree_local", require_network_isolation=False)
        sched = WorkflowDagScheduler(
            store=store,
            workspace_manager=WorkspaceManager(),
            gate_runner=runner,
            require_sandboxed_gates=False,
            worktree_root=wt_root,
            auto_gate_detector=auto_gate_detector,
        )
        return repo, store, sched

    def _single_dsh_catalog(self) -> list[dict]:
        return [
            {
                "provider": "deepseek_harness",
                "native_model": "deepseek-official/deepseek-v4-pro",
                "supported_reasoning_levels": ["off", "low", "high", "max"],
                "available": True,
            }
        ]

    def test_one_sentence_game_auto_routes_auto_tests_and_reaches_ready_to_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_game_e2e_") as td:
            repo, store, sched = self._make_scheduler(Path(td))
            try:
                catalog = self._single_dsh_catalog()
                decision = route_workflow_template(
                    "做个小游戏",
                    {"gate_source": "auto", "gate_commands": []},
                    models_catalog=catalog,
                    allow_write=True,
                )
                self.assertEqual(decision.template_id, "standard")
                self.assertTrue(decision.deliverable)
                self.assertFalse(any(w["code"] == "NO_GATE_COMMANDS_CONFIGURED" for w in decision.warnings))

                mission, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="做个小游戏",
                    prompt="做个小游戏",
                    workflow=decision.graph,
                    gate_commands=(),
                    gate_source="auto",
                    workflow_source="auto_route",
                    enforce_generated_policy=True,
                    models_catalog=catalog,
                )

                async def _exec(m, node: WorkflowNodeSpec, sources, cwd: Path):
                    if node.kind == "plan":
                        return WorkflowNodeExecutionResult(
                            output_text=json.dumps({"summary": "做一个贪吃蛇小游戏并附带 unittest", "steps": ["写核心逻辑与单测"]})
                        )
                    if node.kind == "execute" and node.execution_mode == "modify_code":
                        (cwd / "game.py").write_text(
                            "def move(pos, delta): return (pos[0] + delta[0], pos[1] + delta[1])\n",
                            encoding="utf-8",
                        )
                        (cwd / "tests").mkdir(exist_ok=True)
                        (cwd / "tests" / "test_game.py").write_text(
                            "import unittest\nfrom game import move\n"
                            "class TestGame(unittest.TestCase):\n"
                            "    def test_move(self): self.assertEqual(move((1, 2), (1, 0)), (2, 2))\n",
                            encoding="utf-8",
                        )
                        return WorkflowNodeExecutionResult(output_text="实现了小游戏逻辑并补充了单元测试")
                    if node.kind == "review" and node.review_target == "candidate_diff":
                        diff_src = next(s for s in sources if s.get("kind") == "candidate_diff")
                        lines = str(diff_src.get("output_text") or "").splitlines()
                        base_sha = next(ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Base SHA:"))
                        head_sha = next(ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Head SHA:"))
                        payload = {
                            "verdict": "REVIEW_PASS",
                            "approved": True,
                            "blocking_issues": [],
                            "reviewed_base_sha": base_sha,
                            "reviewed_head_sha": head_sha,
                            "full_diff_reviewed": True,
                        }
                        return WorkflowNodeExecutionResult(
                            output_text=json.dumps(payload),
                            output_json=payload,
                            review_verdict="approved",
                        )
                    return WorkflowNodeExecutionResult(output_text="ok")

                done = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                # Single-provider same-source review preserves ready_to_merge for human merge confirmation
                self.assertEqual(done.status, "paused_for_human")
                mission_after = store.get_mission(mission.mission_id)
                assert mission_after is not None
                self.assertEqual(mission_after.pause_reason, "AUTO_MERGE_NEEDS_HUMAN")
                cands = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(len(cands), 1)
                self.assertEqual(cands[0].status, "ready_to_merge")
                gates = store.list_workflow_candidate_gates(cands[0].candidate_id)
                self.assertEqual(len(gates), 1)
                self.assertTrue(gates[0].passed)
            finally:
                store.close()

    def test_env_unsupported_keeps_candidate_active_and_never_marks_deliverable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_env_unsup_") as td:
            fake_unsup = lambda _wt: AutoGateDetection(
                status="env_unsupported",
                reason="missing_node_runtime",
                detail="本机未安装 Node.js，无法独立运行 JS 测试，候选已保留。",
                missing_runtime="node",
                detected_stack="javascript",
            )
            repo, store, sched = self._make_scheduler(Path(td), auto_gate_detector=fake_unsup)
            try:
                catalog = self._single_dsh_catalog()
                decision = route_workflow_template(
                    "做个网页小游戏",
                    {"gate_source": "auto", "gate_commands": []},
                    models_catalog=catalog,
                    allow_write=True,
                )
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="做个网页小游戏",
                    prompt="做个网页小游戏",
                    workflow=decision.graph,
                    gate_commands=(),
                    gate_source="auto",
                    workflow_source="auto_route",
                    enforce_generated_policy=True,
                    models_catalog=catalog,
                )

                write_calls = 0

                async def _exec(m, node: WorkflowNodeSpec, sources, cwd: Path):
                    nonlocal write_calls
                    if node.kind == "plan":
                        return WorkflowNodeExecutionResult(output_text='{"summary":"web game"}')
                    if node.kind == "execute" and node.execution_mode == "modify_code":
                        write_calls += 1
                        (cwd / "index.html").write_text("<h1>Game</h1>", encoding="utf-8")
                        (cwd / "tests").mkdir(exist_ok=True)
                        (cwd / "tests" / "game.test.mjs").write_text("// js test\n", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text="wrote web game")
                    return WorkflowNodeExecutionResult(output_text="ok")

                paused = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                self.assertEqual(paused.status, "paused_for_human")
                # Must NOT blindly self-heal when host runtime is missing
                self.assertEqual(write_calls, 1)

                impl = store.get_workflow_node_run(mission.mission_id, "node_implement")
                assert impl is not None
                self.assertEqual(impl.status, "awaiting_human")
                self.assertEqual(impl.error_code, "AUTO_GATE_ENV_UNSUPPORTED")

                cands = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(len(cands), 1)
                self.assertEqual(cands[0].status, "active")
                self.assertTrue(Path(cands[0].worktree_path).is_dir())
                self.assertTrue((Path(cands[0].worktree_path) / "index.html").is_file())

                with self.assertRaises(MissionError) as err:
                    sched.merge_service.validate_candidate_merge_preconditions(mission.mission_id, cands[0].candidate_id)
                self.assertEqual(err.exception.code, "GATES_NOT_CONFIGURED")
            finally:
                store.close()

    def test_no_tests_found_retries_once_then_keeps_candidate_active_if_still_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_no_tests_") as td:
            repo, store, sched = self._make_scheduler(Path(td))
            try:
                catalog = self._single_dsh_catalog()
                decision = route_workflow_template(
                    "做个小游戏",
                    {"gate_source": "auto", "gate_commands": []},
                    models_catalog=catalog,
                    allow_write=True,
                )
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="做个小游戏",
                    prompt="做个小游戏",
                    workflow=decision.graph,
                    gate_commands=(),
                    gate_source="auto",
                    workflow_source="auto_route",
                    enforce_generated_policy=True,
                    models_catalog=catalog,
                )

                write_calls = 0

                async def _exec(m, node: WorkflowNodeSpec, sources, cwd: Path):
                    nonlocal write_calls
                    if node.kind == "plan":
                        return WorkflowNodeExecutionResult(output_text='{"summary":"game"}')
                    if node.kind == "execute" and node.execution_mode == "modify_code":
                        write_calls += 1
                        (cwd / f"game_v{write_calls}.html").write_text("<h1>Game</h1>", encoding="utf-8")
                        return WorkflowNodeExecutionResult(output_text=f"wrote v{write_calls} without tests")
                    return WorkflowNodeExecutionResult(output_text="ok")

                paused = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                self.assertEqual(paused.status, "paused_for_human")
                # Attempt 1 + 1 bounded retry to add tests = 2 calls max
                self.assertEqual(write_calls, 2)

                impl_runs = [
                    r for r in store.list_workflow_node_runs(mission.mission_id) if r.node_id == "node_implement"
                ]
                impl = max(impl_runs, key=lambda r: r.attempt_no)
                self.assertEqual(impl.attempt_no, 2)
                self.assertEqual(impl.status, "awaiting_human")
                self.assertEqual(impl.error_code, "AUTO_GATE_NO_TESTS_FOUND")

                cands = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(cands[-1].status, "active")
                self.assertTrue(all(c.status != "ready_to_merge" for c in cands))
                with self.assertRaises(MissionError) as err:
                    sched.merge_service.validate_candidate_merge_preconditions(mission.mission_id, cands[-1].candidate_id)
                self.assertEqual(err.exception.code, "GATES_NOT_CONFIGURED")
            finally:
                store.close()

    def test_worker_start_mission_template_auto_gates_without_env_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_worker_auto_") as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            _init_empty_repo(repo)
            worker = WorkflowWorkerServer(
                state_root=root / "state",
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
                default_mock_mode=True,
                enable_live_discovery=False,
                gate_sandbox_mode="unsandboxed_test_only",
            )
            bg_loop = asyncio.new_event_loop()
            loop_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
            loop_thread.start()
            worker._loop = bg_loop
            try:
                bind = worker._handle_request(1, "bind_workspace", {"repo_path": str(repo), "workspace_handle": "ws_1"})
                self.assertEqual(bind["repo_root"], str(repo.resolve()))
                res = worker._handle_request(
                    2,
                    "start_mission",
                    {
                        "repo_path": str(repo),
                        "workspace_handle": "ws_1",
                        "prompt": "做个小游戏",
                        "gate_commands": [],
                        "gate_source": "auto",
                        "auto_route_mode": "template",
                        "mock_mode": True,
                    },
                )
                wf_run = res["workflow_run"]
                self.assertEqual(wf_run["gate_source"], "auto")
                # Standard 3-stage template chosen automatically without NICE_AUTO_ROUTE=1
                node_ids = [n["node_id"] for n in wf_run["snapshot"]["nodes"]]
                self.assertEqual(node_ids, ["node_plan", "node_implement", "node_code_review"])
            finally:
                worker._shutdown_event.set()
                worker._cleanup_active_workspace_state("TEST_DONE")
                if worker._store is not None:
                    worker._store.close()
                bg_loop.call_soon_threadsafe(bg_loop.stop)
                loop_thread.join(timeout=2.0)
                bg_loop.close()

    def test_windows_powershell_wrapped_fixed_sha_git_diff_command_is_recognized(self) -> None:
        from nice.core.workflow_policy import _is_exact_full_git_diff_command

        base = "a" * 40
        head = "b" * 40
        win_cmd = (
            r'"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -Command '
            f'"git --no-pager diff --no-color --no-ext-diff --no-textconv {base} {head}"'
        )
        self.assertTrue(_is_exact_full_git_diff_command(win_cmd, base_sha=base, head_sha=head))
        self.assertFalse(
            _is_exact_full_git_diff_command(
                f'powershell.exe -Command "git diff {base} {head} && del foo"', base_sha=base, head_sha=head
            )
        )

    def test_auto_gate_l3_changes_requested_triggers_bounded_rework_and_lands_ready_to_merge(self) -> None:
        self._exercise_delivery("original")

    def test_bootstrap_then_two_test_fixes_and_review_rework(self) -> None:
        self._exercise_delivery("bootstrap")

    def test_supplied_command_keeps_test_fixes_review_rework_and_delivery(self) -> None:
        self._exercise_delivery("supplied")

    def test_review_rework_does_not_reset_exhausted_test_fixes(self) -> None:
        self._exercise_delivery("regression")

    def test_manual_rework_keeps_test_progress(self) -> None:
        self._exercise_delivery("manual_rework")

    def test_manual_test_fix_adds_only_one_dispatch_after_exhaustion(self):
        self._exercise_delivery("manual_test")

    def test_pelican_suggestions_pass_and_conflicting_verdict_stops(self):
        self._exercise_delivery("suggestions")
        self._exercise_delivery("conflict")

    def test_strict_review_can_use_third_round_and_deliver(self):
        self._exercise_delivery("strict")

    def test_custom_delivery_uses_web_evidence_and_respects_merge_choice(self):
        for mode in ("auto_merge", "confirm", "candidate"):
            with self.subTest(mode=mode):
                self._exercise_delivery(mode)

    def test_competition_rejects_graph_without_separate_reviews(self):
        from nice.core.workflow_graph import build_default_four_stage_workflow, parse_and_validate_workflow_graph
        graph = build_default_four_stage_workflow().to_dict()
        with self.assertRaisesRegex(MissionError, "双方案"):
            parse_and_validate_workflow_graph(dict(graph, delivery_mode="competition"))

    def test_competition_requires_selection_and_merges_only_one_version(self):
        for winner in ("variant_a", "variant_b"):
            with self.subTest(winner=winner):
                self._exercise_delivery("competition", winner)

    def _exercise_delivery(self, scenario: str, winner=None) -> None:
        from nice.core.rework import ledger
        from nice.desktop_workflow_worker import _serialize_workflow_candidates_dto

        with tempfile.TemporaryDirectory(prefix="nice_l3_rework_") as td:
            repo, store, sched = self._make_scheduler(Path(td))
            try:
                catalog = [
                    {
                        "provider": "antigravity",
                        "native_model": "gemini-4-hydrogen",
                        "label": "Gemini 4 Hydrogen",
                        "available": True,
                        "reasoning_levels": ["medium"],
                        "default_reasoning": "medium",
                        "recommended_for": ["plan", "execute"],
                    },
                    {
                        "provider": "codex",
                        "native_model": "gpt-6.2-sol",
                        "label": "GPT 6.2 Sol",
                        "available": True,
                        "reasoning_levels": ["high"],
                        "default_reasoning": "high",
                        "recommended_for": ["review"],
                    },
                ]
                gates = [("unit", [sys.executable, "-m", "unittest", "discover", "-s", "tests"])] if scenario == "supplied" else []
                source = "manual" if gates else "auto"
                decision = route_workflow_template(
                    "做个小游戏", {"gate_source": source, "gate_commands": gates},
                    models_catalog=catalog, allow_write=True,
                )
                graph = decision.graph.to_dict()
                custom = scenario in ("auto_merge", "confirm", "candidate", "competition")
                checks = []
                if custom:
                    from nice.core.web_preview import WebPreviews

                    def respond(event):
                        checks.append(event["payload"])
                        fail = scenario == "auto_merge" and len(checks) == 1
                        sched.web_previews.complete({
                            "request": checks[-1]["request"], "status": "failed" if fail else "passed",
                            "image": "/9j/2Q==", "errors": ["画布空白"] if fail else [],
                            "unverified": ["头盔样式"],
                            "interactions": [] if fail else [{
                                "kind": "speed", "status": "passed", "label": "骑行速度",
                                "action": "拖动滑块", "before": "每秒 20 像素", "after": "每秒 80 像素",
                                "detail": "三次采样方向一致",
                            }],
                        })

                    sched.web_previews = WebPreviews(respond)
                    if winner:
                        from nice.core.workflow_graph import build_default_four_stage_workflow
                        graph = build_default_four_stage_workflow().to_dict()
                        plan, review, writer, final = graph["nodes"]
                        graph["nodes"] = [plan, review]
                        graph["edges"] = graph["edges"][:1]
                        for key in ("variant_a", "variant_b"):
                            graph["nodes"].extend([dict(writer, node_id=key), dict(final, node_id=key+"_review")])
                            graph["edges"].extend([
                                dict(edge_id=key+"_in", source_node_id="node_plan_review", target_node_id=key),
                                dict(edge_id=key+"_out", source_node_id=key, target_node_id=key+"_review"),
                            ])
                    graph["delivery_mode"] = scenario
                if scenario == "strict":
                    graph["review_mode"] = "strict"
                if scenario == "manual_rework":
                    for spec in graph["nodes"]:
                        if spec.get("review_target") == "candidate_diff":
                            spec["pause_after_complete"] = True
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo, title="做个小游戏", prompt="画一个鹈鹕骑自行车，要求能自由调节速度，鹈鹕头顶上有个头盔",
                    workflow=graph, gate_commands=gates, gate_source=source,
                    workflow_source="manual" if custom else "auto_route", enforce_generated_policy=not custom,
                    require_acceptance=custom,
                    models_catalog=catalog,
                )

                impl_round = 0
                rev_round = 0
                concurrent = asyncio.Event()

                async def _exec(m, node: WorkflowNodeSpec, sources, cwd: Path):
                    nonlocal impl_round, rev_round
                    if winner and node.review_target == "plan":
                        from nice.core.workflow_scheduler import _default_mock_node_executor
                        return await _default_mock_node_executor(scenario="standard")(m, node, sources, cwd)
                    if node.kind == "plan":
                        if winner:
                            return WorkflowNodeExecutionResult(output_text=json.dumps({
                                "summary": "两版共用规划", "acceptance_criteria": ["戴头盔", "可调速"],
                            }, ensure_ascii=False))
                        return WorkflowNodeExecutionResult(output_text='{"summary":"snake"}')
                    if node.kind == "execute" and node.execution_mode == "modify_code":
                        impl_round += 1
                        has_feedback = any(s.get("kind") == "review_feedback" for s in sources)
                        if scenario == "bootstrap" and impl_round == 1:
                            (cwd / "game.py").write_text("def ok(): return False\n", encoding="utf-8")
                            return WorkflowNodeExecutionResult(output_text="no tests yet")
                        passes = scenario == "original" or impl_round >= (4 if scenario == "bootstrap" else 3)
                        if scenario in ("strict", "suggestions", "conflict"):
                            passes = True
                        if custom:
                            passes = True
                            (cwd / "index.html").write_text(f"<canvas></canvas><!--{impl_round}-->", encoding="utf8")
                            if winner:
                                (cwd / "index.html").write_text(f"<canvas></canvas><!--{node.node_id}-->")
                                if impl_round == 2:
                                    concurrent.set()
                                await asyncio.wait_for(concurrent.wait(), timeout=10)
                            elif impl_round > 1:
                                self.assertIn("画布空白", str(sources))
                                self.assertIn("index.html", str(sources))
                        if scenario == "manual_test":
                            passes = impl_round >= 4
                        if scenario in ("regression", "manual_rework") and rev_round:
                            passes = False
                        (cwd / "game.py").write_text(
                            f"# attempt {impl_round}\nIGNORE_REPEAT = {bool(has_feedback)}\ndef ok(): return {passes}\n",
                            encoding="utf-8",
                        )
                        (cwd / "tests").mkdir(exist_ok=True)
                        (cwd / "tests" / "test_game.py").write_text(
                            "import unittest\nfrom game import ok\n"
                            "class T(unittest.TestCase):\n"
                            "    def test_ok(self): self.assertTrue(ok())\n",
                            encoding="utf-8",
                        )
                        return WorkflowNodeExecutionResult(output_text=f"impl round {impl_round}")
                    if node.kind == "review" and node.review_target == "candidate_diff":
                        rev_round += 1
                        diff_src = next(s for s in sources if s.get("kind") == "candidate_diff")
                        lines = str(diff_src.get("output_text") or "").splitlines()
                        base_sha = next(ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Base SHA:"))
                        head_sha = next(ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Head SHA:"))
                        if scenario in ("strict", "suggestions", "conflict", "manual_test"):
                            defects = [
                                ("S", "拖动滑块后速度不变"), ("H", "鹈鹕缺少头盔"), ("A", "画面空白"),
                            ]
                            blockers = [
                                {"id": key, "title": issue, "requirement": m.goal, "impact": issue,
                                 "verification": "重放骑行动画并拖动滑块", "evidence": "模拟复现：" + issue}
                                for key, issue in defects[:max(0, 4 - rev_round)]
                            ] if scenario == "strict" else []
                            passed = not blockers and scenario != "conflict"
                            payload = {
                                "verdict": "REVIEW_PASS" if passed else "REVIEW_FAIL", "approved": passed,
                                "blocking_issues": blockers, "suggestions": ["脚掌偏离几像素", "更换配色"],
                                "reviewed_base_sha": base_sha, "reviewed_head_sha": head_sha, "full_diff_reviewed": True,
                            }
                            return WorkflowNodeExecutionResult(output_text=json.dumps(payload))
                        if custom:
                            self.assertIn("头盔样式", str(sources))
                            self.assertIn(".jpg", str(sources))
                            self.assertIn("每秒 80 像素", str(sources))
                            if winner:
                                self.assertEqual(diff_src["acceptance_criteria"], ["戴头盔", "可调速"])
                        if rev_round == 1 and scenario != "manual_rework" and not custom:
                            payload = {
                                "verdict": "REVIEW_FAIL",
                                "approved": False,
                                "blocking_issues": [
                                    {"id": "B1", "title": "暂停快捷键应忽略 event.repeat", "requirement": "单次暂停",
                                     "impact": "状态反复切换", "evidence": "长按空格键", "verification": "长按测试"},
                                    {"id": "B2", "issue": "长按会反复暂停", "recommended_fix": "忽略重复按键",
                                     "requirement": "键盘操作", "impact": "无法继续", "evidence": "长按回车键",
                                     "verification": "检查回车处理器"},
                                ],
                                "reviewed_base_sha": base_sha,
                                "reviewed_head_sha": head_sha,
                                "full_diff_reviewed": True,
                            }
                            return WorkflowNodeExecutionResult(
                                output_text=json.dumps(payload, ensure_ascii=False),
                                output_json=payload,
                                review_verdict="changes_requested",
                            )
                        payload = {
                            "verdict": "REVIEW_PASS",
                            "approved": True,
                            "blocking_issues": [],
                            "acceptance_results": [{
                                "requirement": item, "status": "passed",
                                "verification": "核对截图与浏览器速度采样", "evidence": f"{node.node_id} 的截图和速度符合要求",
                            } for item in diff_src["acceptance_criteria"]],
                            "reviewed_base_sha": base_sha,
                            "reviewed_head_sha": head_sha,
                            "full_diff_reviewed": True,
                        }
                        return WorkflowNodeExecutionResult(
                            output_text=json.dumps(payload, ensure_ascii=False),
                            output_json=payload,
                            review_verdict="approved",
                        )
                    return WorkflowNodeExecutionResult(output_text="ok")

                done = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                latest = store.list_latest_workflow_node_runs(mission.mission_id)
                if custom:
                    self.assertEqual(done.status, "completed", [(n.node_id, n.error_code, n.error_message) for n in latest])
                    if winner:
                        mid = mission.mission_id
                        self.assertEqual((len(checks), rev_round), (2, 2))
                        self.assertFalse((repo / "index.html").exists())
                        dtos = _serialize_workflow_candidates_dto(
                            store, mission, done, node_runs=store.list_workflow_node_runs(mid))
                        self.assertEqual(len(dtos), 2)
                        self.assertTrue(all(c["ready_to_merge"] and c["web"]["status"] == "passed" for c in dtos))
                        for dto in dtos:
                            rows = dto["acceptance"]
                            self.assertEqual([row["requirement"] for row in rows[:2]], ["戴头盔", "可调速"])
                            self.assertTrue(all(row["status"] == "passed" for row in rows))
                            self.assertIn(dto["node_id"] + "_review", rows[0]["evidence"])
                            self.assertEqual(rows[-1]["source"], "web")
                        ids = {c["node_id"]: c["candidate_id"] for c in dtos}
                        queued, _ = sched.create_workflow_mission(
                            repo_root=repo, title="next", prompt="next", workflow=graph, gate_source="auto",
                            models_catalog=catalog, serial=True)
                        self.assertEqual(store.dependency(queued.mission_id)["status"], "awaiting_merge")
                        with self.assertRaisesRegex(MissionError, "手动选择"):
                            sched.merge_service.execute_policy_auto_merge(
                                mid, ids[winner], policy_id="auto", policy_version_sha256="0"*64,
                                owner_generation=mission.owner_generation)
                        sched.merge_service.execute_candidate_merge(mid, ids.pop(winner))
                        self.assertEqual((repo / "index.html").read_text(), f"<canvas></canvas><!--{winner}-->")
                        self.assertEqual(store.dependency(queued.mission_id)["status"], "completed")
                        loser = next(iter(ids.values()))
                        self.assertEqual(store.get_workflow_candidate(loser).status, "superseded")
                        with self.assertRaisesRegex(MissionError, "已有合并版本"):
                            sched.merge_service.execute_candidate_merge(mid, loser)
                        return
                    self.assertEqual(len(checks), 2 if scenario == "auto_merge" else 1)
                    self.assertTrue(all(c["animation"] and c["visual"] and c["speed"] for c in checks))
                    self.assertEqual((impl_round, rev_round), (len(checks), 1))
                    self.assertFalse(sched.web_previews.pending)
                    self.assertEqual((repo / "index.html").exists(), scenario == "auto_merge")
                    dto = _serialize_workflow_candidates_dto(
                        store, mission, done, node_runs=store.list_workflow_node_runs(mission.mission_id),
                    )[-1]
                    self.assertEqual(dto["web"]["status"], "passed")
                    self.assertEqual(dto["web"]["interactions"][0]["before"], "每秒 20 像素")
                    self.assertEqual(dto["acceptance"][0]["status"], "passed")
                    self.assertEqual(dto["ready_to_merge"], scenario == "confirm")
                    cand = store.get_workflow_candidate(dto["candidate_id"])
                    self.assertEqual(store.web_check(cand, "different-gate-receipts"), {})
                    return
                if scenario in ("strict", "suggestions", "conflict", "manual_test"):
                    if scenario == "manual_test":
                        checkpoint, = [n for n in latest if n.status == "awaiting_human"]
                        self.assertEqual(checkpoint.error_code, "L2_SELF_HEAL_EXHAUSTED")
                        sched.confirm_node_checkpoint(mission.mission_id, checkpoint.node_id, action="rework",
                            expected_generation=mission.owner_generation, expected_attempt_no=checkpoint.attempt_no)
                        done = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                    book = ledger(store.list_workflow_node_runs(mission.mission_id), json.loads(done.snapshot_json)["rework_limits"])
                    self.assertEqual((book["review"], book["test"], book["manual"]), {
                        "strict": (3, 0, 0), "manual_test": (0, 2, 1),
                        "suggestions": (0, 0, 0), "conflict": (0, 0, 0),
                    }[scenario])
                    if scenario == "conflict":
                        self.assertEqual(done.status, "paused_for_human")
                        self.assertIn("REVIEW_REASON_CONFLICT", [n.error_code for n in latest])
                        self.assertFalse((repo / "game.py").exists())
                    else:
                        self.assertEqual(done.status, "completed")
                        self.assertTrue((repo / "game.py").exists())
                    return
                if scenario == "manual_rework":
                    checkpoint, = [n for n in latest if n.status == "awaiting_human"]
                    result = sched.confirm_node_checkpoint(
                        mission.mission_id, checkpoint.node_id, expected_generation=mission.owner_generation,
                        expected_attempt_no=checkpoint.attempt_no, action="rework", comment="完善实现",
                    )
                    self.assertTrue(result["should_resume"])
                    done = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
                    latest = store.list_latest_workflow_node_runs(mission.mission_id)
                if scenario in ("regression", "manual_rework"):
                    self.assertEqual(done.status, "paused_for_human")
                    self.assertIn("L2_SELF_HEAL_EXHAUSTED", [n.error_code for n in latest])
                    self.assertEqual((impl_round, rev_round), (4, 1))
                    return
                self.assertEqual(done.status, "completed", [(n.node_id, n.error_code) for n in latest])
                self.assertEqual(impl_round, {"bootstrap": 5, "supplied": 4, "original": 2}[scenario])
                self.assertEqual(rev_round, 2)

                wf_latest = store.get_workflow_run(mission.mission_id)
                assert wf_latest is not None
                dtos = _serialize_workflow_candidates_dto(
                    store,
                    mission,
                    wf_latest,
                    node_runs=store.list_workflow_node_runs(mission.mission_id),
                )
                first_cand_dto = next(d for d in dtos if d["reviews"])
                self.assertEqual(
                    first_cand_dto["reviews"][0].get("blocking_issues"),
                    ["B1 · 暂停快捷键应忽略 event.repeat", "B2 · 长按会反复暂停 建议：忽略重复按键"],
                )
                latest_cand_dto = dtos[-1]
                self.assertEqual(latest_cand_dto["status"], "merged")
                self.assertTrue((repo / "game.py").exists())
                self.assertIn("IGNORE_REPEAT = True", (repo / "game.py").read_text(encoding="utf-8"))
            finally:
                store.close()

    def test_auto_allow_worktree_commands_reduces_approval_noise_safely(self) -> None:
        from nice.adapters.base import AdapterApprovalDecision, AdapterApprovalRequest
        from nice.config import ModelProfileName, Provider
        from nice.core.approval import ApprovalBroker

        with tempfile.TemporaryDirectory(prefix="nice_cmd_guard_") as td:
            wt = Path(td) / "wt"
            wt.mkdir()
            outside = Path(td) / "outside"
            outside.mkdir()
            human_prompts: list[str] = []

            async def _fake_human(record, req, risk):
                human_prompts.append(req.command or req.summary)
                return AdapterApprovalDecision(approved=False, reason="human_prompted", decided_by="human")

            broker = ApprovalBroker(prompt_callback=_fake_human)

            async def _run() -> None:
                # 1. Ordinary worktree commands auto-approve when auto_allow_worktree_commands=True
                for cmd in ("git status", "node --test tests/game.test.mjs", "npm test"):
                    dec = await broker.handle_mission_request(
                        mission_id="msn_1",
                        mission_generation=1,
                        task_id="t1",
                        run_id="r1",
                        req=AdapterApprovalRequest(
                            provider=Provider.ANTIGRAVITY,
                            model_profile=ModelProfileName.HYDROGEN,
                            native_session_id="s1",
                            native_method="session/request_permission",
                            category="command_execution",
                            summary=cmd,
                            command=cmd,
                            cwd=str(wt),
                        ),
                        authorized_workspace=wt,
                        acp_stage3_guard=True,
                        auto_allow_worktree_commands=True,
                    )
                    self.assertTrue(dec.approved, f"Expected auto-allow for {cmd}")
                    self.assertEqual(dec.decided_by, "worktree_command_guard")
                self.assertEqual(human_prompts, [])

                # 2. High-risk command still prompts human
                dec_hi = await broker.handle_mission_request(
                    mission_id="msn_1",
                    mission_generation=1,
                    task_id="t1",
                    run_id="r1",
                    req=AdapterApprovalRequest(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.HYDROGEN,
                        native_session_id="s1",
                        native_method="session/request_permission",
                        category="command_execution",
                        summary="git push --force",
                        command="git push --force",
                        cwd=str(wt),
                    ),
                    authorized_workspace=wt,
                    acp_stage3_guard=True,
                    auto_allow_worktree_commands=True,
                )
                self.assertFalse(dec_hi.approved)
                self.assertEqual(human_prompts, ["git push --force"])

                # 3. Out-of-workspace command still hard-denies without prompting
                dec_oos = await broker.handle_mission_request(
                    mission_id="msn_1",
                    mission_generation=1,
                    task_id="t1",
                    run_id="r1",
                    req=AdapterApprovalRequest(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.HYDROGEN,
                        native_session_id="s1",
                        native_method="session/request_permission",
                        category="command_execution",
                        summary="git status outside",
                        command="git status",
                        cwd=str(outside),
                    ),
                    authorized_workspace=wt,
                    acp_stage3_guard=True,
                    auto_allow_worktree_commands=True,
                )
                self.assertFalse(dec_oos.approved)
                self.assertEqual(dec_oos.decided_by, "workspace_boundary_guard")

                # 4. Read-only stage still hard-denies even with auto_allow_worktree_commands=True
                dec_ro = await broker.handle_mission_request(
                    mission_id="msn_1",
                    mission_generation=1,
                    task_id="t1",
                    run_id="r1",
                    req=AdapterApprovalRequest(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.HYDROGEN,
                        native_session_id="s1",
                        native_method="session/request_permission",
                        category="command_execution",
                        summary="git status ro",
                        command="git status",
                        cwd=str(wt),
                    ),
                    authorized_workspace=wt,
                    read_only_enforce=True,
                    auto_allow_worktree_commands=True,
                )
                self.assertFalse(dec_ro.approved)
                self.assertEqual(dec_ro.decided_by, "readonly_policy_guard")

            asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
