"""Regression tests for the per-mission retained event stream."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from nice.core.models import MissionEventRecord, MissionRecord
from nice.core.store import NiceStore


class MissionEventRetentionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = NiceStore(Path(root) / "nice.db")
        self.addCleanup(self.store.close)
        for mid in ("a", "b"):
            self.store.create_mission(MissionRecord(mid, mid, "", root, "", "main", "", "running"))

    def append(self, mid):
        event = MissionEventRecord(None, mid, None, None, None, "test")
        return self.store.append_mission_event(event).seq

    def seqs(self, mid, *, since_seq=0, limit=6000):
        return [e.seq for e in self.store.list_mission_events(mid, since_seq=since_seq, limit=limit)]

    def test_real_cap_and_replay_across_interleaved_seq_gap(self):
        # Seed in one statement so this boundary test doesn't need 4,999 disk commits.
        self.store._conn.execute("""
            WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM n WHERE i < 4999)
            INSERT INTO mission_events(mission_id, kind, ts) SELECT 'a', 'seed', '' FROM n
        """)
        other = self.append("b")
        at_cap = self.append("a")
        self.assertEqual(self.seqs("a"), [*range(1, 5000), at_cap])
        newest = self.append("a")
        self.assertEqual(self.seqs("a"), [*range(2, 5000), at_cap, newest])
        self.assertEqual(self.seqs("a", since_seq=4999, limit=1), [at_cap])
        self.assertEqual(self.seqs("a", since_seq=at_cap), [newest])
        self.assertEqual(self.seqs("b"), [other])

    def test_one_append_repairs_oversize_mission_without_touching_its_neighbor(self):
        a, b = [], []
        for _ in range(5):
            a.append(self.append("a"))
            b.append(self.append("b"))
        with patch("nice.core.store.MAX_MISSION_EVENTS_PER_MISSION", 2):
            newest = self.append("a")
        self.assertEqual(self.seqs("a"), [a[-1], newest])
        self.assertEqual(self.seqs("b"), b)
        with patch("nice.core.store.MAX_MISSION_EVENTS_PER_MISSION", 0):
            self.append("a")
        self.assertEqual(self.seqs("a"), [])
        self.assertEqual(self.seqs("b"), b)

    def test_failed_trim_rolls_back_append(self):
        with patch("nice.core.store.MAX_MISSION_EVENTS_PER_MISSION", 1):
            first = self.append("a")
            self.store._conn.execute("""
                CREATE TEMP TRIGGER reject_trim BEFORE DELETE ON mission_events
                BEGIN SELECT RAISE(ABORT, 'trim rejected'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "trim rejected"):
                self.append("a")
            self.assertEqual(self.seqs("a"), [first])
            self.store._conn.execute("DROP TRIGGER reject_trim")
            next_seq = self.append("a")
        self.assertEqual(self.seqs("a"), [next_seq])
