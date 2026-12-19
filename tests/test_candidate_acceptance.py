"""Offline proof that checklist state follows a revision from planning through re-review."""
import asyncio
import json
import sys
import unittest
from types import SimpleNamespace

from nice.core.candidate_acceptance import candidate_checklist, enforce_checklist, review_record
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

    def _missing_evidence(self):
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

        async def execute(m, spec, sources, cwd):
            if spec.node_id == "write":
                (cwd / "demo.py").write_text("def toggle(dark): return not dark\n", encoding="utf8")
                return WorkflowNodeExecutionResult(output_text="done")
            candidate, = self.store.list_workflow_candidates(mid)
            return fixture._formal_code_review(candidate)

        run = asyncio.run(self.scheduler.run_workflow(mid, node_executor=execute))
        self.assertEqual(run.status, "paused_for_human")
        candidate, = self.store.list_workflow_candidates(mid)
        self.assertFalse((self.repo / "demo.py").exists())
        node = self.store.get_workflow_node_run(mid, "verify")
        self.assertEqual(node.error_code, "REVIEW_UNVERIFIED")
        return self.store.get_mission(mid), run, candidate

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
