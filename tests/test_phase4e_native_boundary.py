import io
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

from nice.desktop_workflow_worker import WorkflowWorkerServer
from test_phase4e_unattended import _future_iso, _init_temp_git_repo


class NativeConsentBoundary(unittest.TestCase):
    def test_pending_consent_does_not_stall_control_and_cannot_sign_after_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            worker = WorkflowWorkerServer(unsafe_test_db=root / "state.db", default_mock_mode=True,
                                          in_stream=io.BytesIO(), out_stream=io.BytesIO())
            worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
            entered, release = threading.Event(), threading.Event()
            replies = queue.Queue()
            def confirm(*_):
                entered.set()
                return release.wait(3)
            def request(n, method, **args):
                worker._dispatch_line(json.dumps({"id": n, "method": method, "params": {
                    "repo_path": str(repo), **args}}).encode())
            try:
                with patch("nice.desktop_workflow_worker._confirm_project_policy_native", side_effect=confirm), \
                        patch.object(worker, "_emit_control", side_effect=replies.put):
                    request(2, "sign_project_policy", target_branch="main", allowed_write_globs=["src/**"], expires_at=_future_iso())
                    self.assertTrue(entered.wait(2))
                    request(3, "get_project_policy")
                    self.assertIsNone(replies.get(timeout=2)["result"]["policy"])
                    request(4, "sign_project_policy")
                    self.assertEqual(replies.get(timeout=2)["error"]["code"], "POLICY_CONFIRMATION_PENDING")
                    worker._shutdown_event.set()
                    release.set()
                    self.assertEqual(replies.get(timeout=2)["error"]["code"], "POLICY_CONFIRMATION_STALE")
                    self.assertEqual(worker._store.list_project_policies(), [])
            finally:
                release.set()
                worker._store.close()
