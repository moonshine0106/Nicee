"""Offline persisted evidence through the desktop get_mission_detail RPC."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nice.core.models import (
    MissionRecord, NodeTelemetryRecord, QualityGateResult, WorkflowCandidateGateRecord,
    WorkflowCandidateRecord, WorkflowRunRecord,
)
from nice.core.store import NiceStore
from nice.desktop_workflow_worker import WorkflowWorkerServer


class TaskBillProjectionTests(unittest.TestCase):
    def test_closed_mission_only_bound_positive_timings_and_distinct_executions(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = NiceStore(Path(tmp) / "nice.db")
        self.addCleanup(store.close)
        worker = WorkflowWorkerServer(in_stream=BytesIO(), out_stream=BytesIO(), enable_live_discovery=False)
        for mid, state in [("closed", "completed"), ("other", "failed"), ("open", "running")]:
            m = MissionRecord(mid, mid, "goal", "/repo", "/repo/.git", "main", "base", state)
            store.create_workflow_run(m, WorkflowRunRecord(mid, "{}", "hash", status=state), [])
            store.create_workflow_candidate(WorkflowCandidateRecord(
                f"c-{mid}", mid, "worker", "branch", "/wt", "base", "base", "head", "diff",
            ))
        tel = NodeTelemetryRecord("t1", "closed", 1, "dag_node", node_id="execute", provider="codex",
                                  duration_s=1.5, usage_observation="observed", total_tokens=9)
        store.upsert_node_telemetry(tel)
        store.upsert_node_telemetry(replace(tel, id="t2", attempt_no=2, duration_s=0.0,
                                            usage_observation="unknown", total_tokens=None))
        gate = WorkflowCandidateGateRecord(
            "receipt", "closed", "c-closed", "g0", 0, '["test"]', "argv", "commands",
            "head", False, 1, "sandbox", True, "deny", True, True, status="invalidated",
        )
        q = QualityGateResult("gate", "head", False, "test", 1, "test failed", gate_id="g0",
                              task_id="wfc_c-closed", duration_s=2.25)
        store.record_quality_gate(q)
        for ev_id, gate_id in [("old", "g0"), ("dup", "g0"), ("missing", "g1"), ("wrong-task", "g2"),
                               ("wrong-sha", "g3"), ("zero", "g4")]:
            store.add_workflow_candidate_gate(replace(gate, gate_evidence_id=ev_id, gate_id=gate_id))
        store.record_quality_gate(replace(q, gate_id="g2", task_id="wfc_c-other", duration_s=999.0))
        store.record_quality_gate(replace(q, gate_id="g3", commit_sha="unrelated", duration_s=999.0))
        store.record_quality_gate(replace(q, gate_id="g4", duration_s=0.0))
        with patch.object(worker, "_require_bound", return_value=(store, None)):
            def detail(mid):
                return worker._handle_request(1, "get_mission_detail", {"mission_id": mid})["telemetry_summary"]
            got = detail("closed")
            self.assertEqual(got["gate_timing"], dict(record_count=5, timed_count=1, duration_s=2.25))
            row, = got["by_provider"]
            self.assertEqual([row[k] for k in ("call_count", "observed_call_count", "unknown_call_count",
                                              "timed_call_count", "total_duration_s")], [2, 1, 1, 1, 1.5])
            self.assertEqual(detail("other")["gate_timing"], dict(record_count=0, timed_count=0, duration_s=None))
            self.assertNotIn("gate_timing", detail("open"))
