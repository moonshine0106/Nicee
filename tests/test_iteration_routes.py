"""Offline checks for continuation recommendations and their scheduler contract."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from nice.adapters.base import MissionError
from nice.core.iteration_routes import iteration_graph, iteration_options
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore
from nice.core.workflow_attempt_result import WorkflowNodeExecutionResult
from nice.core.workflow_graph import build_default_four_stage_workflow
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import WorkspaceManager, get_branch_head_sha


def _snapshot(**changes):
    return {"workflow": build_default_four_stage_workflow().to_dict(), "gate_source": "auto", **changes}


def _competition():
    graph = build_default_four_stage_workflow().to_dict()
    plan, review, writer, final = graph["nodes"]
    nodes = [plan, review]
    edges = graph["edges"][:1]
    for variant in ("variant_a", "variant_b"):
        model = writer["model"] if variant == "variant_a" else {**writer["model"], "native_model": "gemini-4-neon"}
        nodes.extend([dict(writer, node_id=variant, model=model), dict(final, node_id=variant + "_review")])
        edges.extend([
            dict(edge_id=variant + "_in", source_node_id=review["node_id"], target_node_id=variant),
            dict(edge_id=variant + "_out", source_node_id=variant, target_node_id=variant + "_review"),
        ])
    return {**graph, "delivery_mode": "competition", "nodes": nodes, "edges": edges}


class TestIterationRoutes(unittest.TestCase):
    def test_cost_and_exact_graph_for_each_route(self):
        snapshot = _snapshot()
        cases = [
            ("把页脚的错别字改掉", "micro", 1, ["execute", "review"]),
            ("把按钮稍微放大一点", "micro", 1, ["execute", "review"]),
            ("修复启动后窗口总是空白的问题", "fix", 2, ["execute", "review"]),
            ("给清单页新增按日期筛选功能", "feature", 3, ["plan", "execute", "review"]),
            ("重写跨模块的状态机", "deep", 4, ["plan", "review", "execute", "review"]),
        ]
        for request, route, calls, kinds in cases:
            with self.subTest(route=route):
                options = iteration_options(snapshot, request)
                self.assertEqual(options["recommended"], route)
                self.assertEqual(next(o["calls"] for o in options["options"] if o["id"] == route), calls)
                graph = iteration_graph(snapshot, request, None, "auto")
                self.assertEqual([node["kind"] for node in graph["nodes"]], kinds)
                writer = next(node for node in graph["nodes"] if node["kind"] == "execute")
                self.assertEqual(writer["gate_policy"], "run")
                self.assertNotEqual(writer["model"]["provider"], graph["nodes"][-1]["model"]["provider"])
                if route == "micro":
                    self.assertTrue(writer["pause_after_complete"])
                    self.assertEqual(graph["delivery_mode"], "confirm")
        self.assertEqual(len(iteration_graph(snapshot, "新增设置页", None, "deep")["nodes"]), 4)
        self.assertEqual(iteration_graph(snapshot, "新增设置页", None, "original"), snapshot["workflow"])

    def test_selected_variant_b_uses_its_model_without_repeating_both_variants(self):
        snapshot = _snapshot(workflow=_competition())
        source = {"candidate_id": "b", "node_id": "variant_b", "contributing_providers": ["antigravity"]}
        request = "修复启动后窗口空白的问题"
        options = iteration_options(snapshot, request, source)
        self.assertEqual(options["recommended"], "fix")
        self.assertEqual(next(o["calls"] for o in options["options"] if o["id"] == "competition"), 6)
        out = iteration_graph(snapshot, request, source, "auto")
        self.assertEqual(out["delivery_mode"], "confirm")
        self.assertEqual([n["node_id"] for n in out["nodes"]], ["variant_b", "variant_b_review"])
        self.assertEqual(out["nodes"][0]["model"]["native_model"], "gemini-4-neon")
        self.assertEqual(len(iteration_graph(snapshot, request, source, "competition")["nodes"]), 6)

    def test_candidate_source_cannot_auto_merge_and_existing_candidate_only_stays_candidate_only(self):
        for mode, expected in (("auto_merge", "confirm"), ("candidate", "candidate")):
            with self.subTest(mode=mode):
                snapshot = _snapshot()
                snapshot["workflow"]["delivery_mode"] = mode
                source = {"candidate_id": "c1", "node_id": "node_implement"}
                request = "把按钮文案改成开始"
                graph = iteration_graph(snapshot, request, source, "auto")
                self.assertEqual(graph["delivery_mode"], expected)
                self.assertEqual(len(graph["nodes"]), 2 if expected == "confirm" else 1)
                if mode == "candidate":
                    self.assertIn("保留候选", iteration_options(snapshot, request, source)["reason"])
                self.assertEqual(iteration_graph(snapshot, request, source, "original")["delivery_mode"], expected)

    def test_signed_auto_merge_and_manual_checkpoints_do_not_lose_required_stages(self):
        request = "把按钮文案改成开始"
        signed = _snapshot(project_policy_id="signed", project_policy_auto_merge_local=True)
        self.assertEqual(iteration_options(signed, request)["recommended"], "fix")
        paused = _snapshot(workflow=build_default_four_stage_workflow(pause_after_plan_approved=True).to_dict())
        options = iteration_options(paused, request)
        self.assertEqual(options["recommended"], "deep")
        self.assertEqual({o["id"] for o in options["options"]}, {"deep", "original"})
        graph = iteration_graph(paused, request, None, "auto")
        self.assertTrue(graph["nodes"][1]["pause_after_complete"])

    def test_high_risk_cannot_choose_a_short_route_even_after_a_previous_micro(self):
        initial = _snapshot()
        short = iteration_graph(initial, "把按钮文案改成开始", None, "micro")
        snapshot = _snapshot(workflow=short, iteration={"route": "micro", "template": initial["workflow"]})
        request = "修复 auth/session.py 的错别字"
        options = iteration_options(snapshot, request)
        self.assertEqual(options["recommended"], "deep")
        self.assertEqual({o["id"] for o in options["options"]}, {"deep", "competition"})
        with self.assertRaisesRegex(MissionError, "不适用"):
            iteration_graph(snapshot, request, None, "fix")
        graph = iteration_graph(snapshot, request, None, "auto")
        self.assertEqual(graph["nodes"][0]["model"], initial["workflow"]["nodes"][0]["model"])
        self.assertFalse(graph["nodes"][2].get("pause_after_complete", False))

    def test_plain_workflow_can_explicitly_opt_into_two_variants(self):
        request = "继续尝试两套方案"
        out = iteration_options(_snapshot(), request)
        self.assertEqual(out["recommended"], "competition")
        graph = iteration_graph(_snapshot(), request, None, "auto")
        self.assertEqual(graph["delivery_mode"], "competition")
        self.assertEqual([n["node_id"] for n in graph["nodes"] if n["kind"] == "execute"], ["variant_a", "variant_b"])

    def test_custom_step_with_instructions_is_not_silently_removed(self):
        snapshot = _snapshot()
        graph = snapshot["workflow"]
        graph["nodes"].append(dict(graph["nodes"][0], node_id="handoff", kind="summarize", instructions="整理维护清单"))
        graph["edges"].append(dict(edge_id="handoff_in", source_node_id="node_code_review", target_node_id="handoff"))
        request = "把按钮文案改成开始"
        options = iteration_options(snapshot, request)
        self.assertEqual(options["recommended"], "original")
        self.assertEqual([o["id"] for o in options["options"]], ["original"])
        self.assertEqual(iteration_graph(snapshot, request, None, "auto"), graph)

    def test_final_reviewer_avoids_inherited_candidate_contributors(self):
        source = {"candidate_id": "c1", "node_id": "node_implement", "contributing_providers": ["codex", "antigravity"]}
        catalog = [
            {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "available": True},
            {"provider": "codex", "native_model": "gpt-6.2-sol", "available": True},
        ]
        routes = iteration_options(_snapshot(), "修复启动后窗口空白的问题", {**source, "models_catalog": catalog})
        self.assertEqual({o["id"] for o in routes["options"]}, {"original"})

    def test_scheduler_runs_gate_then_waits_for_human_before_independent_review(self):
        request = "把按钮文案改成开始"
        snapshot = _snapshot(workflow_source="auto_route", enforce_generated_policy=True)
        graph = iteration_graph(snapshot, request, None, "micro")
        with tempfile.TemporaryDirectory(prefix="n_it_") as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            workspace = WorkspaceManager()
            workspace.initialize_empty_repository(repo)
            store = NiceStore(root / "nice.db")
            try:
                scheduler = WorkflowDagScheduler(
                    store=store, workspace_manager=workspace,
                    gate_runner=QualityGateRunner(sandbox_mode="worktree_local", require_network_isolation=False),
                    worktree_root=root / "worktrees", require_sandboxed_gates=False,
                )
                mission, _ = scheduler.create_workflow_mission(
                    repo_root=repo, title=request, prompt=request, workflow=graph,
                    gate_source="auto", workflow_source="auto_route", enforce_generated_policy=True,
                )
                calls = []

                async def execute(_mission, node, sources, cwd):
                    calls.append(node.kind)
                    if node.kind == "execute":
                        (cwd / "tests").mkdir()
                        (cwd / "tests" / "test_label.py").write_text(
                            "import unittest\nclass TestLabel(unittest.TestCase):\n"
                            "    def test_label(self): self.assertTrue('start')\n",
                            encoding="utf-8",
                        )
                        return WorkflowNodeExecutionResult(output_text="修改按钮并补充测试")
                    diff = next(s for s in sources if s.get("kind") == "candidate_diff")
                    fields = dict(line.split(":", 1) for line in diff["output_text"].splitlines()
                                  if line.startswith(("Base SHA:", "Head SHA:")))
                    outcome = {"verdict": "REVIEW_PASS", "approved": True, "blocking_issues": [],
                               "reviewed_base_sha": fields["Base SHA"].strip(),
                               "reviewed_head_sha": fields["Head SHA"].strip(), "full_diff_reviewed": True}
                    return WorkflowNodeExecutionResult(output_text=json.dumps(outcome), review_verdict="approved")

                paused = asyncio.run(scheduler.run_workflow(mission.mission_id, node_executor=execute))
                self.assertEqual(paused.status, "paused_for_human")
                self.assertEqual(calls, ["execute"])
                candidate, = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(candidate.status, "active")
                self.assertTrue(any(g.passed for g in store.list_workflow_candidate_gates(candidate.candidate_id)))
                with self.assertRaises(MissionError):
                    scheduler.merge_service.validate_candidate_merge_preconditions(mission.mission_id, candidate.candidate_id)
                scheduler.confirm_node_checkpoint(mission.mission_id, graph["nodes"][0]["node_id"],
                                                  expected_generation=mission.owner_generation, expected_attempt_no=1)
                result = asyncio.run(scheduler.run_workflow(mission.mission_id, node_executor=execute))
                self.assertEqual(result.status, "completed")
                self.assertEqual(calls, ["execute", "review"])
                self.assertEqual(get_branch_head_sha(repo, mission.target_branch), mission.base_commit_sha)
                self.assertEqual(store.get_workflow_candidate(candidate.candidate_id).status, "ready_to_merge")
            finally:
                store.close()
