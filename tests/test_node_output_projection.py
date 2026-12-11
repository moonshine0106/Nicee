"""Desktop node output: narrow reads, without changing NDJSON pagination semantics."""

from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from nice.core.models import MissionRecord, WorkflowNodeRunRecord, WorkflowRunRecord
from nice.core.store import NiceStore
from nice.desktop_workflow_worker import derive_authoritative_db_path


class NodeOutputProjectionTests(unittest.TestCase):
    def test_store_reads_only_output_and_lookup_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = NiceStore(Path(tmp) / "nice.db")
            columns = set()

            def observe(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and table == "workflow_node_runs":
                    columns.add(column)
                return sqlite3.SQLITE_OK

            try:
                store._conn.set_authorizer(observe)
                self.assertIsNone(store.get_workflow_node_output_row("missing", "n"))
                self.assertEqual(columns, {"mission_id", "node_id", "attempt_no", "status",
                                           "review_verdict", "output_text"})
            finally:
                store.close()

    def test_worker_pages_across_attempts_and_workspaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            repos = [root / "first", root / "second"]
            for repo in repos:
                subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, check=True)

            common, db, _ = derive_authoritative_db_path(repos[0], state_root=state)
            text = "甲🐉e\u0301\0乙\r\n末"
            blob = b"\x00\xff"
            store = NiceStore(db)
            try:
                mission = MissionRecord("m", "title", "", str(repos[0]), str(common), "main", "", "completed")
                nodes = [WorkflowNodeRunRecord(f"id{i}", "m", "n", "plan", "", attempt_no=i,
                                               status="completed", review_verdict="approved", output_text=value)
                         for i, value in enumerate([text, "", ""], 1)]
                store.create_workflow_run(mission, WorkflowRunRecord("m", "{}", "hash"), nodes)
                # SQLite permits legacy BLOBs even in a TEXT NOT NULL column.
                store._conn.execute("UPDATE workflow_node_runs SET output_text=? WHERE id='id3'", (blob,))
            finally:
                store.close()

            requests = []
            def send(method, **params):
                req_id = len(requests) + 1
                requests.append({"id": req_id, "method": method, "params": params})
                return req_id

            method = "get_workflow_node_output"
            target = {"mission_id": "m", "node_id": "n"}
            unbound = send(method, **target)
            bind = send("bind_workspace", repo_path=str(repos[0]))
            expected_pages = {}
            for attempt, value, offset, limit in [
                (1, text, 0, 2), (1, text, 2, 3), (1, text, 5, 2), (1, text, 7, 2),
                (1, text, 2**100, 1), (2, "", 8, 180_000), (3, str(blob), 1, 5),
            ]:
                rid = send(method, **target, attempt_no=attempt, offset=offset, limit=limit)
                start = min(len(value), offset)
                end = min(len(value), start + limit)
                expected_pages[rid] = {**target, "attempt_no": attempt, "status": "completed",
                                       "review_verdict": "approved", "offset": start, "limit": limit,
                                       "total_chars": len(value), "has_more": end < len(value),
                                       "next_offset": end if end < len(value) else None,
                                       "output_text": value[start:end]}
            default = send(method, **target)
            missing = send(method, **target, attempt_no=4)
            invalid = send(method, **target, limit=180_001)
            switched = send("bind_workspace", repo_path=str(repos[1]))
            not_in_workspace = send(method, **target)

            script = Path(__file__).resolve().parents[1] / "nice" / "desktop_workflow_worker.py"
            run = subprocess.run([sys.executable, "-s", "-E", str(script), "--state-root", str(state), "--mock-mode"],
                                 input="".join(json.dumps(r) + "\n" for r in requests).encode(),
                                 capture_output=True, timeout=30, check=True)
            responses = {r["id"]: r for line in run.stdout.splitlines() if "id" in (r := json.loads(line))}
            for rid in (bind, switched):
                self.assertTrue(responses[rid]["ok"], responses[rid])
            for rid, expected in expected_pages.items():
                self.assertEqual(responses[rid], {"id": rid, "ok": True, "result": expected})
            self.assertEqual((responses[default]["result"]["output_text"], responses[default]["result"]["limit"]),
                             (text, 120_000))
            for rid, code in [(unbound, "WORKSPACE_NOT_BOUND"), (missing, "WORKFLOW_NODE_NOT_FOUND"),
                              (invalid, "INVALID_PARAMS"), (not_in_workspace, "WORKFLOW_NODE_NOT_FOUND")]:
                self.assertEqual(responses[rid]["error"]["code"], code)
