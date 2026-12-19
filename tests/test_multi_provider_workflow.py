"""Offline entry-point regressions: no model account, key or network needed."""
import asyncio
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from nice.adapters.registry import DSH_OPENKODO_1214, create_adapter
from nice.core.store import NiceStore
from nice.core.workflow_graph import pick_adaptive_stage_models
from nice.core.workflow_planner import _pick_model_from_catalog, choose_planner_model, route_workflow_template
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.desktop_workflow_worker import WorkflowWorkerServer
from test_phase4e_unattended import _init_temp_git_repo


FIXTURE = Path(__file__).parent / "fakes" / "fake_simple_acp.py"


def model(provider, native_model, available=True):
    return {"provider": provider, "native_model": native_model, "supported_reasoning_levels": ["off", "high"],
            "available": available}


class MultiProviderWorkflowTests(unittest.TestCase):
    def test_dsh_automatic_selection_preserves_explicit_official_choice(self):
        official = "deepseek-official/deepseek-v4-pro"
        catalog = [model("deepseek_harness", official), model("deepseek_harness", DSH_OPENKODO_1214)]
        self.assertEqual(choose_planner_model(catalog).native_model, DSH_OPENKODO_1214)
        route = route_workflow_template("Change authentication and migration", {"gate_commands": [["pytest"]]},
                                        models_catalog=catalog)
        self.assertEqual({n.model.native_model for n in route.graph.nodes}, {DSH_OPENKODO_1214})
        picked = _pick_model_from_catalog(catalog, provider="deepseek_harness", preferred_model=official,
                                          preferred_reasoning="high")
        self.assertEqual(picked.native_model, official)
        catalog[1]["available"] = False
        self.assertEqual(choose_planner_model(catalog).native_model, official)

    def test_single_dsh_protected_route_keeps_review_gates_and_requires_human(self):
        catalog = [model("deepseek_harness", "deepseek-official/pro"), model("codex", "gpt-6.2-sol", False)]
        route = route_workflow_template("Change authentication and migration", {"gate_commands": [["pytest"]]},
                                        models_catalog=catalog)
        self.assertEqual(route.template_id, "deep")
        self.assertTrue(route.policy_validation.valid, route.policy_validation.violations)
        self.assertFalse(route.independent_reviewer_available)
        self.assertTrue(route.requires_human_confirmation)
        self.assertTrue(route.deliverable)
        self.assertEqual({n.model.provider for n in route.graph.nodes}, {"deepseek_harness"})
        self.assertIn("plan", [n.review_target for n in route.graph.nodes])
        self.assertIn("candidate_diff", [n.review_target for n in route.graph.nodes])
        second = model("opencode", "local/smart")
        stages = pick_adaptive_stage_models(catalog + [second])
        self.assertEqual((stages["1"]["provider"], stages["4"]["provider"]), ("deepseek_harness", "opencode"))
        route = route_workflow_template("Change authentication", {"gate_commands": [["pytest"]]},
                                        models_catalog=catalog + [second])
        self.assertTrue(route.independent_reviewer_available)
        self.assertTrue(route.policy_validation.valid, route.policy_validation.violations)

    def test_new_real_acp_adapters_schedule_readonly_and_persist_accurate_provider(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            store = NiceStore(root / "db.sqlite3")
            try:
                for provider, native, dialect in [("deepseek_harness", "deepseek-official/pro", "dsh"),
                                                  ("opencode", "local/smart", "opencode")]:
                    with self.subTest(provider=provider):
                        catalog = [model(provider, native)]
                        route = route_workflow_template("Inspect project", allow_write=False, models_catalog=catalog)
                        self.assertEqual(route.graph.nodes[0].model.provider, provider)
                        scheduler = WorkflowDagScheduler(store=store, custom_argv_by_provider={
                            provider: [sys.executable, str(FIXTURE.resolve()), dialect]})
                        mission, run = scheduler.create_workflow_mission(repo_root=repo, prompt="Inspect project",
                            title="offline integration", workflow=route.graph, workflow_source="auto_route",
                            allow_write=False, models_catalog=catalog)
                        self.assertEqual(json.loads(run.snapshot_json)["manual_review_provider"], provider)
                        asyncio.run(scheduler.run_workflow(mission.mission_id))
                        node = store.list_latest_workflow_node_runs(mission.mission_id)[0]
                        self.assertEqual(node.status, "completed", node.error_message)
                        self.assertIn("settings", node.output_text)
                        self.assertEqual((node.provider, node.native_model), (provider, native))
                        telemetry = store.list_node_telemetry(mission.mission_id)
                        self.assertEqual([(t.provider, t.native_model) for t in telemetry], [(provider, native)])
            finally:
                store.close()

    def test_worker_bind_and_rescan_report_installed_vs_usable_without_promoting_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            worker = WorkflowWorkerServer(unsafe_test_db=root / "test.sqlite3", default_mock_mode=False,
                                          enable_live_discovery=True, in_stream=io.BytesIO(), out_stream=io.BytesIO())
            loop = asyncio.new_event_loop()
            worker._loop = loop
            thread = threading.Thread(target=loop.run_forever)
            thread.start()
            data = {"opencode": {"ok": True, "installed": True, "authenticated": None, "status": "ready",
                    "models": [{"id": "local/model", "available": True}, {"id": "other/model", "available": False}]},
                    "claude_code": {"ok": True, "installed": True, "authenticated": True, "status": "ready",
                    "models": [{"id": "sonnet", "available": True, "supported_reasoning_efforts": ["high"]}]},
                    "deepseek_harness": {"ok": False, "installed": True, "status": "auth_required",
                    "authenticated": False, "models": []}}
            try:
                with patch("nice.desktop_workflow_worker.discover_provider_capabilities", return_value=data):
                    bound = worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
                    scan = worker._handle_request(2, "discover_models", {"repo_path": str(repo)})
                self.assertEqual(bound["models_catalog"], scan["models_catalog"])
                self.assertCountEqual([m["native_model"] for m in scan["models_catalog"] if m["available"]],
                                      ["local/model", "sonnet"])
                status = {s["provider"]: s for s in bound["providers_status"]}
                self.assertTrue(status["deepseek_harness"]["installed"])
                self.assertFalse(status["deepseek_harness"]["models_available"])
                self.assertTrue(status["claude_code"]["ok"])
                cc, = [m for m in bound["models_catalog"] if m["provider"] == "claude_code"]
                self.assertEqual(cc["supported_reasoning_levels"], ["high"])
            finally:
                if worker._store:
                    worker._store.close()
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5)
                loop.close()

    def test_worker_on_demand_readonly_uses_discovered_model_and_send_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_git_repo(Path(td))
            worker = WorkflowWorkerServer(in_stream=io.BytesIO(), out_stream=io.BytesIO())
            catalog = [model("opencode", "local/smart")]
            def factory(provider, *, cwd):
                self.assertEqual(provider, "opencode")
                return create_adapter(provider, cwd=cwd, custom_argv=[sys.executable, str(FIXTURE.resolve()), "opencode"])
            sent = []
            with patch("nice.desktop_workflow_worker.create_adapter", side_effect=factory):
                run = worker._make_on_demand_planner_callable(repo_root=repo, goal="inspect", allow_write=False,
                    gate_commands=[], catalog=catalog, quotas=[], budget_policy=None, mock_mode=False)
                result = asyncio.run(run("show settings", 1, [], lambda: sent.append(True)))
            self.assertEqual(sent, [True])
            self.assertEqual(json.loads(result)["settings"]["model"], "local/smart")
