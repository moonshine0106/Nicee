"""Offline coverage for branch-scoped requirements and continuation review."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from nice.adapters.base import TurnResult
from nice.config import ModelProfileName, Provider
from nice.core import workflow_candidates
from nice.core.acceptance import build_acceptance, requirement_id
from nice.core.candidate_acceptance import candidate_checklist, enforce_checklist
from nice.core.iteration_changes import recommend_changes
from nice.core.iteration_requirements import iteration_requirements, requirements_prompt
from nice.core.web_preview import candidate_interaction_goals
from nice.core.workflow_candidates import run_candidate_review
from nice.core.workflow_scheduler import WorkflowNodeExecutionResult
from tests import test_workflow_phase_c as fixture


def requirement(text, policy="keep", status="passed"):
    return {"id": requirement_id(text), "requirement": text, "policy": policy, "previous_status": status}


def evidence(text, status="passed"):
    return {"requirement": text, "status": status, "evidence": "重新导入 demo.py 查询 toggle 的结果为 True",
            "verification": "针对当前候选运行 test_toggle_roundtrip"}


class TestIterationRequirements(unittest.TestCase):
    def test_replacing_only_the_backdrop_keeps_riding_speed_and_exact_evidence(self):
        wish = "做一个骑行动画，背景是白天，可以调节速度"
        speed = requirement("可以调节速度")
        history, changes, effective = recommend_changes(
            [requirement(wish), speed], "改成夜晚，加上路灯和星星", {},
        )
        self.assertEqual([(row["requirement"], row["policy"], row["previous_status"]) for row in history], [
            ("做一个骑行动画", "keep", "unverified"),
            ("背景是白天", "flexible", "unverified"),
            ("可以调节速度", "keep", "passed"),
        ])
        self.assertEqual(history[1]["recommendation"]["kind"], "replace")
        self.assertEqual([row["requirement"] for row in changes], ["背景是夜晚", "加上路灯和星星"])
        self.assertEqual(changes[0]["replaces_id"], requirement_id("背景是白天"))
        self.assertIn("背景是夜晚", effective)
        self.assertIn("路灯和星星", effective)

    def test_explicit_retirement_and_unmatched_changes_do_not_relax_other_requirements(self):
        days = [requirement("背景是白天"), requirement("场景是日间")]
        speed = requirement("可以调节速度")
        removal = recommend_changes([*days, speed], "移除调速", {})
        self.assertEqual([row["policy"] for row in removal[0]], ["keep", "keep", "retired"])
        self.assertEqual(removal[0][-1]["recommendation"]["kind"], "retire")
        retired_speed = {"wish_text": "移除调速", "iteration": {
            "requirements": removal[0], "new_requirements": removal[1],
        }}
        self.assertFalse(candidate_interaction_goals(retired_speed, "移除调速", [])["speed"])
        for request in ("想想能否改成夜晚", "如果要改成夜晚，先告诉我", "加上夜间模式", "改成夜晚",
                        "把标题改成「移除调速」", "移除速度滑块", "把调速改成可以调节速度和记忆速度"):
            with self.subTest(request=request):
                history, changes, _ = recommend_changes([*days, speed], request, {})
                self.assertEqual([row["policy"] for row in history], ["keep"] * 3)
                self.assertEqual([row["requirement"] for row in changes], [request])

    def test_manual_keep_cancels_only_the_matching_change(self):
        rows, changes, effective = recommend_changes(
            [requirement("背景是白天"), requirement("可以调节速度")],
            "改成夜晚，加上路灯和星星",
            {requirement_id("背景是白天"): "keep"},
        )
        self.assertEqual(rows[0]["policy"], "keep")
        self.assertEqual(rows[0]["recommendation"]["policy"], "flexible")
        self.assertIn("已按你的选择保留", rows[0]["recommendation"]["reason"])
        self.assertEqual([row["requirement"] for row in changes], ["加上路灯和星星"])
        self.assertEqual(effective, "加上路灯和星星")

    def test_switching_back_restores_a_former_setting_to_required(self):
        rows, changes, _ = recommend_changes(
            [requirement("背景是白天", "flexible"), requirement("背景是夜晚")],
            "改回白天", {},
        )
        self.assertEqual([row["policy"] for row in rows], ["keep", "flexible"])
        self.assertEqual(changes[0]["requirement"], "背景是白天")
        self.assertEqual(changes[0]["replaces_id"], requirement_id("背景是夜晚"))
        rows, changes, effective = recommend_changes(
            [requirement("背景是白天", "flexible"), requirement("背景是夜晚")],
            "改回白天", {requirement_id("背景是白天"): "retired"},
        )
        self.assertEqual([row["policy"] for row in rows], ["retired", "keep"])
        self.assertEqual(changes, [])
        self.assertEqual(effective, "")

    def test_frozen_changes_and_optional_history_use_current_revision_results(self):
        inherited = [requirement("背景是白天", "flexible"), requirement("支持调速"),
                     requirement("支持空格暂停", "retired")]
        snapshot = {"wish_text": "改成夜晚，加上路灯", "iteration": {
            "requirements": inherited, "new_requirements": [{"requirement": "背景是夜晚"}, {"requirement": "加上路灯"}],
        }}
        candidate = SimpleNamespace(node_id="write", attempt_no=1)
        for criteria in ([], ["灯光覆盖道路"]):
            with self.subTest(criteria=criteria):
                writer = SimpleNamespace(input_sources_json=json.dumps([{"planned_requirements": criteria}]))
                checklist = candidate_checklist(snapshot, "完整合成提示", candidate, writer, [])
                self.assertEqual(checklist.items, ["支持调速", *criteria, "背景是夜晚", "加上路灯"])
                self.assertEqual(checklist.optional, ["背景是白天"])
                rows = {row["requirement"]: row for row in build_acceptance(
                    goals=checklist.goals, criteria=checklist.criteria, web={}, historical=checklist.historical,
                    review={"acceptance_results": [evidence(item["requirement"], "failed") for item in inherited]},
                )}
                self.assertFalse(rows["背景是白天"]["regression"])
                self.assertTrue(rows["支持调速"]["regression"])
                self.assertFalse(rows["支持空格暂停"]["regression"])
                self.assertEqual(rows["支持空格暂停"]["status"], "unverified")

    def test_only_selected_lineage_enters_the_next_wish(self):
        def node(name, parent_ids=(), status="active"):
            return SimpleNamespace(candidate_id=name, mission_id="parent", node_id=name, attempt_no=1, status=status,
                                   parent_candidate_ids_json=json.dumps(parent_ids))

        shared = node("shared")
        left = node("left", ["shared"], "merged")
        right = node("right", ["shared"])
        cases = {c.candidate_id: c for c in (shared, left, right)}
        old = [requirement("保留书签"), requirement("夜间主题切换", "retired")]
        snapshot = {"wish_text": "本轮新增控件", "iteration": {"requirements": old}}
        run = SimpleNamespace(snapshot_json=json.dumps(snapshot), target_branch="main")
        mission = SimpleNamespace(repo_root=".", target_branch="main", goal="旧原始愿望")
        store = SimpleNamespace(
            get_mission=lambda _: mission, get_workflow_run=lambda _: run,
            list_workflow_candidates=lambda _: list(cases.values()), get_workflow_candidate=cases.get,
            get_workflow_node_run=lambda *_args, **_kwargs: None,
            workflow_requirements=lambda _: [{"node_id": key, "attempt_no": 1, "request": f"{key} 专属要求"}
                                             for key in cases],
        )
        with patch("nice.core.iteration_requirements._review_data", return_value=(
            {"acceptance_results": [evidence("保留书签"), evidence("left 专属要求")]}, {},
        )):
            default = iteration_requirements(store, "parent")
            alternate = iteration_requirements(store, "parent", "right", {requirement_id("保留书签"): "flexible"})
        self.assertEqual([item["requirement"] for item in default],
                         ["保留书签", "夜间主题切换", "本轮新增控件", "left 专属要求", "shared 专属要求"])
        self.assertEqual([item["requirement"] for item in alternate],
                         ["保留书签", "夜间主题切换", "本轮新增控件", "right 专属要求", "shared 专属要求"])
        self.assertEqual(alternate[0], requirement("保留书签", "flexible"))
        self.assertEqual(alternate[1], requirement("夜间主题切换", "retired"))
        self.assertEqual(alternate[3]["previous_status"], "unverified")
        self.assertNotIn("test_toggle_roundtrip", requirements_prompt(alternate))

    def test_legacy_ancestors_stay_on_the_same_branch_and_omit_unmerged_requirements(self):
        def record(branch, wish, parent=None):
            return SimpleNamespace(target_branch=branch, snapshot_json=json.dumps({"wish_text": wish, "parent_mission_id": parent}))

        runs = {"first": record("side", "别的分支"), "second": record("main", "第二轮", "first"),
                "third": record("main", "第三轮", "second")}
        store = SimpleNamespace(
            get_mission=lambda mid: SimpleNamespace(repo_root=".", target_branch=runs[mid].target_branch, goal="完整旧提示"),
            get_workflow_run=runs.get,
            list_workflow_candidates=lambda _: [SimpleNamespace(status="ready_to_merge")],
        )
        self.assertEqual(iteration_requirements(store, "third"),
                         [requirement("第二轮", status="unverified"), requirement("第三轮", status="unverified")])

    def test_snapshot_policies_stay_visible_without_reusing_previous_evidence(self):
        old = [requirement("支持暂停"), requirement("支持调速", "flexible"), requirement("夜间模式切换", "retired")]
        snapshot = {"wish_text": "缩小顶栏", "iteration": {"requirements": old}}
        candidate = SimpleNamespace(node_id="write", attempt_no=1)
        planned = SimpleNamespace(input_sources_json=json.dumps([{
            "planned_requirements": ["夜间模式切换", "顶栏占用更少空间"],
        }]))
        checklist = candidate_checklist(snapshot, "历史说明包含夜间模式切换和支持调速", candidate, planned, [])
        self.assertEqual(checklist.items, ["支持暂停", "顶栏占用更少空间"])
        self.assertEqual(checklist.optional, ["支持调速"])
        targets = candidate_interaction_goals(snapshot, "历史说明包含夜间模式切换和支持调速", [])
        self.assertTrue(targets["playback"])
        self.assertFalse(targets["theme"])
        self.assertFalse(targets["speed"])

        approval = {"approved": True, "verdict": "REVIEW_PASS"}
        self.assertFalse(enforce_checklist(approval, checklist)["approved"])
        review = {**approval, "acceptance_results": [evidence("支持暂停"), evidence("支持调速", "unverified")]}
        self.assertTrue(enforce_checklist(review, checklist)["approved"])
        rows = {row["requirement"]: row for row in build_acceptance(
            goals=checklist.goals, criteria=checklist.criteria, web={}, historical=checklist.historical,
            review={"acceptance_results": [evidence("支持暂停", "failed"), evidence("夜间模式切换")]},
        )}
        self.assertTrue(rows["支持暂停"]["regression"])
        self.assertEqual(rows["支持调速"]["status"], "unverified")
        self.assertFalse(rows["支持调速"]["evidence"])
        self.assertEqual(rows["夜间模式切换"]["policy"], "retired")
        self.assertFalse(rows["夜间模式切换"]["evidence"])


class TestIterationCandidateReview(unittest.TestCase):
    setUp = fixture.TestWorkflowPhaseC.setUp
    tearDown = fixture.TestWorkflowPhaseC.tearDown

    def _create(self, wish, *, parent=None, inherited=None, mock_mode=True):
        graph = {"format_version": 2, "nodes": [
            fixture._node("write", "execute", "Write", native_model="gpt-6.2-sol", execution_mode="modify_code"),
            fixture._node("verify", "review", "Review", provider="antigravity",
                          native_model="gemini-4-hydrogen", review_target="candidate_diff"),
        ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "verify"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title=wish, prompt=wish, workflow=graph, mock_mode=mock_mode,
            require_acceptance=parent is None, workflow_source="auto_route",
            gate_commands=[("test", [sys.executable, "-c", "pass"])],
            **({"iteration": {"requirements": inherited}, "parent_mission_id": parent, "wish_text": wish}
               if parent else {}),
        )
        return mission

    def _run(self, mission, name, rows):
        async def executor(_mission, spec, _sources, cwd):
            if spec.node_id == "write":
                (cwd / name).write_text("VALUE = 42\n", encoding="utf8")
                return WorkflowNodeExecutionResult(output_text="done")
            candidate, = self.store.list_workflow_candidates(mission.mission_id)
            payload = json.loads(fixture._formal_code_review(candidate).output_text)
            return WorkflowNodeExecutionResult(output_text=json.dumps({**payload, "acceptance_results": rows}))

        return asyncio.run(self.scheduler.run_workflow(mission.mission_id, node_executor=executor))

    def test_merged_receipt_sets_only_baseline_status_and_both_review_paths_retest(self):
        parent = self._create("保留书签")
        result = self._run(parent, "bookmarks.py", [evidence("保留书签")])
        self.assertEqual(result.status, "completed")
        old = iteration_requirements(self.store, parent.mission_id)
        self.assertEqual(old, [requirement("保留书签")])

        child = self._create("增加排序", parent=parent.mission_id, inherited=old)
        run = self._run(child, "sort.py", [evidence("增加排序")])
        self.assertEqual(run.status, "paused_for_human")
        self.assertFalse((self.repo / "sort.py").exists())
        candidate, = self.store.list_workflow_candidates(child.mission_id)
        checks = [row for row in self.store.list_workflow_node_runs(child.mission_id) if row.node_id == "verify"]
        self.assertEqual([row.error_code for row in checks], ["REVIEW_EVIDENCE_RETRY", "REVIEW_UNVERIFIED"])
        self.assertTrue(all(row.candidate_head_sha == candidate.candidate_head_sha for row in checks))

        async def review_with(rows):
            async def review(*_args):
                return {**json.loads(fixture._formal_code_review(candidate).output_text), "acceptance_results": rows}

            return await run_candidate_review(self.store, self.store.get_mission(child.mission_id), run, candidate.candidate_id,
                                              reviewer_provider="antigravity", reviewer_model="gemini-4-hydrogen",
                                              require_sandboxed_gates=False, review_executor=review)

        self.assertEqual(asyncio.run(review_with([])).verdict, "needs_human")
        self.assertEqual(asyncio.run(review_with([evidence("保留书签")])).verdict, "approved")
        precheck = self.scheduler.merge_service.validate_candidate_merge_preconditions(
            child.mission_id, candidate.candidate_id,
        )
        self.assertEqual(precheck["review_evidence"].verdict, "approved")

    def test_segmented_review_collects_fresh_keep_evidence_from_later_part(self):
        parent = self._create("保留书签")
        mission = self._create("修订示例", parent=parent.mission_id, inherited=[requirement("保留书签")], mock_mode=False)
        reviewed = []

        async def write(_mission, spec, _sources, cwd, *, on_before_dispatch, **_kwargs):
            self.assertEqual(spec.node_id, "write")
            on_before_dispatch()
            (cwd / "app.py").write_text("# example sample\n" * 11000 + "# final line\n", encoding="utf8")
            return WorkflowNodeExecutionResult(output_text="edited")

        async def review(_handle, prompt, *, on_before_rpc_send, **_kwargs):
            on_before_rpc_send()
            candidate, = self.store.list_workflow_candidates(mission.mission_id)
            instructions, part = prompt.split("Diff part:\n", 1)
            self.assertIn("保留书签", instructions)
            reviewed.append(part)
            payload = json.loads(fixture._formal_code_review(candidate).output_text)
            payload["part_sha256"] = hashlib.sha256(part.encode()).hexdigest()
            if "# final line" in part:
                payload["acceptance_results"] = [evidence("保留书签")]
            return TurnResult(provider=Provider.ANTIGRAVITY, model_profile=ModelProfileName.CUSTOM,
                              native_session_id="offline", status="completed", text=json.dumps(payload), duration_s=0.1)

        adapter = SimpleNamespace(open_session=AsyncMock(return_value=SimpleNamespace(native_session_id="offline")),
                                  run_turn=AsyncMock(side_effect=review), close=AsyncMock())
        with patch.object(self.scheduler, "_execute_node_with_real_adapter", side_effect=write), \
             patch.object(workflow_candidates, "create_adapter", return_value=adapter):
            run = asyncio.run(self.scheduler.run_workflow(mission.mission_id))
        self.assertEqual(len(reviewed), 2)
        self.assertEqual(run.status, "completed")
        candidate, = self.store.list_workflow_candidates(mission.mission_id)
        self.assertEqual(candidate.status, "merged")
