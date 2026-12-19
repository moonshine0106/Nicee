"""Project aggregation is independent of history pages, duplicate deliveries and branch comparisons."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from nice.core.models import MissionRecord, NodeTelemetryRecord, WorkflowRunRecord
from nice.core.store import NiceStore


class TestProjectBill(unittest.TestCase):
    def test_project_and_lineage_count_attempts_once_without_imputing_tokens(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = NiceStore(Path(tmp) / "history.db")
        self.addCleanup(store.close)
        first = MissionRecord("base", "", "wish", tmp, "repo", "main", "a" * 40, "completed")
        def mission(mid, parent="", **changes):
            current = replace(first, mission_id=mid, **changes)
            store.create_workflow_run(current, WorkflowRunRecord(mid, json.dumps({"parent_mission_id": parent}), "x"), [])
            return current

        mission("base")
        current = mission("new", "base")
        mission("sibling", "base", status="failed")
        mission("different", target_branch="release")
        mission("empty")
        mission("other", repo_common_dir="other")
        mission("plan", status="planner_scope")
        def record(mid, key, observation="unknown", value=None, provider="codex"):
            store.upsert_node_telemetry(NodeTelemetryRecord(key, mid, 1, "dag_node", provider=provider,
                native_session_id="session", native_turn_id=key, duration_s=1.5,
                usage_observation=observation, total_tokens=value))

        record("new", "v1", "observed", 0)
        record("new", "v1", "observed", 0)
        record("base", "initial", "observed", 500)
        record("sibling", "failed", "estimated", 32, "antigravity")
        record("different", "no-usage", "observed", None)
        record("other", "foreign", "observed", 70000)
        record("plan", "planner", "unknown", 1234)
        bill = store.project_bill(current)
        self.assertEqual((bill["current"]["calls"], bill["current"]["measured_tokens"]), (1, 0))
        self.assertEqual((bill["lineage"]["calls"], bill["lineage"]["tasks"]), (2, 2))
        self.assertEqual(bill["lineage"]["measured_tokens"], 500)
        self.assertIsNone(bill["lineage"]["estimated_tokens"])
        self.assertEqual(bill["planning_calls"], 1)
        self.assertEqual(bill["project"], dict(calls=5, covered=4, tasks=5, duration_s=7.5, timed=5,
            measured_tokens=500, estimated_tokens=32, measured=2, estimated=1))
        self.assertEqual({r["provider"]: r["calls"] for r in bill["providers"]}, {"codex": 4, "antigravity": 1})
        self.assertEqual(store.project_bill(store.get_mission("empty"))["current"]["measured_tokens"], None)
