"""Offline proof that checklist state follows a revision from planning through re-review."""
import asyncio
import json
import sys
import unittest
from types import SimpleNamespace

from nice.core.candidate_acceptance import CandidateChecklist, candidate_checklist, enforce_checklist, review_record
from nice.core.rework import ledger
from nice.core.web_preview import interaction_goals, interaction_records
from nice.core.workflow_candidates import run_candidate_review
from nice.core.workflow_scheduler import WorkflowNodeExecutionResult
from nice.desktop_workflow_worker import _serialize_workflow_candidates_dto
from tests import test_workflow_phase_c as fixture


def result(item, status="passed"):
    return {"requirement": item, "status": status, "evidence": "demo.py 的 toggle() 已定义并写入偏好",
            "verification": "核对函数和测试断言"}


class TestChecklistContract(unittest.TestCase):
    def test_criteria_and_additions_bound_to_writer_attempt(self):
        writer = SimpleNamespace(input_sources_json='[{"planned_requirements":["切换主题","主题保持"]}]')
        candidate = SimpleNamespace(node_id="a", attempt_no=2)
        requests = [{"node_id": node, "attempt_no": attempt, "request": text} for node, attempt, text in
                    (("a", 2, "保留书签"), ("b", 1, "别的方案"), ("a", 3, "未来的要求"))]
        checklist = candidate_checklist({"require_acceptance": True}, "阅读器", candidate, writer, requests)
        self.assertEqual(checklist.items, ["切换主题", "主题保持", "保留书签"])
        passed = {"verdict": "REVIEW_PASS", "approved": True,
                  "acceptance_results": [result(s) for s in checklist.items]}
        self.assertTrue(enforce_checklist(passed, checklist)["approved"])
        for rows in ([], [result("切换主题")], [*passed["acceptance_results"], result("主题保持", "failed")],
                     [*passed["acceptance_results"], dict(result("保留书签"), evidence="通过")]):
            self.assertFalse(enforce_checklist(dict(passed, acceptance_results=rows), checklist)["approved"])
        legacy = candidate_checklist({}, "老任务", candidate, None, [])
        self.assertTrue(enforce_checklist({"approved": True}, legacy)["approved"])

    def test_receipt_preserves_json_with_large_evidence(self):
        rows = [dict(result(str(n)), evidence="内容" * 300, verification="验证" * 200) for n in range(40)]
        parsed = {"approved": True, "acceptance_results": rows}
        stored = review_record(json.dumps(parsed), parsed)
        self.assertLessEqual(len(stored), 32000)
        self.assertEqual(len(json.loads(stored)["acceptance_results"]), 40)
        self.assertEqual(len(rows[0]["evidence"]), 600)

    def test_optional_retired_and_suggestions_do_not_require_code_changes(self):
        checklist = CandidateChecklist(["切换主题"], [], True, [
            {"requirement": "沿用蓝色", "policy": "flexible"},
            {"requirement": "展示旧页脚", "policy": "retired"},
        ])
        claims = [result("切换主题"), result("沿用蓝色", "failed"), result("展示旧页脚", "failed")]
        passed = {"verdict": "REVIEW_PASS", "approved": True, "blocking_issues": [],
                  "acceptance_results": claims, "unverified": ["沿用蓝色", "展示旧页脚"]}
        self.assertTrue(enforce_checklist(passed, checklist)["approved"])
        denied = dict(passed, verdict="REVIEW_FAIL", approved=False, blocking_issues=[
            {"requirement": "沿用蓝色"}, {"requirement": "展示旧页脚"},
            {"requirement": "切换主题", "category": "suggestion", "title": "换一种切换动画"},
        ])
        scoped = enforce_checklist(denied, checklist)
        self.assertFalse(scoped["approved"])
        self.assertFalse(scoped["blocking_issues"])
        self.assertTrue(scoped["evidence_retry_items"])
        self.assertNotIn("repair_scope", scoped)

    def test_unproven_failure_requests_evidence_without_repair(self):
        checklist = CandidateChecklist(["切换主题"], [], True)
        scoped = enforce_checklist({"verdict": "REVIEW_FAIL", "approved": False, "blocking_issues": [
            {"id": "theme-1", "requirement": "切换主题", "title": "可能失效", "impact": "主题图标可能无响应",
             "evidence": "待调查", "verification": "unknown"},
        ]}, checklist)
        self.assertEqual(scoped["reason"], "REVIEW_UNVERIFIED")
        self.assertEqual(scoped["evidence_retry_items"], ["切换主题"])
        self.assertNotIn("repair_scope", scoped)

    def test_web_targets_and_evidence_are_bounded(self):
        checks = interaction_goals("夜间模式开关，刷新后记住主题。动画支持暂停和调速。")
        self.assertTrue(all(checks[k] for k in ("theme", "persistTheme", "animation", "playback", "speed")))
        self.assertFalse(interaction_goals("无需调速，不要播放按钮")["speed"])
        self.assertFalse(interaction_goals("加主题切换")["persistTheme"])
        rows = interaction_records([None, {"kind": "custom"}, {"kind": "speed", "status": "passed"},
                                    {"kind": "theme", "label": "x" * 500, "status": "unverified",
                                     "detail": "token=abcde"}])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "unverified")
        self.assertEqual(len(rows[1]["label"]), 300)
        self.assertNotIn("abcde", rows[1]["detail"])


