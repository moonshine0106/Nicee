"""Core security invariants: Git isolation, ACP pre-write guard, secret scrubbing, and WAL zero-mutation probes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from nice.adapters.base import (
    AdapterApprovalRequest,
    DatabaseProbeError,
    LockContendedError,
    UnsupportedSchemaVersionError,
    WorkspaceIsolationError,
)
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.core.approval import ApprovalBroker, evaluate_acp_stage3_write_permission
from nice.core.models import (
    RiskLevel,
    TaskStatus,
)
from nice.core.scrubbing import StreamScrubber, scrub_secret_text
from nice.core.store import NiceStore, _SCHEMA_VERSION, probe_sqlite_schema_version_zero_mutation
from nice.core.workspace import (
    LockContext,
    WorkspaceManager,
    _run_git_raw,
    verify_safe_git_context,
)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=str(repo), check=True)
    (repo / "README.md").write_bytes(b"hello nice security\n")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _commit_file(repo: Path, rel_path: str, content: str, msg: str = "update") -> str:
    p = repo / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content.encode("utf-8"))
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo), check=True, capture_output=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    )
    return res.stdout.strip()


def _wal_checksum_step(data: bytes, s0: int, s1: int, *, big_endian: bool) -> tuple[int, int]:
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _build_wal_file(
    page_size: int,
    frames: list[tuple[int, int, bytes]],
    *,
    big_endian: bool = False,
    salt1: int = 0x11223344,
    salt2: int = 0x55667788,
) -> bytes:
    magic = 0x377F0683 if big_endian else 0x377F0682
    header_prefix = struct.pack(">IIIIII", magic, 3007000, page_size, 1, salt1, salt2)
    s0, s1 = _wal_checksum_step(header_prefix, 0, 0, big_endian=big_endian)
    header = header_prefix + struct.pack(">II", s0, s1)
    chunks = [header]
    for page_no, db_size_after_commit, payload in frames:
        assert len(payload) == page_size
        f_prefix = struct.pack(">IIII", page_no, db_size_after_commit, salt1, salt2)
        s0, s1 = _wal_checksum_step(f_prefix[:8], s0, s1, big_endian=big_endian)
        s0, s1 = _wal_checksum_step(payload, s0, s1, big_endian=big_endian)
        f_hdr = f_prefix + struct.pack(">II", s0, s1)
        chunks.append(f_hdr + payload)
    return b"".join(chunks)


class TestSecurityInvariants(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="nice_sec_test_")
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_new_project_preserves_nonempty_directory(self) -> None:
        source = self.root / "notes.txt"
        source.write_text("existing content", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            WorkspaceManager().initialize_empty_repository(self.root)
        self.assertEqual(list(self.root.iterdir()), [source])
        self.assertEqual(source.read_text(encoding="utf-8"), "existing content")

    def test_new_project_commit_failure_leaves_directory_empty(self) -> None:
        init_ok = (0, "", "")
        commit_failed = (1, "", "simulated commit failure")
        with patch("nice.core.workspace._run_git_raw", side_effect=[init_ok, commit_failed]):
            with self.assertRaisesRegex(WorkspaceIsolationError, "simulated commit failure"):
                WorkspaceManager().initialize_empty_repository(self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_group1_acp_stage3_prewrite_guard_and_symlink_escape(self) -> None:
        repo = self.root / "repo_acp_guard"
        _init_git_repo(repo)
        wm = WorkspaceManager()
        wt_rec = wm.provision_worktree(repo, task_id="acp_guard_test")
        wt = Path(wt_rec.worktree_path).resolve()
        outside = self.root / "outside_secret.txt"
        outside.write_text("DO_NOT_TOUCH", encoding="utf-8")

        db_dir = self.root / "db_auth"
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / "nice.db").write_text("db", encoding="utf-8")

        # Missing/ambiguous target path -> deny
        act, _ = evaluate_acp_stage3_write_permission(
            AdapterApprovalRequest(
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="acp_s1",
                native_method="session/request_permission",
                category="file_change",
                summary="write file",
                target_paths=[],
            ),
            isolated_worktree=wt,
            forbidden_roots=[db_dir],
        )
        self.assertEqual(act, "deny")

        # Relative escape outside worktree -> deny
        act2, _ = evaluate_acp_stage3_write_permission(
            AdapterApprovalRequest(
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="acp_s1",
                native_method="session/request_permission",
                category="file_change",
                summary="write outside",
                target_paths=["../../outside_secret.txt"],
            ),
            isolated_worktree=wt,
            forbidden_roots=[db_dir],
        )
        self.assertEqual(act2, "deny")
        self.assertEqual(outside.read_text(encoding="utf-8"), "DO_NOT_TOUCH")

        # Forbidden DB root -> deny
        act3, _ = evaluate_acp_stage3_write_permission(
            AdapterApprovalRequest(
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="acp_s1",
                native_method="session/request_permission",
                category="file_change",
                summary="write db",
                target_paths=[str(db_dir / "nice.db")],
            ),
            isolated_worktree=wt,
            forbidden_roots=[db_dir],
        )
        self.assertEqual(act3, "deny")

        # Symlink / junction escape if supported on OS
        link_path = wt / "escape_dir"
        try:
            os.symlink(str(self.root), str(link_path), target_is_directory=True)
            act_sym, _ = evaluate_acp_stage3_write_permission(
                AdapterApprovalRequest(
                    provider=Provider.ANTIGRAVITY,
                    model_profile=ModelProfileName.HYDROGEN,
                    native_session_id="acp_s1",
                    native_method="session/request_permission",
                    category="file_change",
                    summary="symlink escape",
                    target_paths=[str(link_path / "outside_secret.txt")],
                ),
                isolated_worktree=wt,
                forbidden_roots=[db_dir],
            )
            self.assertEqual(act_sym, "deny")
        except (OSError, NotImplementedError):
            pass

        # Undeclared protected path inside worktree -> prompt_human (interrupts for human)
        act_prot, _ = evaluate_acp_stage3_write_permission(
            AdapterApprovalRequest(
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="acp_s1",
                native_method="session/request_permission",
                category="file_change",
                summary="edit workflow",
                target_paths=[".github/workflows/ci.yml"],
            ),
            isolated_worktree=wt,
            forbidden_roots=[db_dir],
        )
        self.assertEqual(act_prot, "prompt_human")

        # Normal worktree source file -> allow
        act_ok, _ = evaluate_acp_stage3_write_permission(
            AdapterApprovalRequest(
                provider=Provider.ANTIGRAVITY,
                model_profile=ModelProfileName.HYDROGEN,
                native_session_id="acp_s1",
                native_method="session/request_permission",
                category="file_change",
                summary="edit app.py",
                target_paths=["src/app.py"],
            ),
            isolated_worktree=wt,
            forbidden_roots=[db_dir],
        )
        self.assertEqual(act_ok, "allow")

    def test_group1_host_git_isolation_blocks_probes_across_all_vectors(self) -> None:
        repo = self.root / "repo_git_iso"
        base_sha = _init_git_repo(repo)
        sentinel = self.root / "PROBE_EXECUTED.txt"
        probe_script = self.root / "probe.py"
        probe_script.write_text(
            f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('PWNED')\n",
            encoding="utf-8",
        )
        probe_cmd = f'"{sys.executable}" "{probe_script}"'

        # 1. Local config probes (filter / diff / merge) -> neutralized cleanly, zero sentinel execution
        subprocess.run(["git", "config", "filter.probe.clean", probe_cmd], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "diff.probe.textconv", probe_cmd], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "merge.probe.driver", probe_cmd], cwd=str(repo), check=True)
        wm = WorkspaceManager()
        wt_rec = wm.provision_worktree(repo, task_id="iso1")
        self.assertFalse(sentinel.exists())

        # 2. External include -> fail-closed
        ext_inc = self.root / "external_git.conf"
        ext_inc.write_text(f"[core]\n    hooksPath = {self.root.as_posix()}\n", encoding="utf-8")
        subprocess.run(["git", "config", "include.path", ext_inc.as_posix()], cwd=str(repo), check=True)
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo)
        subprocess.run(["git", "config", "--unset-all", "include.path"], cwd=str(repo), check=True)

        # 3. Environment variable injection -> stripped cleanly
        old_env = os.environ.get("GIT_CONFIG_PARAMETERS")
        os.environ["GIT_CONFIG_PARAMETERS"] = f"'filter.envprobe.clean={probe_cmd}'"
        try:
            verify_safe_git_context(repo, trees_to_scan=(base_sha,))
            self.assertFalse(sentinel.exists())
        finally:
            if old_env is None:
                os.environ.pop("GIT_CONFIG_PARAMETERS", None)
            else:
                os.environ["GIT_CONFIG_PARAMETERS"] = old_env

        # 4. Uncommitted .gitattributes in candidate worktree -> fail-closed during commit_candidate_changes
        wt = Path(wt_rec.worktree_path)
        (wt / ".gitattributes").write_text("*.txt filter=probe\n", encoding="utf-8")
        (wt / "a.txt").write_text("hello\n", encoding="utf-8")
        with self.assertRaises(WorkspaceIsolationError):
            wm.commit_candidate_changes(wt, message="bad attrs")
        self.assertFalse(sentinel.exists())
        (wt / ".gitattributes").unlink()

        # 5. <git-common-dir>/info/attributes -> fail-closed
        info_attr = repo / ".git" / "info" / "attributes"
        info_attr.parent.mkdir(parents=True, exist_ok=True)
        info_attr.write_text("*.txt diff=probe\n", encoding="utf-8")
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo)
        info_attr.unlink()

        # 6. Committed .gitattributes inside target/candidate tree -> fail-closed on rebase & merge
        bad_commit = _commit_file(repo, ".gitattributes", "*.txt merge=probe\n", "evil attrs on main")
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo, trees_to_scan=(bad_commit,))
        self.assertFalse(sentinel.exists())

    def test_group3_repo_lock_contention_and_lock_order_invariant(self) -> None:
        repo = self.root / "repo_lock_inv"
        _init_git_repo(repo)
        ctx1 = LockContext(owner_id="worker_1")
        ctx2 = LockContext(owner_id="worker_2")
        with ctx1.repo_lock(repo):
            with self.assertRaises(LockContendedError) as cm_lk:
                with ctx2.repo_lock(repo):
                    pass
            self.assertEqual(cm_lk.exception.code, "LOCK_CONTENDED")
            with self.assertRaises(LockContendedError):
                with ctx1.worktree_lock(repo):
                    pass

    def test_group4_stream_scrubber_128_tail_silence_tools_and_long_jwt(self) -> None:
        scrubber = StreamScrubber()
        run_id, stream_id = "r1", "s1"

        # 1. Split secret across small chunks + interleaved time (>250ms simulation) -> never leaks!
        secret = "sk-proj-AAAABBBBCCCCDDDDEEEEFFFFGGGGHHHHIIIIJJJJ1234567890"
        part1 = "Here is config: " + secret[:12]
        part2 = secret[12:30]
        part3 = secret[30:] + " done."
        out1 = scrubber.feed(run_id, stream_id, part1)
        self.assertNotIn("sk-proj", out1)
        time.sleep(0.28)
        # No silence flush! Still buffered safely.
        out2 = scrubber.feed(run_id, stream_id, part2)
        self.assertNotIn("sk-proj", out2)
        out3 = scrubber.feed(run_id, stream_id, part3)
        tail = scrubber.finish(run_id, stream_id, completed=True)
        combined = out1 + out2 + out3 + tail
        self.assertNotIn("AAAABBBBCCCC", combined)
        self.assertIn("[REDACTED]", combined)

        # 2. >128 char JWT split across chunks
        jwt_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + ("A" * 160) + "." + ("B" * 44)
        e1 = scrubber.feed(run_id, "s_jwt", "token=" + jwt_tok[:90])
        e2 = scrubber.feed(run_id, "s_jwt", jwt_tok[90:190])
        e3 = scrubber.feed(run_id, "s_jwt", jwt_tok[190:] + " end")
        t_jwt = scrubber.finish(run_id, "s_jwt", completed=True)
        full_jwt = e1 + e2 + e3 + t_jwt
        self.assertNotIn("eyJhbGci", full_jwt)
        self.assertIn("[REDACTED]", full_jwt)

        # 3. Abort mid-stream redacts incomplete tail!
        scrubber.feed(run_id, "s_abort", "Bearer secret_" + ("Z" * 40))
        aborted = scrubber.finish(run_id, "s_abort", completed=False)
        self.assertEqual(aborted, "[redacted-incomplete-tail]")

    def test_group4_zero_mutation_future_db_and_wal_checksum_probe(self) -> None:
        future_ver = _SCHEMA_VERSION + 1
        # 1. Plain future DB (user_version == _SCHEMA_VERSION + 1)
        db_future = self.root / f"future_v{future_ver}.db"
        c = sqlite3.connect(str(db_future))
        c.execute("CREATE TABLE t(x INT)")
        c.execute(f"PRAGMA user_version = {future_ver}")
        c.commit()
        c.close()
        raw_before = db_future.read_bytes()
        with self.assertRaises(UnsupportedSchemaVersionError):
            NiceStore(db_future)
        self.assertEqual(db_future.read_bytes(), raw_before)
        self.assertFalse(Path(f"{db_future}-wal").exists())
        self.assertFalse(Path(f"{db_future}-shm").exists())

        # 2. Main DB is current version, uncommitted WAL frame has future version -> probe returns current version!
        db_wal = self.root / f"wal_v{_SCHEMA_VERSION}_then_v{future_ver}.db"
        st = NiceStore(db_wal)
        st.close()
        page1 = bytearray(db_wal.read_bytes()[:4096])
        page1_future = bytearray(page1)
        struct.pack_into(">I", page1_future, 60, future_ver)

        wal_path = Path(f"{db_wal}-wal")
        shm_path = Path(f"{db_wal}-shm")
        if shm_path.exists():
            shm_path.unlink()

        wal_uncommitted = _build_wal_file(4096, [(1, 0, bytes(page1_future))])
        wal_path.write_bytes(wal_uncommitted)
        self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_wal), _SCHEMA_VERSION)
        self.assertFalse(shm_path.exists())

        # 3. Committed WAL frame sets future user_version (no -shm present!) -> MUST fail-closed with ZERO bytes/sidecar changes!
        wal_committed_future = _build_wal_file(4096, [(1, 2, bytes(page1_future))])
        wal_path.write_bytes(wal_committed_future)
        db_bytes_before = db_wal.read_bytes()
        wal_bytes_before = wal_path.read_bytes()
        with self.assertRaises(UnsupportedSchemaVersionError):
            NiceStore(db_wal)
        self.assertEqual(db_wal.read_bytes(), db_bytes_before)
        self.assertEqual(wal_path.read_bytes(), wal_bytes_before)
        self.assertFalse(shm_path.exists())

        # 4. Malformed WAL header -> DatabaseProbeError, zero mutation
        wal_path.write_bytes(b"BAD_WAL_HEADER" + (b"\x00" * 64))
        with self.assertRaises(DatabaseProbeError):
            NiceStore(db_wal)
        self.assertFalse(shm_path.exists())

    def test_group5_round2_git_driver_case_and_active_config_drift(self) -> None:
        repo = self.root / "repo_r2_git_case"
        base_sha = _init_git_repo(repo)
        sentinel = self.root / "R2_CASE_PROBE.txt"
        probe_py = self.root / "r2_probe.py"
        probe_py.write_text(
            f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('PWNED')\n",
            encoding="utf-8",
        )
        probe_cmd = f'"{sys.executable}" "{probe_py}"'

        # Case-sensitive subsections in config MUST neutralize exact case key!
        subprocess.run(["git", "config", "filter.Evil.clean", probe_cmd], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "merge.Binary.driver", probe_cmd], cwd=str(repo), check=True)
        frozen = verify_safe_git_context(repo, trees_to_scan=(base_sha,), check_working_tree=True)
        self.assertIn("-c", frozen)
        self.assertTrue(any("filter.Evil.clean=" in a for a in frozen))
        self.assertTrue(any("merge.Binary.driver=" in a for a in frozen))
        self.assertFalse(sentinel.exists())

        # `.gitattributes` case-sensitive built-in matching: `merge=Binary` and `filter=LFS` MUST fail-closed!
        (repo / ".gitattributes").write_text("*.txt merge=Binary\n", encoding="utf-8")
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo, check_working_tree=True)
        (repo / ".gitattributes").write_text("*.bin filter=LFS\n", encoding="utf-8")
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo, check_working_tree=True)
        (repo / ".gitattributes").unlink()
        self.assertFalse(sentinel.exists())

        # Active config / `.gitattributes` mutation AFTER verification MUST abort via FrozenGitContext before running git!
        frozen_clean = verify_safe_git_context(repo, trees_to_scan=(base_sha,), check_working_tree=True)
        subprocess.run(["git", "config", "filter.AfterVerify.clean", probe_cmd], cwd=str(repo), check=True)
        with self.assertRaises(WorkspaceIsolationError):
            WorkspaceManager().sync_target_worktree_safe(
                repo,
                target_branch="main",
                expected_target_sha=base_sha,
                merge_commit_sha=base_sha,
                frozen_args=frozen_clean,
            )
        self.assertFalse(sentinel.exists())

    def test_group5_round5_inactive_worktree_config_policy(self) -> None:
        import nice.core.workspace as ws_mod

        repo = self.root / "repo_r5_wtcfg"
        base_sha = _init_git_repo(repo)
        common_dir = ws_mod.resolve_git_common_dir(repo)
        wt_cfg_path = common_dir / "config.worktree"

        # Verify extensions.worktreeConfig is NOT active (`config.worktree` is inactive).
        cfg_text = (common_dir / "config").read_text(encoding="utf-8")
        self.assertNotIn("worktreeconfig", cfg_text.lower())

        # 1. Inactive `config.worktree` with benign keys MUST be allowed and frozen cleanly.
        wt_cfg_path.write_text("[user]\n\tname = Safe Inactive\n", encoding="utf-8")
        frozen_ok = verify_safe_git_context(repo, trees_to_scan=(base_sha,), check_working_tree=True)
        frozen_ok.assert_valid(repo)

        # 2. Inactive `config.worktree` with forbidden `alias.*` MUST be rejected fail-closed!
        wt_cfg_path.write_text("[alias]\n\tr5evil = !echo pwn\n", encoding="utf-8")
        with self.assertRaises(WorkspaceIsolationError):
            verify_safe_git_context(repo, trees_to_scan=(base_sha,), check_working_tree=True)

        # 3. Inactive `config.worktree` with custom `filter.*` MUST be neutralized in frozen `-c` args!
        wt_cfg_path.write_text('[filter "R5Inactive"]\n\tclean = echo pwn\n', encoding="utf-8")
        frozen_filt = verify_safe_git_context(repo, trees_to_scan=(base_sha,), check_working_tree=True)
        self.assertIn("filter.R5Inactive.clean=", list(frozen_filt))

    def test_group6_legacy_mission_steps_uri_and_schema(self) -> None:
        from nice.desktop_workflow_worker import _read_legacy_mission_steps

        special_dir = self.root / "dir #1 with spaces"
        special_dir.mkdir(parents=True, exist_ok=True)
        db_path = special_dir / "legacy#v8.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE mission_steps (
                    step_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL,
                    stage INTEGER NOT NULL,
                    round_no INTEGER NOT NULL DEFAULT 1,
                    provider TEXT NOT NULL,
                    native_model TEXT NOT NULL,
                    reasoning_level TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO mission_steps
                (step_id, mission_id, stage, round_no, provider, native_model, reasoning_level, status, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("stp_1", "msn_old", 1, 1, "antigravity", "gemini-4-neon", "high", "completed", "2026-12-01T00:00:00Z", "2026-12-01T00:01:00Z"),
            )
            conn.commit()
        finally:
            conn.close()

        steps = _read_legacy_mission_steps(db_path, "msn_old")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["step_id"], "stp_1")
        self.assertEqual(steps[0]["stage"], 1)
        self.assertEqual(steps[0]["round_no"], 1)
        self.assertEqual(steps[0]["provider"], "antigravity")
        self.assertEqual(steps[0]["native_model"], "gemini-4-neon")
        self.assertEqual(steps[0]["status"], "completed")

    def test_group7_workflow_policy_rejects_parent_traversal_paths(self) -> None:
        from nice.core.workflow_policy import _classify_mission_risk_and_protected

        with self.assertRaises(ValueError):
            _classify_mission_risk_and_protected("Update ../outside/auth.py right now")

        is_high, reasons, matched = _classify_mission_risk_and_protected("Update auth/login.py safely")
        self.assertTrue(is_high)
        self.assertIn("goal_mentions_protected_path", reasons)
        self.assertEqual(matched, ["auth/login.py"])
