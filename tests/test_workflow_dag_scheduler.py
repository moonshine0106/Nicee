"""Phase 3B tests for DAG validator, SQLite v8->v9 migration, WorkflowDagScheduler, and Worker RPC."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from nice.adapters.base import AdapterApprovalRequest, MissionError
from nice.config import ModelProfileName, Provider
from nice.core.approval import ApprovalBroker
from nice.core.models import ApprovalRecord, MissionRecord
from nice.core.store import NiceStore, _SCHEMA_VERSION, probe_sqlite_schema_version_zero_mutation
from nice.core.workflow_graph import (
    WorkflowNodeSpec,
    compute_downstream_nodes,
    compute_topological_order,
    parse_and_validate_workflow_graph,
)
from nice.core.workflow_scheduler import (
    WorkflowDagScheduler,
    WorkflowNodeExecutionResult,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Nice Test")
    _git(repo, "config", "user.email", "test@nice.local")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _node(
    node_id: str,
    kind: str,
    title: str,
    *,
    provider: str = "antigravity",
    native_model: str = "gemini-4-neon",
    reasoning_level: str = "high",
    instructions: str = "",
    execution_mode: str | None = None,
    review_target: str | None = None,
    x: int = 32,
    y: int = 64,
) -> dict:
    out: dict = {
        "node_id": node_id,
        "kind": kind,
        "title": title,
        "model": {
            "provider": provider,
            "native_model": native_model,
            "reasoning_level": reasoning_level,
        },
        "instructions": instructions,
        "position": {"x": x, "y": y},
    }
    if execution_mode is not None:
        out["execution_mode"] = execution_mode
    if review_target is not None:
        out["review_target"] = review_target
    return out


class TestWorkflowDagScheduler(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="nice_dag_test_"))
        self.repo = self.root / "repo"
        self.base_sha = _init_git_repo(self.repo)
        self.db_path = self.root / "nice.db"
        self.store = NiceStore(self.db_path)

    def tearDown(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass
        shutil.rmtree(self.root, ignore_errors=True)

    def test_validator_rejects_cycles_dangling_and_intent_mismatch(self) -> None:
        # Cycle detection returns exact cycle node_ids & edge_ids
        cyclic = {
            "format_version": 2,
            "nodes": [
                _node("n1", "plan", "规划"),
                _node("n2", "review", "审阅", review_target="plan"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "n1", "target_node_id": "n2"},
                {"edge_id": "e2", "source_node_id": "n2", "target_node_id": "n1"},
            ],
        }
        with self.assertRaises(MissionError) as ctx:
            parse_and_validate_workflow_graph(cyclic)
        self.assertEqual(ctx.exception.code, "INVALID_WORKFLOW_GRAPH")
        self.assertIn("e1", ctx.exception.details["edge_ids"])
        self.assertIn("e2", ctx.exception.details["edge_ids"])

        # Execute without execution_mode must fail closed (never coerce)
        bad_exec = {
            "format_version": 2,
            "nodes": [_node("n1", "execute", "执行")],
            "edges": [],
        }
        with self.assertRaises(MissionError):
            parse_and_validate_workflow_graph(bad_exec)

        # Plan with stray review_target must fail closed
        bad_plan = {
            "format_version": 2,
            "nodes": [_node("n1", "plan", "规划", review_target="plan")],
            "edges": [],
        }
        with self.assertRaises(MissionError):
            parse_and_validate_workflow_graph(bad_plan)

        # Valid DAG topology helpers
        valid = parse_and_validate_workflow_graph(
            {
                "format_version": 2,
                "nodes": [
                    _node("p", "plan", "规划"),
                    _node("r1", "review", "审阅 A", review_target="plan"),
                    _node("s", "summarize", "汇总"),
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "p", "target_node_id": "r1"},
                    {"edge_id": "e2", "source_node_id": "r1", "target_node_id": "s"},
                ],
            }
        )
        self.assertEqual(compute_topological_order(valid), ["p", "r1", "s"])
        self.assertEqual(compute_downstream_nodes(valid, "p"), ["r1", "s"])

    def test_project_context_reader_summary_and_isolation(self):
        from nice.core.project_context import project_notes
        graph = {"format_version": 2, "nodes": [
            _node("p", "plan", "规划"),
            _node("parallel", "execute", "并行", execution_mode="answer"),
            _node("x", "execute", "回答", provider="codex", native_model="gpt-6.2-sol", execution_mode="answer"),
        ], "edges": [{"edge_id": "e", "source_node_id": "p", "target_node_id": "x"}]}
        files = [{"name": "说明.txt", "mime": "text/plain", "data": base64.b64encode("附件原文".encode()).decode()},
                 {"name": "截图.png", "mime": "image/png",
                  "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}]
        self.store.project_notes(self.repo / ".git", project_notes({"preferences": "原来用浅色"}))
        self.assertFalse(self.store.project_notes(self.root / "another" / ".git"))
        sched = WorkflowDagScheduler(store=self.store)
        args = dict(repo_root=self.repo, title="输入", prompt="这次用深色", workflow=graph, serial=True)
        with self.assertRaises(MissionError) as error:
            sched.create_workflow_mission(**args, attachments=[dict(files[0], data="?!")])
        self.assertEqual(error.exception.code, "INVALID_ATTACHMENT")
        mission, run = sched.create_workflow_mission(**args, attachments=files)
        self.assertNotIn(files[1]["data"], run.snapshot_json)
        self.assertNotIn("附件原文", run.snapshot_json)
        seen = {}

        async def execute(m, node, sources, cwd):
            seen[node.node_id] = m.goal
            return WorkflowNodeExecutionResult(output_text='{"attachment_summary":"深色菜单"}',
                                               output_json={"summary": "普通摘要"})

        result = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=execute))
        self.assertEqual(result.status, "completed")
        self.assertIn("附件原文", seen["p"])
        self.assertIn("截图.png", seen["p"])
        self.assertIn("原来用浅色", seen["x"])
        self.assertIn("本次用户要求优先", seen["x"])
        self.assertIn("这次用深色", seen["x"])
        self.assertIn("深色菜单", seen["x"])
        self.assertIn("深色菜单", seen["parallel"])
        self.assertNotIn("附件原文", seen["parallel"])
        self.assertNotIn("附件原文", seen["x"])
        self.assertEqual(self.store.get_mission(mission.mission_id).goal, "这次用深色")

    def test_project_context_unreadable_stops_reader(self):
        sched = WorkflowDagScheduler(store=self.store)
        files = [{"name": "图.jpg", "mime": "image/jpeg", "data": "/9j/AA=="}]
        graph = {"format_version": 2, "nodes": [_node("p", "plan", "规划")], "edges": []}
        args = dict(repo_root=self.repo, title="输入", prompt="根据图片回答", attachments=files)
        with self.assertRaises(MissionError) as error:
            sched.create_workflow_mission(**args, workflow=dict(graph, nodes=[_node("s", "summarize", "总结")]))
        self.assertEqual(error.exception.code, "ATTACHMENT_UNREADABLE")
        mission, _ = sched.create_workflow_mission(**args, workflow=graph)

        async def unreadable(*_):
            return WorkflowNodeExecutionResult(output_text="ATTACHMENT_UNREADABLE", output_json={})

        result = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=unreadable))
        self.assertNotEqual(result.status, "completed")
        self.assertEqual(self.store.list_latest_workflow_node_runs(mission.mission_id)[0].error_code,
                         "ATTACHMENT_UNREADABLE")

    def test_queue_waits_for_candidate_operations_before_reading_branch(self):
        from unittest.mock import Mock
        from nice.desktop_workflow_worker import WorkflowWorkerServer

        worker, store, pending = Mock(), Mock(), Mock()
        worker._require_bound.return_value = store, Mock()
        worker._mission_tasks = {}
        worker._candidate_tasks = {"parent": {pending}}
        pending.done.return_value = False
        store.queue_front.return_value = "next"
        store.dependency.return_value = {"mission_id": "parent", "status": "completed"}
        WorkflowWorkerServer._advance_queue(worker)
        with self.assertRaises(MissionError) as error:
            WorkflowWorkerServer._advance_queue(worker, "next")
        self.assertEqual(error.exception.code, "QUEUE_BUSY")
        store.get_mission.assert_not_called()
        store.claim_queued.assert_not_called()

    def test_project_queue_worker_claims_new_tip_and_requires_decision_on_failure(self):
        graph = {"format_version": 2, "nodes": [_node("p", "plan", "规划")], "edges": []}
        sched = WorkflowDagScheduler(store=self.store)
        first, _ = sched.create_workflow_mission(repo_root=self.repo, title="前置", prompt="准备",
                                                 workflow=graph, serial=True, mock_mode=True)
        proc, rpc = self._spawn_worker_rpc(self.db_path)
        bound = {"repo_path": str(self.repo), "workspace_handle": "ws"}
        params = dict(bound, workflow=graph, gate_commands=[], mock_mode=True)

        def call(method, **data):
            response, _ = rpc(15, method, data)
            self.assertTrue(response["ok"], response.get("error"))
            return response["result"]

        def wait_completed(mid):
            for _ in range(120):
                status = self.store.get_workflow_run(mid).status
                if status == "completed":
                    return
                if status == "failed":
                    break
                time.sleep(.1)
            self.fail(str(call("get_mission_detail", mission_id=mid)["workflow_run"]["nodes"])[:1800])

        try:
            call("bind_workspace", **bound)
            second = call("start_mission", **params, goal="第二个", attachments=[
                {"name": "说明.txt", "mime": "text/plain", "data": "cHJpdmF0ZQ=="}])
            mid = second["summary"]["mission_id"]
            self.assertEqual(second["summary"]["status"], "queued")
            self.assertEqual(second["workflow_run"]["dependency"]["mission_id"], first.mission_id)
            self.assertFalse(self.store.get_mission(mid).base_commit_sha)
            third = call("start_mission", **params, goal="第三个")
            last = third["summary"]["mission_id"]
            self.assertEqual(third["workflow_run"]["dependency"]["mission_id"], mid)
            call("project_notes", **bound, notes={"tests": "本地测试"})
            self.assertFalse(rpc(16, "project_notes", dict(bound, workspace_handle="old", notes={}))[0]["ok"])
            self.assertEqual(call("project_notes", **bound)["notes"]["tests"], "本地测试")
            _git(self.repo, "commit", "--allow-empty", "-m", "delivery")
            sha = _git(self.repo, "rev-parse", "HEAD")
            self.store.update_workflow_run_status(first.mission_id, "failed")
            time.sleep(1.25)
            self.assertEqual(self.store.dependency(mid)["status"], "failed")
            self.assertFalse(rpc(17, "advance_queue", dict(bound, mission_id=last))[0]["ok"])
            call("advance_queue", **bound, mission_id=mid)
            wait_completed(mid)
            wait_completed(last)
            result = call("get_mission_detail", mission_id=mid)
            self.assertNotIn("private", json.dumps(result))
            self.assertIn("summary", result["workflow_run"]["inputs"])
            for task in (mid, last):
                self.assertEqual(self.store.get_mission(task).base_commit_sha, sha)
                snap = json.loads(self.store.get_workflow_run(task).snapshot_json)
                self.assertEqual(snap["project_notes"]["tests"], "本地测试")
                self.assertEqual(snap["base_commit_sha"], sha)
        finally:
            self._close_worker(proc, rpc)

    def test_single_node_execute_answer_completes_and_persists(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node(
                    "exec_only",
                    "execute",
                    "快速问答",
                    native_model="gemini-4-hydrogen",
                    reasoning_level="medium",
                    execution_mode="answer",
                )
            ],
            "edges": [],
        }
        sched = WorkflowDagScheduler(store=self.store)
        mission, wf_run = sched.create_workflow_mission(
            repo_root=self.repo,
            title="Single Node",
            prompt="解释当前仓库结构",
            workflow=graph,
            target_branch="main",
            mock_mode=False,
        )
        self.assertEqual(wf_run.status, "running")

        async def _mock_exec(m, node, sources, cwd):
            self.assertEqual(sources, [])
            return WorkflowNodeExecutionResult(output_text="单节点回答结果", output_json={"ok": True})

        res = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_mock_exec))
        self.assertEqual(res.status, "completed")
        nodes = self.store.list_workflow_node_runs(mission.mission_id)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].status, "completed")
        self.assertEqual(nodes[0].output_text, "单节点回答结果")
        self.assertEqual(self.store.get_mission(mission.mission_id).status, "completed")

    def test_serial_duplicate_kind_reviews_carry_provenance(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("rev_1", "review", "审阅 1", provider="codex", native_model="gpt-6.2-sol", review_target="auto"),
                _node("rev_2", "review", "审阅 2", provider="codex", native_model="gpt-6.2-sol", review_target="review_feedback"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "rev_1", "target_node_id": "rev_2"}],
        }
        order: list[str] = []
        captured_sources: dict[str, list[dict]] = {}

        async def _exec(m, node, sources, cwd):
            order.append(node.node_id)
            captured_sources[node.node_id] = sources
            if node.node_id == "rev_1":
                return WorkflowNodeExecutionResult(
                    output_text="审阅 1 发现边界遗漏",
                    review_verdict="changes_requested",
                    output_json={"verdict": "changes_requested"},
                )
            return WorkflowNodeExecutionResult(
                output_text="审阅 2 复核完成",
                review_verdict="approved",
                output_json={"verdict": "approved"},
            )

        sched = WorkflowDagScheduler(store=self.store)
        mission, _ = sched.create_workflow_mission(
            repo_root=self.repo, title="Serial Reviews", prompt="双审阅串行", workflow=graph
        )
        res = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
        self.assertEqual(res.status, "completed")
        self.assertEqual(order, ["rev_1", "rev_2"])
        self.assertEqual(len(captured_sources["rev_2"]), 1)
        src = captured_sources["rev_2"][0]
        self.assertEqual(src["source_node_id"], "rev_1")
        self.assertEqual(src["title"], "审阅 1")
        self.assertEqual(src["review_verdict"], "changes_requested")
        self.assertIn("边界遗漏", src["output_text"])

    def test_parallel_branches_concurrency_cap_2_and_fan_in_join(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("plan", "plan", "规划"),
                _node("rev_a", "review", "审阅 A", review_target="plan"),
                _node("rev_b", "review", "审阅 B", review_target="plan"),
                _node("rev_c", "review", "审阅 C", review_target="plan"),
                _node("sum", "summarize", "汇总"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "plan", "target_node_id": "rev_a"},
                {"edge_id": "e2", "source_node_id": "plan", "target_node_id": "rev_b"},
                {"edge_id": "e3", "source_node_id": "plan", "target_node_id": "rev_c"},
                {"edge_id": "e4", "source_node_id": "rev_a", "target_node_id": "sum"},
                {"edge_id": "e5", "source_node_id": "rev_b", "target_node_id": "sum"},
                {"edge_id": "e6", "source_node_id": "rev_c", "target_node_id": "sum"},
            ],
        }

        sched = WorkflowDagScheduler(store=self.store)
        mission, _ = sched.create_workflow_mission(
            repo_root=self.repo, title="Fanout Join", prompt="并行审阅汇合", workflow=graph, max_concurrency=2
        )

        active_count = 0
        max_observed_active = 0
        two_reviews_running = asyncio.Event()
        release_reviews = asyncio.Event()
        queued_check_done = False
        sum_sources: list[dict] = []

        async def _run_test() -> None:
            nonlocal active_count, max_observed_active, queued_check_done, sum_sources

            async def _exec(m, node, sources, cwd):
                nonlocal active_count, max_observed_active, queued_check_done, sum_sources
                active_count += 1
                max_observed_active = max(max_observed_active, active_count)
                try:
                    if node.node_id in ("rev_a", "rev_b", "rev_c"):
                        if active_count == 2:
                            two_reviews_running.set()
                        await release_reviews.wait()
                    if node.node_id == "sum":
                        sum_sources = sources
                    return WorkflowNodeExecutionResult(
                        output_text=f"{node.title} 输出",
                        review_verdict="approved" if node.kind == "review" else None,
                    )
                finally:
                    active_count -= 1

            task = asyncio.create_task(sched.run_workflow(mission.mission_id, node_executor=_exec))
            await asyncio.wait_for(two_reviews_running.wait(), timeout=5.0)
            # While rev_a and rev_b are running, rev_c MUST remain queued in `ready`!
            rows = {nr.node_id: nr.status for nr in self.store.list_workflow_node_runs(mission.mission_id)}
            running_revs = [k for k in ("rev_a", "rev_b", "rev_c") if rows[k] == "running"]
            ready_revs = [k for k in ("rev_a", "rev_b", "rev_c") if rows[k] == "ready"]
            self.assertEqual(len(running_revs), 2)
            self.assertEqual(len(ready_revs), 1)
            self.assertEqual(rows["sum"], "pending")
            queued_check_done = True
            release_reviews.set()
            res = await task
            self.assertEqual(res.status, "completed")

        asyncio.run(_run_test())
        self.assertTrue(queued_check_done)
        self.assertLessEqual(max_observed_active, 2)
        self.assertEqual(max_observed_active, 2)
        self.assertEqual([s["source_node_id"] for s in sum_sources], ["rev_a", "rev_b", "rev_c"])
        ready = [ev for ev in self.store.list_mission_events(mission.mission_id) if ev.kind == "workflow_node_ready"]
        self.assertEqual(
            [(ev.step_id, ev.payload["upstream_count"]) for ev in ready],
            [("plan", 0), ("rev_a", 1), ("rev_b", 1), ("rev_c", 1), ("sum", 3)],
        )
        join_row = self.store.get_workflow_node_run(mission.mission_id, "sum", attempt_no=1)
        assert join_row is not None
        # Persistence compacts handoff data; the stable identity, order and text are unchanged.
        self.assertEqual(
            [(s["source_node_id"], s["output_text"]) for s in json.loads(join_row.input_sources_json)],
            [(s["source_node_id"], s["output_text"]) for s in sum_sources],
        )

    def test_upstream_failure_blocks_only_dependent_branch_isolates_independent(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("b1_fail", "execute", "分支1失败节点", execution_mode="answer"),
                _node("b1_child", "summarize", "分支1下游"),
                _node("b2_ok", "plan", "分支2独立节点"),
                _node("b2_child", "review", "分支2下游", review_target="plan"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "b1_fail", "target_node_id": "b1_child"},
                {"edge_id": "e2", "source_node_id": "b2_ok", "target_node_id": "b2_child"},
            ],
        }
        sched = WorkflowDagScheduler(store=self.store)
        mission, _ = sched.create_workflow_mission(
            repo_root=self.repo, title="Branch Isolation", prompt="失败隔离", workflow=graph
        )

        async def _exec(m, node, sources, cwd):
            if node.node_id == "b1_fail":
                raise RuntimeError("branch 1 boom")
            await asyncio.sleep(0.02)
            return WorkflowNodeExecutionResult(
                output_text=f"{node.title} OK",
                review_verdict="approved" if node.kind == "review" else None,
            )

        res = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_exec))
        self.assertEqual(res.status, "failed")
        by_id = {nr.node_id: nr for nr in self.store.list_workflow_node_runs(mission.mission_id)}
        self.assertEqual(by_id["b1_fail"].status, "failed")
        self.assertEqual(by_id["b1_child"].status, "blocked")
        self.assertIn("分支1失败节点", by_id["b1_child"].error_message or "")
        self.assertEqual(by_id["b2_ok"].status, "completed")
        self.assertEqual(by_id["b2_child"].status, "completed")

    def test_cancel_preserves_completed_nodes_and_cancels_running_and_pending(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("n1", "plan", "已完成规划"),
                _node("n2", "execute", "运行中执行", execution_mode="answer"),
                _node("n3", "summarize", "后续汇总"),
            ],
            "edges": [
                {"edge_id": "e1", "source_node_id": "n1", "target_node_id": "n2"},
                {"edge_id": "e2", "source_node_id": "n2", "target_node_id": "n3"},
            ],
        }
        sched = WorkflowDagScheduler(store=self.store)
        mission, _ = sched.create_workflow_mission(
            repo_root=self.repo, title="Cancel Test", prompt="取消测试", workflow=graph
        )

        n2_started = asyncio.Event()
        never = asyncio.Event()

        async def _run_cancel() -> None:
            async def _exec(m, node, sources, cwd):
                if node.node_id == "n1":
                    return WorkflowNodeExecutionResult(output_text="规划已完成并应保留")
                if node.node_id == "n2":
                    n2_started.set()
                    await never.wait()
                return WorkflowNodeExecutionResult(output_text="不应到达")

            task = asyncio.create_task(sched.run_workflow(mission.mission_id, node_executor=_exec))
            await asyncio.wait_for(n2_started.wait(), timeout=5.0)
            sched.cancel(mission.mission_id)
            res = await task
            self.assertEqual(res.status, "cancelled")

        asyncio.run(_run_cancel())
        by_id = {nr.node_id: nr for nr in self.store.list_workflow_node_runs(mission.mission_id)}
        self.assertEqual(by_id["n1"].status, "completed")
        self.assertEqual(by_id["n1"].output_text, "规划已完成并应保留")
        self.assertEqual(by_id["n2"].status, "cancelled")
        self.assertEqual(by_id["n3"].status, "cancelled")

    def test_snapshot_immutable_when_preset_changes_after_launch(self) -> None:
        preset_file = self.root / "presets.json"
        initial_graph = {
            "format_version": 2,
            "nodes": [_node("p1", "plan", "初始标题", instructions="初始指令")],
            "edges": [],
        }
        preset_file.write_text(json.dumps({"workflow": initial_graph}, ensure_ascii=False), encoding="utf-8")

        sched = WorkflowDagScheduler(store=self.store)
        loaded = json.loads(preset_file.read_text(encoding="utf-8"))["workflow"]
        mission, wf_run = sched.create_workflow_mission(
            repo_root=self.repo, title="Immutable", prompt="快照不可变", workflow=loaded
        )
        snap_before = wf_run.snapshot_json

        # Mutate preset JSON after launch
        mutated_graph = {
            "format_version": 2,
            "nodes": [_node("p1", "plan", "被篡改标题", instructions="被篡改指令")],
            "edges": [],
        }
        preset_file.write_text(json.dumps({"workflow": mutated_graph}, ensure_ascii=False), encoding="utf-8")

        res = asyncio.run(sched.run_workflow(mission.mission_id, mock_mode=True))
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.snapshot_json, snap_before)
        snap_parsed = json.loads(res.snapshot_json)
        self.assertEqual(snap_parsed["workflow"]["nodes"][0]["title"], "初始标题")

    def test_review_changes_requested_still_completes_and_feeds_summarize(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node("rev", "review", "严格审阅", provider="codex", native_model="gpt-6.2-sol", review_target="auto"),
                _node("sum", "summarize", "汇总意见"),
            ],
            "edges": [{"edge_id": "e1", "source_node_id": "rev", "target_node_id": "sum"}],
        }
        sched = WorkflowDagScheduler(store=self.store)
        mission, _ = sched.create_workflow_mission(
            repo_root=self.repo, title="Verdict Separation", prompt="审阅结论分离", workflow=graph
        )
        res = asyncio.run(
            sched.run_workflow(mission.mission_id, mock_mode=True, mock_scenario="review_changes_requested")
        )
        self.assertEqual(res.status, "completed")
        by_id = {nr.node_id: nr for nr in self.store.list_workflow_node_runs(mission.mission_id)}
        self.assertEqual(by_id["rev"].status, "completed")
        self.assertEqual(by_id["rev"].review_verdict, "changes_requested")
        self.assertEqual(by_id["sum"].status, "completed")
        sum_sources = json.loads(by_id["sum"].input_sources_json)
        self.assertEqual(sum_sources[0]["review_verdict"], "changes_requested")

    def test_phase_c_allows_modify_code_and_freezes_gate_commands(self) -> None:
        graph = {
            "format_version": 2,
            "nodes": [
                _node(
                    "exec_mod",
                    "execute",
                    "代码修改节点",
                    native_model="gemini-4-hydrogen",
                    execution_mode="modify_code",
                )
            ],
            "edges": [],
        }
        sched = WorkflowDagScheduler(store=self.store, require_sandboxed_gates=False)
        mission, wf_run = sched.create_workflow_mission(
            repo_root=self.repo,
            title="Phase C Isolated Write",
            prompt="修改代码",
            workflow=graph,
            gate_commands=[("py-check", [sys.executable, "-c", "print('ok')"])],
            mock_mode=False,
        )
        self.assertEqual(len(mission.gate_commands), 1)
        self.assertEqual(wf_run.gate_commands_sha256, mission.gate_commands_sha256)

    def test_sqlite_v8_to_v9_migration_preserves_existing_missions(self) -> None:
        v8_db = self.root / "legacy_v8.db"
        conn = sqlite3.connect(str(v8_db))
        conn.executescript(
            """
            CREATE TABLE missions (
                mission_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                goal TEXT NOT NULL,
                repo_root TEXT NOT NULL,
                repo_common_dir TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                base_commit_sha TEXT NOT NULL,
                status TEXT NOT NULL,
                pause_reason TEXT NOT NULL DEFAULT '',
                current_stage INTEGER NOT NULL DEFAULT 1,
                stage_models_json TEXT NOT NULL,
                high_risk_confirmed INTEGER NOT NULL DEFAULT 0,
                plan_rounds INTEGER NOT NULL DEFAULT 0,
                impl_rounds INTEGER NOT NULL DEFAULT 0,
                approved_plan_artifact_id TEXT,
                canonical_plan_sha256 TEXT,
                worktree_path TEXT,
                candidate_branch TEXT,
                candidate_head_sha TEXT,
                gate_commands_json TEXT NOT NULL DEFAULT '[]',
                gate_commands_sha256 TEXT NOT NULL DEFAULT '',
                latest_receipt_id TEXT,
                owner_generation INTEGER NOT NULL DEFAULT 1,
                supervisor_pid INTEGER,
                supervisor_create_time_ns INTEGER,
                worker_pid INTEGER,
                worker_create_time_ns INTEGER,
                job_tree_cleaned INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO missions (
                mission_id, title, goal, repo_root, repo_common_dir, target_branch,
                base_commit_sha, status, stage_models_json, created_at, updated_at
            ) VALUES (
                'msn_old_v8', 'Old Mission', 'legacy goal', 'repo', 'repo/.git', 'main',
                '1111111111111111111111111111111111111111', 'completed', '{}',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            );
            PRAGMA user_version = 8;
            """
        )
        conn.commit()
        conn.close()

        self.assertEqual(probe_sqlite_schema_version_zero_mutation(v8_db), 8)
        upgraded = NiceStore(v8_db)
        try:
            ver = upgraded._conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, _SCHEMA_VERSION)
            tbls = {
                r[0]
                for r in upgraded._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("workflow_runs", tbls)
            self.assertIn("workflow_node_runs", tbls)
            self.assertIn("workflow_candidates", tbls)
            self.assertIn("workflow_candidate_gates", tbls)
            self.assertIn("workflow_candidate_reviews", tbls)
            self.assertIn("workflow_merge_authorizations", tbls)
            self.assertIn("node_telemetry", tbls)
            self.assertIn("budget_reservations", tbls)
            self.assertIn("provider_quota_snapshots", tbls)
            self.assertTrue(Path(f"{v8_db}.v8.bak").exists())
            old_m = upgraded.get_mission("msn_old_v8")
            self.assertIsNotNone(old_m)
            self.assertEqual(old_m.goal, "legacy goal")
            self.assertIsNone(upgraded.get_workflow_run("msn_old_v8"))
        finally:
            upgraded.close()

    def test_worker_ndjson_custom_dag_mock_e2e_and_abort(self) -> None:
        worker_script = Path(__file__).resolve().parent.parent / "nice" / "desktop_workflow_worker.py"
        test_db = self.root / "worker_dag.db"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-E",
                str(worker_script),
                "--unsafe-test-db",
                str(test_db),
                "--mock-mode",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.root),
        )
        assert proc.stdin is not None and proc.stdout is not None

        def read_until_reply(expected_id: int) -> tuple[dict, list[dict]]:
            events: list[dict] = []
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    raise AssertionError("Worker stdout closed unexpectedly")
                msg = json.loads(raw.decode("utf-8"))
                if "id" in msg and msg["id"] == expected_id:
                    return msg, events
                events.append(msg)

        def rpc(req_id: int, method: str, params: dict) -> tuple[dict, list[dict]]:
            frame = json.dumps({"id": req_id, "method": method, "params": params}) + "\n"
            proc.stdin.write(frame.encode("utf-8"))
            proc.stdin.flush()
            return read_until_reply(req_id)

        try:
            bind_res, _ = rpc(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_1"})
            self.assertTrue(bind_res["ok"])

            dag = {
                "format_version": 2,
                "nodes": [
                    _node("p1", "plan", "规划"),
                    _node("r1", "review", "审阅 A", review_target="plan"),
                    _node("r2", "review", "审阅 B", review_target="plan"),
                    _node("s1", "summarize", "汇总"),
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "p1", "target_node_id": "r1"},
                    {"edge_id": "e2", "source_node_id": "p1", "target_node_id": "r2"},
                    {"edge_id": "e3", "source_node_id": "r1", "target_node_id": "s1"},
                    {"edge_id": "e4", "source_node_id": "r2", "target_node_id": "s1"},
                ],
            }
            start_res, _ = rpc(
                2,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_1",
                    "goal": "Worker DAG mock test",
                    "workflow": dag,
                    "mock_mode": True,
                },
            )
            self.assertTrue(start_res["ok"])
            mission_id = start_res["result"]["summary"]["mission_id"]
            self.assertIsNotNone(start_res["result"]["workflow_run"])

            # Poll until completed
            detail = start_res["result"]
            deadline = time.monotonic() + 10.0
            while detail["workflow_run"]["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.08)
                get_res, _ = rpc(3, "get_mission_detail", {"mission_id": mission_id})
                self.assertTrue(get_res["ok"])
                detail = get_res["result"]

            self.assertEqual(detail["workflow_run"]["status"], "completed")
            self.assertEqual(detail["summary"]["status"], "completed")
            self.assertEqual(len(detail["workflow_run"]["nodes"]), 4)
            self.assertTrue(all(n["status"] == "completed" for n in detail["workflow_run"]["nodes"]))

            rpc(4, "shutdown_graceful", {})
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _spawn_worker_rpc(self, test_db: Path) -> tuple[subprocess.Popen[bytes], Any]:
        worker_script = Path(__file__).resolve().parent.parent / "nice" / "desktop_workflow_worker.py"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-E",
                str(worker_script),
                "--unsafe-test-db",
                str(test_db),
                "--mock-mode",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.root),
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(req_id: int, method: str, params: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            frame = json.dumps({"id": req_id, "method": method, "params": params}) + "\n"
            proc.stdin.write(frame.encode("utf-8"))
            proc.stdin.flush()
            events: list[dict[str, Any]] = []
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    raise AssertionError("Worker stdout closed unexpectedly")
                msg = json.loads(raw.decode("utf-8"))
                if "id" in msg and msg["id"] == req_id:
                    return msg, events
                events.append(msg)

        return proc, rpc

    def _close_worker(self, proc: subprocess.Popen[bytes], rpc: Any) -> None:
        try:
            rpc(999, "shutdown_graceful", {})
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def test_worker_rejects_dag_unsupported_recovery_and_stage4_conflict(self) -> None:
        test_db = self.root / "worker_guards.db"
        proc, rpc = self._spawn_worker_rpc(test_db)
        try:
            bind_res, _ = rpc(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_1"})
            self.assertTrue(bind_res["ok"])

            # P1 #5: Standard 4-stage workflow + conflicting stage_models must fail before creating any mission.
            conflict_wf = {
                "format_version": 2,
                "nodes": [
                    {"node_id": "node_plan", "kind": "plan", "title": "规划", "model": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "high"}, "instructions": "", "position": {"x": 16, "y": 128}},
                    {"node_id": "node_plan_review", "kind": "review", "title": "方案审阅", "model": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"}, "instructions": "", "review_target": "plan", "position": {"x": 224, "y": 128}},
                    {"node_id": "node_implement", "kind": "execute", "title": "实现与门禁", "model": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"}, "instructions": "", "execution_mode": "modify_code", "position": {"x": 432, "y": 128}},
                    {"node_id": "node_code_review", "kind": "review", "title": "核验与合并", "model": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"}, "instructions": "", "review_target": "candidate_diff", "position": {"x": 640, "y": 128}},
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "node_plan", "target_node_id": "node_plan_review"},
                    {"edge_id": "e2", "source_node_id": "node_plan_review", "target_node_id": "node_implement"},
                    {"edge_id": "e3", "source_node_id": "node_implement", "target_node_id": "node_code_review"},
                ],
            }
            conflict_res, _ = rpc(
                2,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_1",
                    "goal": "Conflicting stage models",
                    "stage_models": {
                        "plan": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                        "plan_review": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"},
                        "implement": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                        "code_review": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"},
                    },
                    "workflow": conflict_wf,
                    "mock_mode": True,
                },
            )
            self.assertFalse(conflict_res["ok"])
            self.assertEqual(conflict_res["error"]["code"], "INVALID_ARGS")

            # Also reject requests supplying BOTH `stage_policies` (matching) AND `stage_models` (conflicting).
            dual_res, _ = rpc(
                201,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_1",
                    "goal": "Dual stage_policies + stage_models must be rejected",
                    "stage_policies": {
                        "1": {"stage": 1, "provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "high", "required_permission_mode": "read_only"},
                        "2": {"stage": 2, "provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high", "required_permission_mode": "read_only"},
                        "3": {"stage": 3, "provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium", "required_permission_mode": "strict_ask"},
                        "4": {"stage": 4, "provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high", "required_permission_mode": "read_only"},
                    },
                    "stage_models": {
                        "plan": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "low"},
                        "plan_review": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"},
                        "implement": {"provider": "antigravity", "native_model": "gemini-4-hydrogen", "reasoning_level": "medium"},
                        "code_review": {"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"},
                    },
                    "workflow": conflict_wf,
                    "mock_mode": True,
                },
            )
            self.assertFalse(dual_res["ok"])
            self.assertEqual(dual_res["error"]["code"], "INVALID_ARGS")

            listed, _ = rpc(3, "list_missions", {})
            self.assertEqual(len(listed["result"]["missions"]), 0)

            # P1 #1: Start a DAG run, wait for completion, then verify all non-abort recovery actions are rejected before touching orchestrator.
            dag = {
                "format_version": 2,
                "nodes": [_node("p1", "plan", "规划"), _node("s1", "summarize", "汇总")],
                "edges": [{"edge_id": "e1", "source_node_id": "p1", "target_node_id": "s1"}],
            }
            start_res, _ = rpc(
                4,
                "start_mission",
                {
                    "repo_path": str(self.repo),
                    "workspace_handle": "w_1",
                    "goal": "DAG recovery rejection test",
                    "workflow": dag,
                    "mock_mode": True,
                },
            )
            self.assertTrue(start_res["ok"])
            mid = start_res["result"]["summary"]["mission_id"]
            deadline = time.monotonic() + 10.0
            detail = start_res["result"]
            while detail["workflow_run"]["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
                det_res, _ = rpc(5, "get_mission_detail", {"mission_id": mid})
                detail = det_res["result"]
            self.assertEqual(detail["workflow_run"]["status"], "completed")

            for idx, bad_action in enumerate(
                ("switch_stage4_and_reverify", "re_review_from_baseline", "rebase"),
                start=10,
            ):
                rec_res, _ = rpc(
                    idx,
                    "recover_mission",
                    {
                        "mission_id": mid,
                        "action": bad_action,
                        "stage4_model": {
                            "provider": "codex",
                            "native_model": "gpt-6.2-sol",
                            "reasoning_level": "high",
                        },
                    },
                )
                self.assertFalse(rec_res["ok"])
                self.assertEqual(rec_res["error"]["code"], "WORKFLOW_RECOVERY_UNSUPPORTED")

            # Phase C enables `resume` on DAG missions (already terminal returns recovered=False cleanly)
            resume_term, _ = rpc(19, "recover_mission", {"mission_id": mid, "action": "resume"})
            self.assertTrue(resume_term["ok"])
            self.assertFalse(resume_term["result"]["recovered"])

            # P1 #2: Late cancel_mission / abort on completed DAG must NOT clobber completed terminal status.
            late_cancel, _ = rpc(20, "cancel_mission", {"mission_id": mid})
            self.assertTrue(late_cancel["ok"])
            self.assertFalse(late_cancel["result"]["cancelled"])
            self.assertTrue(late_cancel["result"]["already_terminal"])
            self.assertEqual(late_cancel["result"]["status"], "completed")

            late_abort, _ = rpc(21, "recover_mission", {"mission_id": mid, "action": "abort"})
            self.assertTrue(late_abort["ok"])
            self.assertEqual(late_abort["result"]["workflow_run"]["status"], "completed")
            self.assertEqual(late_abort["result"]["summary"]["status"], "completed")
        finally:
            self._close_worker(proc, rpc)

    def test_worker_resume_during_terminal_task_retirement(self) -> None:
        from nice.desktop_workflow_worker import WorkerProtocolError, WorkflowWorkerServer

        worker = WorkflowWorkerServer(in_stream=io.BytesIO(), out_stream=io.BytesIO(),
                                      default_mock_mode=True, enable_live_discovery=False)
        scheduler = WorkflowDagScheduler(store=self.store)
        worker._store, worker._dag_scheduler = self.store, scheduler
        worker._start_async_loop()
        loop = worker._loop
        assert loop is not None
        try:
            for change_owner in (False, True):
                with self.subTest(change_owner=change_owner):
                    mission, _ = scheduler.create_workflow_mission(
                        repo_root=self.repo, title="Retiring task", prompt="Test resume",
                        workflow={"format_version": 2, "nodes": [_node("p", "plan", "计划")], "edges": []},
                        mock_mode=True,
                    )
                    mid = mission.mission_id
                    run, release = asyncio.Event(), asyncio.Event()
                    terminal = threading.Event()
                    original = scheduler.run_workflow

                    async def held_runner(*args, **kwargs):
                        await run.wait()
                        result = await original(*args, **kwargs)
                        terminal.set()
                        await release.wait()  # SQLite is terminal; local task is not.
                        return result

                    def resume():
                        return worker._handle_request(1, "recover_mission", {
                            "mission_id": mid, "action": "resume", "owner_generation": mission.owner_generation,
                        })

                    with patch.object(scheduler, "run_workflow", held_runner):
                        worker._spawn_dag_mission_task(self.store, scheduler, mid, mock_mode=True, mock_scenario="standard")
                        task = worker._mission_tasks[mid]
                        try:
                            with self.assertRaises(WorkerProtocolError) as active:
                                resume()
                            self.assertEqual(active.exception.code, "MISSION_ALREADY_RUNNING")
                            loop.call_soon_threadsafe(run.set)
                            self.assertTrue(terminal.wait(10), "Mock DAG did not reach durable completion")
                            self.assertEqual(self.store.get_workflow_run(mid).status, "completed")
                            if change_owner:
                                wait = worker._wait_for_terminal_task
                                with patch.object(worker, "_wait_for_terminal_task", lambda t: wait(t, timeout_s=0)):
                                    with self.assertRaises(WorkerProtocolError) as still_retiring:
                                        resume()
                                self.assertEqual(still_retiring.exception.code, "MISSION_ALREADY_RUNNING")
                                self.assertFalse(task.done())

                            # Release from the actual task's loop only after resume is waiting for it.
                            register = task.add_done_callback

                            def register_and_release(callback, **kwargs):
                                register(callback, **kwargs)
                                if change_owner:
                                    self.store.advance_mission_generation(mid, expected_generation=mission.owner_generation)
                                release.set()

                            with patch.object(task, "add_done_callback", register_and_release):
                                if change_owner:
                                    with self.assertRaises(MissionError) as stale:
                                        resume()
                                    self.assertEqual(stale.exception.code, "STALE_MISSION_GENERATION")
                                else:
                                    result = resume()
                                    self.assertFalse(result["recovered"])
                                    self.assertEqual(result["reason"], "ALREADY_TERMINAL")
                                    self.assertEqual(self.store.get_mission(mid).owner_generation, mission.owner_generation)
                            self.assertTrue(task.done())
                        finally:
                            loop.call_soon_threadsafe(release.set)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            worker._loop_thread.join(5)
            self.assertFalse(worker._loop_thread.is_alive())

    def test_restart_abort_converges_nodes_preserving_completed(self) -> None:
        # P1 #2: Simulate unfinished DAG persisted before worker restart (n1=completed, n2=running, n3=pending).
        test_db = self.root / "restart_abort.db"
        setup_store = NiceStore(test_db)
        try:
            sched = WorkflowDagScheduler(store=setup_store, approval_broker=ApprovalBroker(store=setup_store))
            dag = parse_and_validate_workflow_graph(
                {
                    "format_version": 2,
                    "nodes": [
                        _node("n1", "plan", "第一阶段"),
                        _node("n2", "review", "第二阶段", review_target="plan"),
                        _node("n3", "summarize", "第三阶段"),
                    ],
                    "edges": [
                        {"edge_id": "e1", "source_node_id": "n1", "target_node_id": "n2"},
                        {"edge_id": "e2", "source_node_id": "n2", "target_node_id": "n3"},
                    ],
                }
            )
            mission, _ = sched.create_workflow_mission(
                repo_root=self.repo,
                title="Orphaned DAG",
                prompt="Recover abort after worker restart",
                workflow=dag,
                mock_mode=True,
            )
            mid = mission.mission_id
            setup_store.update_workflow_node_run(
                mid, "n1", status="completed", output_text="Done node 1", ended_at="2026-12-05T00:00:01Z"
            )
            setup_store.update_workflow_node_run(
                mid, "n2", status="running", started_at="2026-12-05T00:00:02Z"
            )
        finally:
            setup_store.close()

        # New worker opens existing DB cleanly and handles abort + repeated stop.
        proc, rpc = self._spawn_worker_rpc(test_db)
        try:
            bind_res, _ = rpc(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_1"})
            self.assertTrue(bind_res["ok"])

            abort_res, _ = rpc(2, "recover_mission", {"mission_id": mid, "action": "abort"})
            self.assertTrue(abort_res["ok"])
            wf = abort_res["result"]["workflow_run"]
            self.assertEqual(wf["status"], "cancelled")
            self.assertEqual(abort_res["result"]["summary"]["status"], "cancelled")
            by_node = {n["node_id"]: n for n in wf["nodes"]}
            self.assertEqual(by_node["n1"]["status"], "completed")
            self.assertEqual(by_node["n1"]["output_text"], "Done node 1")
            self.assertEqual(by_node["n2"]["status"], "cancelled")
            self.assertEqual(by_node["n3"]["status"], "cancelled")
            first_updated_at = wf["updated_at"]
            first_pause_reason = abort_res["result"]["summary"]["pause_reason"]
            self.assertEqual(first_pause_reason, "ABORTED_BY_USER")

            # Repeated abort & subsequent cancel_mission must preserve first updated_at and pause_reason!
            time.sleep(0.02)
            second_abort, _ = rpc(3, "recover_mission", {"mission_id": mid, "action": "abort"})
            self.assertTrue(second_abort["ok"])
            self.assertEqual(second_abort["result"]["workflow_run"]["updated_at"], first_updated_at)
            self.assertEqual(second_abort["result"]["summary"]["pause_reason"], "ABORTED_BY_USER")

            repeat_res, _ = rpc(4, "cancel_mission", {"mission_id": mid})
            self.assertTrue(repeat_res["ok"])
            self.assertFalse(repeat_res["result"]["cancelled"])
            self.assertTrue(repeat_res["result"]["already_terminal"])
            det_res, _ = rpc(5, "get_mission_detail", {"mission_id": mid})
            self.assertEqual(det_res["result"]["workflow_run"]["status"], "cancelled")
            self.assertEqual(det_res["result"]["workflow_run"]["updated_at"], first_updated_at)
            self.assertEqual(det_res["result"]["summary"]["pause_reason"], "ABORTED_BY_USER")
        finally:
            self._close_worker(proc, rpc)

    def test_cancelling_dag_does_not_cancel_other_mission_pending_approval(self) -> None:
        # P1 #3: Shared ApprovalBroker across legacy mission & DAG scheduler must not cancel other mission's approval!
        async def _run() -> None:
            broker = ApprovalBroker(store=self.store)
            dag_sched = WorkflowDagScheduler(store=self.store, approval_broker=broker)

            other_mission = MissionRecord(
                mission_id="msn_other_legacy",
                repo_root=str(self.repo),
                repo_common_dir=str(self.repo / ".git"),
                title="Other legacy mission",
                goal="Keep approval intact",
                target_branch="main",
                base_commit_sha=self.base_sha,
                status="implementing",
                current_stage=3,
                stage_models={},
            )
            self.store.create_mission(other_mission)
            apr_created = asyncio.Event()
            captured_id: dict[str, str] = {}

            async def _on_created(rec: ApprovalRecord) -> None:
                captured_id["id"] = rec.id
                apr_created.set()

            req = AdapterApprovalRequest(
                category="command_execution",
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="sess_other",
                native_method="bash",
                summary="Run test check",
                command="pytest",
                cwd=str(self.repo),
                granted_scope=[],
                target_paths=[],
            )
            wait_task = asyncio.create_task(
                broker.handle_mission_request(
                    mission_id="msn_other_legacy",
                    mission_generation=1,
                    task_id="tsk_other",
                    run_id="run_other",
                    req=req,
                    authorized_workspace=self.repo,
                    on_approval_created=_on_created,
                )
            )
            await apr_created.wait()

            # Start and cancel a concurrent DAG run using the shared broker
            dag = parse_and_validate_workflow_graph(
                {
                    "format_version": 2,
                    "nodes": [_node("p1", "plan", "规划")],
                    "edges": [],
                }
            )
            dag_mission, _ = dag_sched.create_workflow_mission(
                repo_root=self.repo,
                title="Concurrent DAG",
                prompt="Cancel me",
                workflow=dag,
                mock_mode=True,
            )
            dag_sched.cancel(dag_mission.mission_id)
            await asyncio.sleep(0.05)

            # Other legacy mission's approval future must still be pending & resolvable!
            self.assertFalse(wait_task.done())
            resolved = broker.submit_mission_decision(
                captured_id["id"], approved=True, decided_by="human", comment="Still valid"
            )
            self.assertTrue(resolved)
            decision = await wait_task
            self.assertTrue(decision.approved)

        asyncio.run(_run())

    def test_long_fan_in_sources_preserve_valid_json_and_all_metadata(self) -> None:
        # P1 #4: Two upstream reports of 110,400 chars each must not break SQLite input_sources_json.
        dag = parse_and_validate_workflow_graph(
            {
                "format_version": 2,
                "nodes": [
                    _node("r1", "review", "上游审阅 A", review_target="plan"),
                    _node("r2", "review", "上游审阅 B", review_target="plan"),
                    _node("sum", "summarize", "总结汇合"),
                ],
                "edges": [
                    {"edge_id": "e1", "source_node_id": "r1", "target_node_id": "sum"},
                    {"edge_id": "e2", "source_node_id": "r2", "target_node_id": "sum"},
                ],
            }
        )
        scheduler = WorkflowDagScheduler(store=self.store, approval_broker=ApprovalBroker(store=self.store))
        mission, _ = scheduler.create_workflow_mission(
            repo_root=self.repo,
            title="Long fan-in",
            prompt="Preserve metadata on long upstream outputs",
            workflow=dag,
            max_concurrency=2,
            mock_mode=True,
        )
        long_a = "A" * 110_400
        long_b = "B" * 110_400
        seen_sum_lens: dict[str, int] = {}

        async def _executor(
            m: MissionRecord,
            node: WorkflowNodeSpec,
            input_sources: list[dict[str, Any]],
            cwd: Path,
        ) -> WorkflowNodeExecutionResult:
            if node.node_id == "r1":
                return WorkflowNodeExecutionResult(output_text=long_a, review_verdict="approved")
            if node.node_id == "r2":
                return WorkflowNodeExecutionResult(output_text=long_b, review_verdict="changes_requested")
            for src in input_sources:
                seen_sum_lens[str(src["source_node_id"])] = len(str(src.get("output_text") or ""))
            return WorkflowNodeExecutionResult(output_text="Summary done")

        wf_run = asyncio.run(scheduler.run_workflow(mission.mission_id, node_executor=_executor))
        self.assertEqual(wf_run.status, "completed")
        self.assertEqual(seen_sum_lens, {"r1": 110_400, "r2": 110_400})

        sum_row = self.store.get_workflow_node_run(mission.mission_id, "sum")
        assert sum_row is not None
        parsed_sources = json.loads(sum_row.input_sources_json)
        self.assertEqual(len(parsed_sources), 2)
        by_src = {s["source_node_id"]: s for s in parsed_sources}
        self.assertEqual(by_src["r1"]["review_verdict"], "approved")
        self.assertEqual(by_src["r1"]["title"], "上游审阅 A")
        self.assertEqual(by_src["r2"]["review_verdict"], "changes_requested")
        self.assertEqual(by_src["r2"]["title"], "上游审阅 B")
        self.assertEqual(by_src["r1"]["output_char_count"], 110_400)
        self.assertEqual(by_src["r2"]["output_char_count"], 110_400)

    def test_eight_node_large_outputs_avoid_response_too_large_and_support_chunk_read(self) -> None:
        # P1 #6: 8 nodes x 150,000 chars (~1.2 MB total) must fit cleanly inside NDJSON pushes & get_mission_detail,
        # and full text must be readable via `get_workflow_node_output`.
        test_db = self.root / "large_outputs.db"
        store = NiceStore(test_db)
        try:
            sched = WorkflowDagScheduler(store=store, approval_broker=ApprovalBroker(store=store))
            nodes = [_node(f"n{i}", "summarize" if i == 8 else "plan", f"节点 {i}") for i in range(1, 9)]
            edges = [{"edge_id": f"e{i}", "source_node_id": f"n{i}", "target_node_id": "n8"} for i in range(1, 8)]
            dag = parse_and_validate_workflow_graph({"format_version": 2, "nodes": nodes, "edges": edges})
            mission, _ = sched.create_workflow_mission(
                repo_root=self.repo,
                title="8 large nodes",
                prompt="Test frame budget",
                workflow=dag,
                mock_mode=True,
            )
            mid = mission.mission_id

            async def _big_exec(m: MissionRecord, node: WorkflowNodeSpec, src: list[dict[str, Any]], cwd: Path) -> WorkflowNodeExecutionResult:
                tag = f"[{node.node_id}]"
                repeat_len = 216_019 if node.node_id == "n8" else 150_000
                body = tag + ("X" * repeat_len) + f"[END-{node.node_id}]"
                return WorkflowNodeExecutionResult(output_text=body, output_json={"summary": f"done {node.node_id}"})

            wf_run = asyncio.run(sched.run_workflow(mid, node_executor=_big_exec))
            self.assertEqual(wf_run.status, "completed")
        finally:
            store.close()

        proc, rpc = self._spawn_worker_rpc(test_db)
        try:
            bind_res, _ = rpc(1, "bind_workspace", {"repo_path": str(self.repo), "workspace_handle": "w_1"})
            self.assertTrue(bind_res["ok"])

            det_res, _ = rpc(2, "get_mission_detail", {"mission_id": mid})
            self.assertTrue(det_res["ok"], f"get_mission_detail failed: {det_res}")
            wf_dto = det_res["result"]["workflow_run"]
            self.assertEqual(wf_dto["status"], "completed")
            self.assertEqual(len(wf_dto["nodes"]), 8)
            self.assertTrue(any(n.get("output_truncated") for n in wf_dto["nodes"]))

            # Read full 150K+ output of n8 cleanly across paginated chunks
            full_parts: list[str] = []
            offset = 0
            while True:
                out_res, _ = rpc(
                    10 + offset,
                    "get_workflow_node_output",
                    {"mission_id": mid, "node_id": "n8", "offset": offset, "limit": 90_000},
                )
                self.assertTrue(out_res["ok"], f"get_workflow_node_output failed: {out_res}")
                chunk = out_res["result"]
                full_parts.append(chunk["output_text"])
                if not chunk["has_more"]:
                    self.assertGreater(chunk["total_chars"], 216_000)
                    break
                offset = chunk["next_offset"]
            reassembled = "".join(full_parts)
            self.assertTrue(reassembled.startswith("[n8]"))
            self.assertTrue(reassembled.endswith("[END-n8]"))
            self.assertEqual(len(reassembled), len("[n8]") + 216_019 + len("[END-n8]"))
        finally:
            self._close_worker(proc, rpc)


if __name__ == "__main__":
    unittest.main()
