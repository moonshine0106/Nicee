import json
from pathlib import Path
import subprocess
import sys
import unittest


class TestDesktopWriterShutdown(unittest.TestCase):
    def test_worker_flushes_ping_reply_and_exits_cleanly_on_eof(self) -> None:
        worker = subprocess.run(
            [sys.executable, "-m", "nice.desktop_workflow_worker", "--mock-mode"],
            cwd=Path(__file__).resolve().parents[1],
            input=b'{"id":7,"method":"ping"}\n',
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(worker.returncode, 0, worker.stderr)
        reply = json.loads(worker.stdout)
        self.assertEqual(reply["id"], 7)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"]["pong"])
