"""Control requests must stay responsive and belong to the current task generation."""
import io
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

from nice.adapters.base import MissionError
from nice.core.models import ApprovalRecord, ApprovalStatus, ApprovalType, MissionRecord, WorkflowNodeRunRecord, WorkflowRunRecord
from nice.core.store import NiceStore
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.desktop_workflow_worker import WorkflowWorkerServer
from test_phase4e_unattended import _init_temp_git_repo


class WorkerContinuity(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "test.db"
        self.worker = WorkflowWorkerServer(
            in_stream=io.BytesIO(), out_stream=io.BytesIO(), unsafe_test_db=self.db,
            enable_live_discovery=False,
        )
        self.store = NiceStore(self.db)
        self.addCleanup(self.store.close)

    def _create_run(self, mid):
        self.store.create_workflow_run(
            MissionRecord(mid, mid, "edit", "/repo", "/repo/.git", "main", "base", "running"),
            WorkflowRunRecord(mid, "{}", "snapshot"), [],
        )

    def test_gate_retry_commits_both_attempts_or_neither(self):
        self._create_run("a")
        first = WorkflowNodeRunRecord("first", "a", "write", "execute", "实现", status="running")
        retry = WorkflowNodeRunRecord("next", "a", "write", "execute", "实现", status="ready", attempt_no=2)
        self.store.insert_workflow_node_run(first)

        def schedule():
            return self.store.update_workflow_node_run(
                "a", "write", status="failed", expected_generation=1, only_if_statuses=("running",), retry_node=retry,
            )

        with patch.object(self.store, "_insert_workflow_node_run_locked", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                schedule()
        self.assertEqual(self.store.get_workflow_node_run("a", "write").status, "running")
        self.store.advance_mission_generation("a", expected_generation=1)
        self.assertEqual(schedule(), 0)
        self.assertEqual([r.id for r in self.store.list_workflow_node_runs("a")], ["first"])

    def test_generation_changes_between_read_and_abort(self):
        self._create_run("a")
        worker_store = NiceStore(self.db)
        self.addCleanup(worker_store.close)
        self.worker._store = worker_store
        scheduler = self.worker._dag_scheduler = WorkflowDagScheduler(store=worker_store)
        cancel = worker_store.cancel_workflow_run_if_active

        def takeover(mid, **kwargs):
            self.store.advance_mission_generation(mid, expected_generation=1)
            return cancel(mid, **kwargs)

        with patch.object(worker_store, "cancel_workflow_run_if_active", side_effect=takeover):
            with self.assertRaises(MissionError) as err:
                self.worker._handle_request(1, "recover_mission", {
                    "mission_id": "a", "action": "abort", "owner_generation": 1,
                })
        self.assertEqual(err.exception.code, "STALE_MISSION_GENERATION")
        self.assertEqual(self.store.get_workflow_run("a").status, "running")
        self.worker._mission_generations["a"] = 1
        for method in ("cancel_mission", "recover_mission"):
            with self.assertRaises(MissionError) as err:
                self.worker._handle_request(2, method, {"mission_id": "a", "action": "abort"})
            self.assertEqual(err.exception.code, "STALE_MISSION_GENERATION")
        self.assertNotIn("a", scheduler._cancelled_missions)

    def test_exit_revokes_only_own_generation(self):
        for mid in ("own", "other", "transferred"):
            self._create_run(mid)
            if mid == "transferred":
                self.store.advance_mission_generation(mid, expected_generation=1)
            self.store.create_approval(ApprovalRecord(
                mid, "task", None, ApprovalType.OTHER, "low", "test", {}, mission_id=mid,
                mission_generation=2 if mid == "transferred" else 1,
            ))
        self.worker._store = NiceStore(self.db)
        self.addCleanup(self.worker._store.close)
        self.worker._mission_generations.update(own=1, transferred=1)
        self.worker._cleanup_active_workspace_state("WORKSPACE_SWITCHED")
        for mid in ("own", "other", "transferred"):
            record, = self.store.list_mission_approvals(mid)
            self.assertEqual(record.status, ApprovalStatus.CANCELLED if mid == "own" else ApprovalStatus.PENDING)

    def test_model_preview_has_no_workspace_and_never_publishes_to_routing(self):
        catalog = [{"native_model": "global"}]
        with patch.object(self.worker, "_build_models_catalog", return_value=(catalog, [])) as scan:
            out = self.worker._handle_request(1, "discover_models", {"background": True, "preview": True})
        self.assertEqual(out["models_catalog"], catalog)
        self.assertFalse(scan.call_args.args[0].exists())
        self.assertFalse(self.worker._last_models_catalog)
        self.assertIsNone(self.worker._bound_repo_root)

    def test_background_refresh_does_not_block_rebind_or_replace_new_catalog(self):
        repo = _init_temp_git_repo(self.db.parent)
        params = {"repo_path": str(repo), "defer_discovery": True}
        self.worker._handle_request(1, "bind_workspace", params)
        self.addCleanup(self.worker._store.close)
        started, release = threading.Event(), threading.Event()
        replies = queue.Queue()

        def slow(*args, **kwargs):
            started.set()
            release.wait(5)
            return [{"native_model": "late"}], []

        with patch.object(self.worker, "_build_models_catalog", side_effect=slow), patch.object(
            self.worker, "_emit_control", side_effect=replies.put,
        ):
            self.worker._dispatch_line(json.dumps({"id": 2, "method": "discover_models",
                "params": {"repo_path": str(repo), "background": True}}).encode())
            try:
                self.assertTrue(started.wait(1))
                self.worker._dispatch_line(json.dumps({"id": 3, "method": "bind_workspace", "params": params}).encode())
                self.assertTrue(replies.get(timeout=1)["ok"])
            finally:
                release.set()
                self.worker._auto_scan.join(timeout=3)
            self.assertEqual(replies.get(timeout=1)["error"]["code"], "STALE_DISCOVERY")
            self.assertFalse(self.worker._last_models_catalog)

    def test_discovery_and_planning_leave_control_available(self):
        repo = _init_temp_git_repo(self.db.parent)
        with patch.object(self.worker, "_build_models_catalog", side_effect=AssertionError("early discovery")):
            info = self.worker._handle_request(1, "bind_workspace", {"repo_path": str(repo), "defer_discovery": True})
        self.addCleanup(self.worker._store.close)
        self.assertTrue(info["discovery_pending"])
        self.assertFalse(info["models_catalog"])
        original = self.worker._handle_request
        replies = queue.Queue()
        for method in ("discover_models", "generate_workflow_dag"):
            started, release = threading.Event(), threading.Event()

            def slow(req_id, name, params):
                if name == method:
                    started.set()
                    release.wait(3)
                    return {}
                return original(req_id, name, params)

            with patch.object(self.worker, "_handle_request", side_effect=slow), patch.object(
                self.worker, "_emit_control", side_effect=replies.put,
            ):
                self.worker._dispatch_line(json.dumps({"id": 2, "method": method}).encode())
                try:
                    self.assertTrue(started.wait(1))
                    self.worker._dispatch_line(b'{"id":3,"method":"ping"}')
                    self.assertTrue(replies.get(timeout=1)["result"]["pong"])
                    self.worker._dispatch_line(b'{"id":4,"method":"resolve_approval"}')
                    self.assertEqual(replies.get(timeout=1)["error"]["code"], "INVALID_PARAMS")
                finally:
                    release.set()
                    self.worker._model_request.join(timeout=2)
                self.assertEqual(replies.get(timeout=1)["id"], 2)

    def test_preview_and_generation_receive_auto_gate_source(self):
        repo = _init_temp_git_repo(self.db.parent)
        self.worker._default_mock_mode = True
        self.worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
        self.addCleanup(self.worker._store.close)
        params = {"goal": "Build a calculator", "gate_source": "auto", "gate_commands": []}
        preview = self.worker._handle_request(2, "preview_workflow_route", params)["route"]
        generated = self.worker._handle_request(3, "generate_workflow_dag", params)["decision"]
        for route in (preview, generated):
            self.assertTrue(route["deliverable"], route["warnings"])
            self.assertNotIn("NO_GATE_COMMANDS_CONFIGURED", [w["code"] for w in route["warnings"]])
