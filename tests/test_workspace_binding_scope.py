"""Scope for the desktop task inbox follows the successful native bind."""
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest

from nice.core.models import MissionRecord
from nice.desktop_workflow_worker import WorkflowWorkerServer


class WorkspaceBindingScopeTests(unittest.TestCase):
    def test_current_workspace_labels_its_own_history_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos = [root / "repo-a", root / "repo-b"]
            for repo in repos:
                subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
                subprocess.run(
                    ["git", "-c", "user.name=Nice Test", "-c", "user.email=test@example.org",
                     "commit", "-q", "--allow-empty", "-m", "fixture"],
                    cwd=repo, check=True,
                )
            worker = WorkflowWorkerServer(
                in_stream=BytesIO(), out_stream=BytesIO(), state_root=root / "state",
                default_mock_mode=True, enable_live_discovery=False,
            )
            try:
                for i, repo in enumerate(repos, 1):
                    handle = f"w_{i}"
                    worker._handle_request(i, "bind_workspace", {
                        "repo_path": str(repo), "workspace_handle": handle,
                    })
                    store, _ = worker._require_bound()
                    store.create_mission(MissionRecord(
                        f"history-{i}", "fixture", "goal", str(repo), str(repo / ".git"),
                        "main", "", "completed",
                    ))
                    items = worker._handle_request(i, "list_missions", {"repo_path": str(repo)})["missions"]
                    self.assertEqual([(x["mission_id"], x["workspace_handle"]) for x in items],
                                     [(f"history-{i}", handle)])
            finally:
                if worker._store:
                    worker._store.close()
