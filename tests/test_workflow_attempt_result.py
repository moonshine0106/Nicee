"""Offline parity checks at the boundary between an executor and the DAG scheduler."""

from dataclasses import replace
import hashlib
import json
import unittest

from nice.core.workflow_attempt_result import classify_node_attempt_output
from nice.core.workflow_graph import WorkflowNodeModel, WorkflowNodeSpec
from nice.core.workflow_scheduler import WorkflowNodeExecutionResult


class TestWorkflowAttemptResult(unittest.TestCase):
    plan = WorkflowNodeSpec("plan", "plan", "Plan", WorkflowNodeModel("antigravity", "a", "high"))
    review = WorkflowNodeSpec("review", "review", "Review", WorkflowNodeModel("codex", "b", "high"))
    plan_text = '{"declared_protected_paths":["example.txt"]}'

    def classify(self, raw, spec=None, *, plans=(), gate=False):
        return classify_node_attempt_output(
            raw, spec=spec or self.plan,
            sources=[{"source_node_id": "plan", "kind": "plan", "output_text": text} for text in plans],
            node_by_id={"plan": self.plan}, mission_goal="summarize", has_plan_gate=gate,
        )

    def proof(self, plan_text, verdict="APPROVED"):
        return json.dumps({
            "verdict": verdict, "canonical_plan_sha256": hashlib.sha256(plan_text.encode()).hexdigest(),
            "blocking_issues": [], "p0_count": 0, "p1_count": 0, "summary": "ok",
        })

    def test_executor_shapes_and_session_metadata(self):
        raw = WorkflowNodeExecutionResult("password=example-value", {"n": 1}, native_session_id="s",
                                         session_resumed=True, clean_side_effect_free=False)
        result, checkpoint = self.classify(raw)
        self.assertEqual(result, replace(raw, output_text="password=[REDACTED]"))
        self.assertFalse(checkpoint)
        self.assertEqual(raw.output_text, "password=example-value")
        result, _ = self.classify({"output_text": "ok", "output_json": {"n": 2},
                                   "review_verdict": "REVIEW_PASS", "native_session_id": "r"}, self.review)
        self.assertEqual(result, WorkflowNodeExecutionResult("ok", {"n": 2}, "approved", "r"))
        result, _ = self.classify("plain\n text")
        self.assertEqual(result, WorkflowNodeExecutionResult("plain\n text", {"summary": "plain text"}))
        result, _ = self.classify({"summary": "中文"})
        self.assertEqual(result, WorkflowNodeExecutionResult('{"summary": "中文"}', {"summary": "中文"}))

    def test_ordinary_review_fallback_and_metadata_precedence(self):
        raw = WorkflowNodeExecutionResult('{"verdict":"NEEDS_REVISION","findings":["typo"]}',
                                         {"summary": "executor summary"}, native_session_id="s")
        result, checkpoint = self.classify(raw, self.review)
        self.assertEqual(result.review_verdict, "changes_requested")
        self.assertEqual(result.output_json["summary"], "executor summary")
        self.assertEqual(result.output_json["findings"][0]["title"], "typo")
        self.assertEqual(result.native_session_id, "s")
        self.assertFalse(checkpoint)
        unknown, _ = self.classify("no structured verdict", self.review)
        self.assertEqual(unknown.review_verdict, "needs_human")

    def test_gate_and_rework_review_bind_exact_plan_and_provider(self):
        spec = replace(self.review, review_target="plan")
        proof = self.proof(self.plan_text)
        for raw, review, plans, gate, verdict, reason, checkpoint in (
            (proof, spec, [self.plan_text], True, "approved", None, True),
            (self.proof("{}"), spec, ["{}"], True, "approved", None, False),
            (self.proof(self.plan_text, "NEEDS_REVISION"), spec, [self.plan_text], True, "changes_requested", None, False),
            (proof, spec, [], True, "needs_human", "PLAN_REVIEW_INPUT_MISSING", False),
            (proof, spec, ["{}"], True, "needs_human", "PLAN_REVIEW_HASH_MISMATCH", False),
            (proof, replace(spec, model=self.plan.model), [self.plan_text], True,
             "needs_human", "INDEPENDENT_REVIEWER_UNAVAILABLE", False),
            (proof, replace(spec, rework_target_node_id="plan"), [self.plan_text], False, "approved", None, False),
        ):
            with self.subTest(raw=raw, reviewer=review.model.provider, plans=plans, gate=gate):
                result, actual_checkpoint = self.classify(raw, review, plans=plans, gate=gate)
                self.assertEqual((result.review_verdict, result.output_json.get("reason"), actual_checkpoint),
                                 (verdict, reason, checkpoint))
