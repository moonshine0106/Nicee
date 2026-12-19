"""A six-round offline replay through the worker, Git worktrees, SQLite and the scheduler.

The default input is entirely local. A manual acceptance run can supply already
generated JavaScript as opaque source text. No supplied program runs in a gate.
"""
import asyncio
import json
import sys
import time
import unittest
from unittest.mock import patch

from nice.adapters.base import MissionError
from nice.core.models import NodeTelemetryRecord
from nice.core.workflow_scheduler import WorkflowNodeExecutionResult
from nice.core.workspace import get_branch_head_sha
import test_iteration_worker as fixture
from test_iteration_routes import _competition


def version_ref(c):
    return {"candidate_id": c.candidate_id, "candidate_head_sha": c.candidate_head_sha}


class SixRoundReplay(unittest.TestCase):
    setUp = fixture.IterationWorkerTests.setUp
    bind = fixture.IterationWorkerTests.bind
    rpc = fixture.IterationWorkerTests.rpc

    async def execute(self, mission, node, sources, cwd):
        if node.kind != "execute":
            return await fixture.IterationWorkerTests.execute(self, mission, node, sources, cwd)
        path = cwd / "ride.js"
        key = ("1A" if node.node_id == "variant_a" else "1B") if self.round == 1 else str(self.round)
        if self.round > 1:
            self.assertEqual(path.read_text("utf8"), self.versions[self.previous]["text"])
        data = self.versions[key]
        path.write_text(data["text"], encoding="utf8")
        self.store.upsert_node_telemetry(NodeTelemetryRecord(
            "writer-" + key, mission.mission_id, mission.owner_generation, "dag_node",
            node_id=node.node_id, provider=data.get("provider", "fixture"),
            duration_s=data.get("sec", 0), native_model=data.get("model", "fixture")))
        return WorkflowNodeExecutionResult(output_text="wrote ride.js")

    def run_sequence(self, versions):
        self.versions = versions
        wishes = ["做一个骑行动画，背景是白天", "改成夜晚，加上路灯和星星", "增加调节速度功能",
                  "增加暂停、继续和重置按钮", "修改人物配色和按钮样式", "增加自动保存速度设置"]
        self.criteria_by_mission = {}
        report = []
        self.previous = ""
        for self.round, wish in enumerate(wishes, 1):
            start = time.monotonic()
            if self.round == 1:
                mission, _ = self.scheduler.create_workflow_mission(
                    repo_root=self.repo, title="骑行", prompt=wish, workflow=_competition(),
                    gate_commands=[("test", [sys.executable, "-c",
                        "from pathlib import Path; assert Path('ride.js').stat().st_size > 0"])],
                    serial=True, require_acceptance=True, mock_mode=True)
                self.mid = mid = mission.mission_id
                self.criteria_by_mission[mid] = ["做一个骑行动画", "背景是白天"]
                route = "competition"
            else:
                parent = self.store.get_mission(mid)
                args = dict(mission_id=mid, owner_generation=parent.owner_generation, request=wish)
                choice = dict(source=version_ref(version), policies={})
                preview = self.rpc("preview_iteration", **args, iteration=choice)
                inherited = {r["requirement"]: r["policy"] for r in preview["requirements"]}
                self.assertEqual(inherited["做一个骑行动画"], "keep")
                self.assertEqual(inherited["背景是白天"], "flexible")
                if self.round >= 3:
                    self.assertEqual(inherited["背景是夜晚"], "keep")
                if self.round >= 4:
                    self.assertEqual(inherited["增加调节速度功能"], "keep")
                route = preview["recommended"]
                with patch.object(self.worker, "_spawn_dag_mission_task") as dispatch:
                    child = self.rpc("continue_wish", **args, iteration=dict(choice, token=preview["token"], route="auto"))
                    dispatch.assert_called_once()
                mid = child["workflow_run"]["mission_id"]
                self.criteria_by_mission[mid] = [r["requirement"] for r in preview["new_requirements"]]
            result = asyncio.run(self.scheduler.run_workflow(mid, node_executor=self.execute))
            nodes = self.store.list_workflow_node_runs(mid)
            self.assertEqual(result.status, "completed", [(n.node_id, n.status, n.error_message) for n in nodes])
            candidates = self.store.list_workflow_candidates(mid)
            self.assertEqual(len(candidates), 2 if self.round == 1 else 1)
            version = next(c for c in candidates if c.node_id == "variant_b" or self.round > 1)
            self.assertEqual(version.status, "ready_to_merge")
            if self.round == 1:
                first = version
                original = candidates
            self.previous = "1B" if self.round == 1 else str(self.round)
            detail = self.rpc("get_mission_detail", mission_id=mid)["workflow_run"]
            active = next(c for c in detail["candidates"] if c["candidate_id"] == version.candidate_id)
            self.assertFalse(any(r.get("regression") for r in active["acceptance"]))
            self.assertTrue(active["ready_to_merge"])
            report.append(dict(round=self.round, route=route, commit=version.candidate_head_sha[:8],
                               nodes=len(nodes), repairs=detail["rework"]["total"],
                               checks=len(active["acceptance"]), duration_s=round(time.monotonic()-start, 2)))
            self.store.close()
            self.bind()

        self.assertEqual(self.store.list_workflow_candidates(self.mid), original)
        self.assertEqual(get_branch_head_sha(self.repo, "main"), self.head)
        self.assertEqual(len(self.rpc("list_missions")["missions"]), 6)
        bill = self.rpc("project_bill", mission_id=mid)
        self.assertEqual(bill["lineage"]["tasks"], 6)
        self.assertEqual(bill["project"]["tasks"], 6)
        self.assertEqual(sum(p["calls"] for p in bill["providers"] if p["provider"] == versions["6"].get("provider", "fixture")), 7)
        def ref(c):
            return dict(version_ref(c), mission_id=c.mission_id)
        diff = self.rpc("version_file_changes", left=ref(first), right=ref(version))
        self.assertEqual(diff, {"changes": [{"path": "ride.js", "status": "M"}], "truncated": False})
        with self.assertRaises(MissionError):
            self.rpc("version_file_changes", left=dict(ref(first), candidate_head_sha=self.head), right=ref(version))
        with self.assertRaises(MissionError):
            self.rpc("version_file_changes", left=dict(ref(first), mission_id=mid), right=ref(version))
        with self.assertRaises(MissionError):
            self.rpc("web_screenshot", mission_id=mid, **dict(version_ref(version), candidate_head_sha=self.head))
        return report, bill

    def test_six_rounds_from_b_preserve_history_and_aggregate_both_variants(self):
        versions = {k: {"text": f"window.version = '{k}'"} for k in ("1A", "1B", "2", "3", "4", "5", "6")}
        self.run_sequence(versions)