class TestChecklistDelivery(unittest.TestCase):
    setUp = fixture.TestWorkflowPhaseC.setUp
    tearDown = fixture.TestWorkflowPhaseC.tearDown

    def _missing_evidence(self, auto_rework=False, provide_on_retry=False):
        graph = {"format_version": 2, "nodes": [
            fixture._node("write", "execute", "Write", native_model="gpt-6.2-sol", execution_mode="modify_code"),
            {**fixture._node("verify", "review", "Review", provider="antigravity",
                            native_model="gemini-4-hydrogen", review_target="candidate_diff"),
             "auto_rework": auto_rework},
        ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "verify"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Theme", prompt="切换主题", workflow=graph, mock_mode=True,
            require_acceptance=True, workflow_source="auto_route", gate_commands=[("test", [sys.executable, "-c", "pass"])],
        )
        mid = mission.mission_id

        async def execute(m, spec, sources, cwd):
            if spec.node_id == "write":
                (cwd / "demo.py").write_text("def toggle(dark): return not dark\n", encoding="utf8")
                return WorkflowNodeExecutionResult(output_text="done")
            candidate, = self.store.list_workflow_candidates(mid)
            if provide_on_retry and any(src.get("kind") == "review_evidence" for src in sources):
                self.assertTrue((cwd / "demo.py").exists())
                payload = json.loads(fixture._formal_code_review(candidate).output_text)
                payload["acceptance_results"] = [result("切换主题")]
                return WorkflowNodeExecutionResult(output_text=json.dumps(payload))
            return fixture._formal_code_review(candidate)

        run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        candidate, = self.store.list_workflow_candidates(mid)
        if provide_on_retry:
            self.assertEqual(run.status, "completed")
            self.assertEqual(candidate.status, "merged")
            return self.store.get_mission(mid), run, candidate
        self.assertEqual(run.status, "paused_for_human")
        self.assertFalse((self.repo / "demo.py").exists())
        node = self.store.get_workflow_node_run(mid, "verify", attempt_no=2 if auto_rework else 1)
        self.assertEqual(node.error_code, "REVIEW_UNVERIFIED")
        return self.store.get_mission(mid), run, candidate

    def test_auto_evidence_retry_stops_after_one_read_only_turn(self):
        mission, run, candidate = self._missing_evidence(auto_rework=True)
        rows = self.store.list_workflow_node_runs(mission.mission_id)
        reviews = [row for row in rows if row.kind == "review"]
        self.assertEqual([row.error_code for row in reviews], ["REVIEW_EVIDENCE_RETRY", "REVIEW_UNVERIFIED"])
        self.assertTrue(all(row.candidate_head_sha == candidate.candidate_head_sha for row in reviews))
        self.assertEqual(sum(row.kind == "execute" for row in rows), 1)
        book = ledger(rows, json.loads(run.snapshot_json)["rework_limits"])
        self.assertEqual((book["review"], book["total"]), (1, 1))
        self.assertEqual(book["entries"][0]["evidence_head"], candidate.candidate_head_sha)

    def test_auto_evidence_can_complete_without_new_code_or_gate_attempt(self):
        mission, _, candidate = self._missing_evidence(auto_rework=True, provide_on_retry=True)
        rows = self.store.list_workflow_node_runs(mission.mission_id)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(self.store.list_workflow_candidate_gates(candidate.candidate_id)), 1)

    def test_targeted_repair_rechecks_gates_and_stops_on_same_blocker(self):
        graph = {"format_version": 2, "nodes": [
            fixture._node("write", "execute", "Write", native_model="gpt-6.2-sol", execution_mode="modify_code"),
            fixture._node("verify", "review", "Review", provider="antigravity",
                          native_model="gemini-4-hydrogen", review_target="candidate_diff"),
        ], "edges": [{"edge_id": "check", "source_node_id": "write", "target_node_id": "verify"}]}
        mission, _ = self.scheduler.create_workflow_mission(
            repo_root=self.repo, title="Theme", prompt="切换主题", workflow=graph, mock_mode=True,
            require_acceptance=True, workflow_source="auto_route", gate_commands=[("test", [sys.executable, "-c", "pass"])],
        )
        mid = mission.mission_id
        defect = {"id": "theme-1", "title": "切换未保存", "requirement": "切换主题", "impact": "刷新后主题丢失",
                  "evidence": "刷新后页面从暗色恢复为亮色", "verification": "打开网页，切换暗色并刷新"}
        writes = []
        reviewed = []

        async def execute(_mission, spec, sources, cwd):
            if spec.node_id == "write":
                writes.append(len(writes) + 1)
                feedback = [src for src in sources if src.get("kind") == "review_feedback"]
                if feedback:
                    self.assertEqual(json.loads(feedback[-1]["output_text"]), {"blocking_issues": [defect]})
                (cwd / "demo.py").write_text(f"round_number = {writes[-1]}\n", encoding="utf8")
                return WorkflowNodeExecutionResult(output_text="done")
            candidate = next(c for c in self.store.list_workflow_candidates(mid) if c.attempt_no == writes[-1])
            self.assertTrue(self.store.list_workflow_candidate_gates(candidate.candidate_id))
            reviewed.append(candidate.candidate_head_sha)
            payload = json.loads(fixture._formal_code_review(candidate).output_text)
            payload.update(verdict="REVIEW_FAIL", approved=False, blocking_issues=[defect],
                           unverified=["刷新是否影响阅读进度"], suggestions=["可以换更细的字体"])
            return WorkflowNodeExecutionResult(output_text=json.dumps(payload))

        run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        self.assertEqual(run.status, "paused_for_human")
        self.assertEqual(writes, [1, 2])
        self.assertEqual(len(set(reviewed)), 2)
        current = self.store.get_workflow_node_run(mid, "verify", attempt_no=2)
        self.assertEqual(current.error_code, "REVIEW_REWORK_NON_CONVERGENT")
        self.assertFalse((self.repo / "demo.py").exists())

    def test_retry_only_rechecks_existing_candidate(self):
        mission, run, candidate = self._missing_evidence()
        mid = mission.mission_id
        before = self.store.list_workflow_candidate_gates(candidate.candidate_id)
        resumed = self.scheduler.confirm_node_checkpoint(
            mid, "verify", action="continue", expected_generation=mission.owner_generation, expected_attempt_no=1,
        )
        self.assertTrue(resumed["should_resume"])
        self.assertFalse((self.repo / "demo.py").exists())
        self.assertEqual(self.store.get_workflow_node_run(mid, "verify").status, "ready")

        async def retry(m, spec, sources, cwd):
            self.assertEqual(spec.node_id, "verify")
            payload = json.loads(fixture._formal_code_review(candidate).output_text)
            payload["acceptance_results"] = [result("切换主题")]
            return WorkflowNodeExecutionResult(output_text=json.dumps(payload))

        done = asyncio.run(self.scheduler.run_workflow(mid, node_executor=retry))
        self.assertEqual(done.status, "completed")
        self.assertEqual(self.store.list_workflow_candidate_gates(candidate.candidate_id), before)
        self.assertEqual(self.store.get_workflow_candidate(candidate.candidate_id).status, "merged")

    def test_empty_approval_cannot_land_then_manual_evidence_is_revision_bound(self):
        mission, run, candidate = self._missing_evidence()

        def dto():
            return _serialize_workflow_candidates_dto(self.store, mission, run)[0]
        self.assertFalse(dto()["ready_to_merge"])
        self.assertEqual(dto()["acceptance"][0]["status"], "unverified")

        async def verify(*args):
            payload = json.loads(fixture._formal_code_review(candidate).output_text)
            payload["acceptance_results"] = [result("切换主题")]
            return payload

        review = asyncio.run(run_candidate_review(
            self.store, mission, run, candidate.candidate_id, reviewer_provider="antigravity",
            reviewer_model="gemini-4-hydrogen", require_sandboxed_gates=False, review_executor=verify,
        ))
        self.assertEqual(review.verdict, "approved")
        self.assertTrue(dto()["ready_to_merge"])
        self.assertEqual(dto()["acceptance"][0]["status"], "passed")
        self.store.invalidate_workflow_candidate_reviews(candidate.candidate_id, reason="测试命令已变化")
        self.assertEqual(dto()["acceptance"][0]["status"], "unverified")
        self.assertFalse(dto()["ready_to_merge"])
