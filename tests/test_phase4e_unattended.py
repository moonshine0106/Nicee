"""Phase 4E T0 + T1 test suite (0 live models): Schema v12 migration, signed project policies,
zero-TOCTOU approval & local dual-SHA CAS auto-merge, and bounded L2/L3 self-healing loop.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nice.adapters.base import (
    AdapterApprovalRequest,
    DatabaseProbeError,
    DeferredApprovalReply,
    MissionError,
)
from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.codex import CodexAdapter
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.core.approval import ApprovalBroker
from nice.core.models import (
    MissionRecord,
    QualityGateResult,
    WorkflowMergeAuthorizationRecord,
    utc_now_iso,
)
from nice.core.project_policy import (
    build_signed_project_policy,
    compute_repo_common_dir_sha256,
    evaluate_policy_approval_request,
    evaluate_policy_command,
    evaluate_policy_path,
    is_policy_currently_valid,
)
from tests.strict_gate_fixture import FixtureStrictGate
from nice.core.store import (
    NiceStore,
    _SCHEMA_VERSION,
    probe_sqlite_schema_version_zero_mutation,
)
from nice.core.workflow_candidates import classify_gate_failure
from nice.core.workflow_graph import parse_and_validate_workflow_graph
from nice.core.workflow_scheduler import WorkflowDagScheduler, WorkflowNodeExecutionResult
from nice.core.workspace import (
    WorkspaceManager,
    capture_git_snapshot,
    get_branch_head_sha,
    resolve_git_common_dir,
)
from nice.desktop_workflow_worker import WorkerProtocolError, WorkflowWorkerServer


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_temp_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "tester@nice.local")
    _git(repo, "config", "user.name", "Nice Tester")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "readme.md").write_text("# Demo\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _past_iso(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _build_v11_db_with_wal_row(db_path: Path) -> None:
    """Create a realistic Schema v11 database with an uncheckpointed WAL row."""
    store = NiceStore(db_path)
    store.close()
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    # Roll back to exact v11 schema shape (no project_policies table, no policy columns on merge auth)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DROP TABLE IF EXISTS project_policies")
    conn.execute("DROP TABLE IF EXISTS workflow_merge_authorizations")
    conn.execute(
        """
        CREATE TABLE workflow_merge_authorizations (
            approval_id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
            candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
            owner_generation INTEGER NOT NULL,
            receipt_id TEXT NOT NULL,
            binding_snapshot_sha256 TEXT NOT NULL,
            target_base_commit_sha TEXT NOT NULL,
            candidate_ref TEXT NOT NULL,
            reviewed_candidate_sha TEXT NOT NULL,
            target_ref TEXT NOT NULL,
            old_target_sha TEXT NOT NULL,
            diff_sha256 TEXT NOT NULL,
            gate_receipt_ids_sha256 TEXT NOT NULL,
            expected_merge_commit_oid TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'authorized',
            cas_failed_explicitly INTEGER NOT NULL DEFAULT 0,
            worktree_sync_status TEXT NOT NULL DEFAULT 'pending',
            merged_commit_sha TEXT,
            revoked_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("PRAGMA user_version = 11")
    conn.execute("COMMIT")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # Write a WAL-only row after checkpoint so uncheckpointed WAL frames exist!
    now = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        """
        INSERT INTO missions (
            mission_id, title, goal, repo_root, repo_common_dir, target_branch,
            base_commit_sha, status, current_stage, owner_generation, stage_models_json,
            gate_commands_json, gate_commands_sha256, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "msn_wal_v11",
            "WAL Survivor",
            "Survive v11->v12 migration",
            "/tmp/repo",
            "/tmp/repo/.git",
            "main",
            "1" * 40,
            "completed",
            4,
            1,
            "{}",
            "[]",
            "",
            now,
            now,
        ),
    )
    conn.execute("COMMIT")
    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("BEGIN")
    holder.execute("SELECT COUNT(*) FROM missions").fetchone()
    conn.close()
    main_bytes = db_path.read_bytes()
    wal_path = Path(f"{db_path}-wal")
    wal_bytes = wal_path.read_bytes() if wal_path.exists() else b""
    holder.execute("ROLLBACK")
    holder.close()
    db_path.write_bytes(main_bytes)
    wal_path.write_bytes(wal_bytes)
    shm_path = Path(f"{db_path}-shm")
    if shm_path.exists():
        shm_path.unlink()


def _make_lean_write_graph() -> dict:
    return {
        "format_version": 2,
        "nodes": [
            {
                "node_id": "node_implement",
                "kind": "execute",
                "title": "实现与门禁",
                "model": {
                    "provider": "antigravity",
                    "native_model": "gemini-4-hydrogen",
                    "reasoning_level": "medium",
                },
                "instructions": "",
                "execution_mode": "modify_code",
                "gate_policy": "run",
                "position": {"x": 120, "y": 140},
            },
            {
                "node_id": "node_code_review",
                "kind": "review",
                "title": "独立终审",
                "model": {
                    "provider": "codex",
                    "native_model": "gpt-6.2-sol",
                    "reasoning_level": "high",
                },
                "instructions": "",
                "review_target": "candidate_diff",
                "position": {"x": 440, "y": 140},
            },
        ],
        "edges": [
            {
                "edge_id": "e_impl_rev",
                "source_node_id": "node_implement",
                "target_node_id": "node_code_review",
            }
        ],
    }


class Phase4ESchemaAndPolicyTests(unittest.TestCase):
    def test_e1_schema_v11_to_v12_migration_wal_backup_lock_contention_and_ddl_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_mig_") as td:
            root = Path(td)
            # 1. Clean upgrade from v11 with uncheckpointed WAL frames + consistent .v11.bak
            db_ok = root / "ok.db"
            _build_v11_db_with_wal_row(db_ok)
            self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_ok), 11)
            wal_file = Path(f"{db_ok}-wal")
            self.assertTrue(wal_file.exists() and wal_file.stat().st_size > 0)

            store = NiceStore(db_ok)
            try:
                self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_ok), _SCHEMA_VERSION)
                self.assertEqual(_SCHEMA_VERSION, 12)
                self.assertIsNotNone(store.get_mission("msn_wal_v11"))
                # Verify new table and columns exist
                tables = {
                    r["name"]
                    for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertIn("project_policies", tables)
                wma_cols = {
                    r["name"]
                    for r in store._conn.execute("PRAGMA table_info(workflow_merge_authorizations)").fetchall()
                }
                self.assertIn("policy_id", wma_cols)
                self.assertIn("policy_version_sha256", wma_cols)

                # DB-level CHECK(allow_network = 0) constraint MUST reject allow_network=1
                with self.assertRaises(sqlite3.IntegrityError):
                    store._conn.execute(
                        """
                        INSERT INTO project_policies (
                            policy_id, repo_common_dir_sha256, policy_version_sha256, target_branch,
                            allow_network, signed_at, expires_at
                        ) VALUES ('pol_badnet', ?, ?, 'main', 1, ?, ?)
                        """,
                        ("a" * 64, "b" * 64, utc_now_iso(), _future_iso()),
                    )
            finally:
                store.close()

            bak_path = Path(f"{db_ok}.v11.bak")
            self.assertTrue(bak_path.exists())
            bak_conn = sqlite3.connect(str(bak_path))
            try:
                self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 11)
                row = bak_conn.execute("SELECT mission_id FROM missions WHERE mission_id = 'msn_wal_v11'").fetchone()
                self.assertIsNotNone(row, "Backup .v11.bak MUST contain the uncheckpointed WAL row!")
            finally:
                bak_conn.close()

            # 2. Concurrent open SQLite connection MUST fail closed with MIGRATION_LOCK_CONTENDED
            db_busy = root / "busy.db"
            _build_v11_db_with_wal_row(db_busy)
            holder = sqlite3.connect(str(db_busy), isolation_level=None)
            try:
                holder.execute("BEGIN")
                holder.execute("SELECT COUNT(*) FROM missions").fetchone()
                with self.assertRaises(DatabaseProbeError) as lock_err:
                    NiceStore(db_busy)
                self.assertIn("MIGRATION_LOCK_CONTENDED", str(lock_err.exception))
                self.assertFalse(Path(f"{db_busy}.v11.bak").exists())
                self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_busy), 11)
            finally:
                holder.execute("ROLLBACK")
                holder.close()

            # 3. Simulated DDL failure MUST roll back atomically (stays at v11 with no partial project_policies)
            db_rb = root / "rollback.db"
            _build_v11_db_with_wal_row(db_rb)

            def _boom() -> None:
                raise sqlite3.OperationalError("simulated_v12_ddl_failure")

            with self.assertRaises(DatabaseProbeError) as rb_err:
                NiceStore(db_rb, _migration_test_hook=_boom)
            self.assertIn("MIGRATION_DDL_FAILED", str(rb_err.exception))
            self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_rb), 11)
            chk = sqlite3.connect(str(db_rb))
            try:
                tbls = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("project_policies", tbls)
            finally:
                chk.close()

    def test_e1_policy_red_lines_protected_paths_traversal_commands_and_tamper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_pol_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            repo_sha = compute_repo_common_dir_sha256(repo)

            # Reject unsigned, allow_network=True, past expiry, auto_merge without gates, forbidden commands
            with self.assertRaises(MissionError):
                build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    expires_at=_future_iso(),
                    signed_by_human=False,
                )
            with self.assertRaises(MissionError) as net_err:
                build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allow_network=True,
                    expires_at=_future_iso(),
                )
            self.assertEqual(net_err.exception.code, "POLICY_NETWORK_FORBIDDEN")
            with self.assertRaises(MissionError):
                build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    auto_merge_local=True,
                    gate_commands=[],
                    expires_at=_future_iso(),
                )
            with self.assertRaises(MissionError):
                build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allowed_command_prefixes=[["git", "push"]],
                    expires_at=_future_iso(),
                )
            with self.assertRaises(MissionError):
                build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allowed_command_prefixes=[["bash"]],
                    expires_at=_future_iso(),
                )

            # Even with wildcard `**`, protected paths MUST escalate to human, and `.git`/traversal/DB MUST deny!
            wide_pol = build_signed_project_policy(
                repo_common_dir_sha256=repo_sha,
                target_branch="main",
                allowed_write_globs=["**"],
                allowed_command_prefixes=[["pytest"], ["python", "-m", "unittest"]],
                expires_at=_future_iso(),
            )
            act_ok, _ = evaluate_policy_path("src/calc.py", worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_ok, "allow")

            act_prot, _ = evaluate_policy_path(".github/workflows/ci.yml", worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_prot, "prompt_human")

            act_env, _ = evaluate_policy_path(".env.production", worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_env, "prompt_human")

            act_trav, _ = evaluate_policy_path("../outside.py", worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_trav, "deny")

            act_git, _ = evaluate_policy_path(".git/config", worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_git, "deny")

            db_file = root / "nice.db"
            db_file.write_text("", encoding="utf-8")
            act_db, _ = evaluate_policy_path(str(db_file), worktree_root=repo, policy=wide_pol)
            self.assertEqual(act_db, "deny")

            # Narrow globs reject out-of-scope paths
            narrow_pol = build_signed_project_policy(
                repo_common_dir_sha256=repo_sha,
                target_branch="main",
                allowed_write_globs=["src/**"],
                allowed_command_prefixes=[["pytest"]],
                expires_at=_future_iso(),
            )
            act_oos, _ = evaluate_policy_path("docs/readme.md", worktree_root=repo, policy=narrow_pol)
            self.assertEqual(act_oos, "prompt_human")

            # Shell requires human approval even for a configured prefix.
            self.assertEqual(evaluate_policy_command("pytest -q tests/test_calc.py", policy=narrow_pol)[0], "prompt_human")
            self.assertEqual(evaluate_policy_command("pytest -q && echo pwn", policy=narrow_pol)[0], "prompt_human")
            self.assertEqual(evaluate_policy_command("python -c 'print(1)'", policy=narrow_pol)[0], "prompt_human")
            self.assertEqual(evaluate_policy_command("pytest .github/workflows/ci.yml", policy=narrow_pol)[0], "prompt_human")

            # Tamper detection on policy_version_sha256
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                store.create_project_policy(narrow_pol)
                store._conn.execute(
                    "UPDATE project_policies SET allowed_write_globs_json = '[\"**\"]' WHERE policy_id = ?",
                    (narrow_pol.policy_id,),
                )
                tampered = store.get_project_policy(narrow_pol.policy_id)
                ok_t, reason_t = is_policy_currently_valid(tampered)
                self.assertFalse(ok_t)
                self.assertEqual(reason_t, "POLICY_VERSION_TAMPERED")
            finally:
                store.close()


class Phase4EDualConsumptionAndUnattendedTests(unittest.TestCase):
    def test_e2_approval_consumption_point_precedence_and_zero_toctou_revocation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_apr_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                repo_sha = compute_repo_common_dir_sha256(repo)
                pol = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allowed_command_prefixes=[["pytest"]],
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol)

                mission = MissionRecord(
                    mission_id="msn_p4e_apr",
                    title="Policy Approval Test",
                    goal="Edit src/calc.py",
                    repo_root=str(repo),
                    repo_common_dir=str(resolve_git_common_dir(repo)),
                    target_branch="main",
                    base_commit_sha=get_branch_head_sha(repo, "main"),
                    status="running",
                    current_stage=3,
                    owner_generation=1,
                )
                store.create_mission(mission)

                human_prompts: list[str] = []

                async def _human_deny(rec, req, risk):
                    human_prompts.append(req.summary)
                    from nice.adapters.base import AdapterApprovalDecision

                    return AdapterApprovalDecision(approved=False, reason="human_prompt_hit", decided_by="user")

                broker = ApprovalBroker(store=store, prompt_callback=_human_deny, authorized_workspace=repo)

                def _req(category: str, *, paths=(), cmd=None, summary="op"):
                    return AdapterApprovalRequest(
                        provider=Provider.ANTIGRAVITY,
                        model_profile=ModelProfileName.HYDROGEN,
                        native_session_id="sess_p4e_apr",
                        native_method="write_file" if category == "file_change" else "run_command",
                        category=category,
                        summary=summary,
                        cwd=str(repo),
                        command=cmd,
                        target_paths=tuple(paths),
                        project_file_paths=tuple(paths) if category == "file_change" else None,
                    )

                # 1. In-scope file write auto-allowed with deferred dispatch commit
                d1 = asyncio.run(
                    broker.handle_mission_request(
                        mission_id=mission.mission_id,
                        mission_generation=1,
                        task_id="t1",
                        run_id="r1",
                        req=_req("file_change", paths=[str(repo / "src" / "calc.py")], summary="edit calc"),
                        authorized_workspace=repo,
                        acp_stage3_guard=True,
                        defer_dispatch_commit=True,
                        project_policy_id=pol.policy_id,
                        project_policy_version_sha256=pol.policy_version_sha256,
                        repo_common_dir_sha256=repo_sha,
                        target_branch="main",
                    )
                )
                self.assertTrue(d1.approved, (d1.decided_by, d1.reason))
                self.assertEqual(human_prompts, [])
                self.assertIsNotNone(d1.on_dispatch_commit)
                self.assertTrue(d1.on_dispatch_commit())

                # 2. Protected path MUST escalate to human even with policy active
                d_prot = asyncio.run(
                    broker.handle_mission_request(
                        mission_id=mission.mission_id,
                        mission_generation=1,
                        task_id="t2",
                        run_id="r2",
                        req=_req("file_change", paths=[str(repo / ".github" / "workflows" / "ci.yml")], summary="edit ci"),
                        authorized_workspace=repo,
                        acp_stage3_guard=True,
                        defer_dispatch_commit=True,
                        project_policy_id=pol.policy_id,
                        project_policy_version_sha256=pol.policy_version_sha256,
                        repo_common_dir_sha256=repo_sha,
                        target_branch="main",
                    )
                )
                self.assertFalse(d_prot.approved)
                self.assertIn("edit ci", human_prompts)

                # 3. Out-of-scope file write (docs/readme.md) MUST NOT be auto-allowed even under acp_stage3_guard
                d_oos = asyncio.run(
                    broker.handle_mission_request(
                        mission_id=mission.mission_id,
                        mission_generation=1,
                        task_id="t3",
                        run_id="r3",
                        req=_req("file_change", paths=[str(repo / "docs" / "readme.md")], summary="edit docs"),
                        authorized_workspace=repo,
                        acp_stage3_guard=True,
                        defer_dispatch_commit=True,
                        project_policy_id=pol.policy_id,
                        project_policy_version_sha256=pol.policy_version_sha256,
                        repo_common_dir_sha256=repo_sha,
                        target_branch="main",
                    )
                )
                self.assertFalse(d_oos.approved)
                self.assertIn("edit docs", human_prompts)

                # 4. Shell always escalates to human.
                d_badcmd = asyncio.run(
                    broker.handle_mission_request(
                        mission_id=mission.mission_id,
                        mission_generation=1,
                        task_id="t4",
                        run_id="r4",
                        req=_req("command_execution", cmd="python -c 'import os'", summary="bad cmd"),
                        authorized_workspace=repo,
                        defer_dispatch_commit=True,
                        project_policy_id=pol.policy_id,
                        project_policy_version_sha256=pol.policy_version_sha256,
                        repo_common_dir_sha256=repo_sha,
                        target_branch="main",
                    )
                )
                self.assertFalse(d_badcmd.approved)
                self.assertIn("bad cmd", human_prompts)

                # 5. TOCTOU revocation: policy revoked BETWEEN handle_mission_request and on_dispatch_commit!
                d_toctou = asyncio.run(
                    broker.handle_mission_request(
                        mission_id=mission.mission_id,
                        mission_generation=1,
                        task_id="t5",
                        run_id="r5",
                        req=_req("file_change", paths=[str(repo / "src" / "calc.py")], summary="edit calc before revoke"),
                        authorized_workspace=repo,
                        defer_dispatch_commit=True,
                        project_policy_id=pol.policy_id,
                        project_policy_version_sha256=pol.policy_version_sha256,
                        repo_common_dir_sha256=repo_sha,
                        target_branch="main",
                    )
                )
                self.assertTrue(d_toctou.approved)
                self.assertIsNotNone(d_toctou.on_dispatch_commit)
                # Revoke policy BEFORE transport writes allow reply
                self.assertTrue(store.revoke_project_policy(pol.policy_id, reason="TEST_TOCTOU_REVOKE"))
                self.assertFalse(
                    d_toctou.on_dispatch_commit(),
                    "on_dispatch_commit MUST return False when policy was revoked before reply dispatch!",
                )
            finally:
                store.close()

    def test_policy_reply_commit_is_one_shot_at_both_adapter_boundaries(self) -> None:
        state = SimpleNamespace(session=SimpleNamespace(permission_mode=PermissionMode.STRICT_ASK))
        for adapter, state_provider, method, params, allow in (
            (
                CodexAdapter,
                SimpleNamespace(_match_active_turn=lambda *_: state, _is_thread_drifted=lambda _: False),
                "item/fileChange/requestApproval", {}, {"decision": "accept"},
            ),
            (
                AntigravityAdapter,
                SimpleNamespace(_active_turns={"session": state}, _is_session_drifted=lambda _: False),
                "session/request_permission", {"sessionId": "session"},
                {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            ),
        ):
            with self.subTest(adapter=adapter.__name__):
                guard = adapter._guard_server_response_under_lock
                calls = []
                denial = {"decision": "decline"} if adapter is CodexAdapter else {"outcome": {"outcome": "cancelled"}}
                pending = DeferredApprovalReply(allow, lambda: calls.append("commit") is None, denial)
                self.assertEqual(json.loads(json.dumps(pending)), allow)
                self.assertEqual(calls, [])
                self.assertEqual(guard(state_provider, method, params, pending), allow)
                self.assertNotEqual(guard(state_provider, method, params, pending), allow)
                self.assertEqual(calls, ["commit"])
                self.assertNotEqual(guard(
                    state_provider, method, params, DeferredApprovalReply(allow, lambda: False, denial)
                ), allow)

    def test_e3_signed_send_cap_without_budget_manager(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_cap_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                gates = [("pass", [sys.executable, "-c", "print('pass')"])]
                policy = build_signed_project_policy(
                    repo_common_dir_sha256=compute_repo_common_dir_sha256(repo),
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=gates,
                    max_calls_per_mission=1,
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(policy)
                sched = WorkflowDagScheduler(
                    store=store, workspace_manager=WorkspaceManager(),
                    gate_runner=FixtureStrictGate(),
                    require_sandboxed_gates=False, worktree_root=root / "wts",
                )
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo, title="Bounded signed mission", prompt="Edit src/calc.py",
                    workflow=_make_lean_write_graph(), target_branch="main", gate_commands=gates,
                    project_policy_id=policy.policy_id,
                )
                calls = []

                async def execute(_mission, node, _sources, cwd):
                    calls.append(node.node_id)
                    self.assertEqual(node.node_id, "node_implement")
                    (cwd / "src" / "calc.py").write_text(
                        "def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8",
                    )
                    return WorkflowNodeExecutionResult(output_text="edited")

                original_head = get_branch_head_sha(repo, "main")
                result = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=execute))
                self.assertNotEqual(result.status, "completed")
                self.assertEqual(calls, ["node_implement"])
                self.assertEqual(get_branch_head_sha(repo, "main"), original_head)
                reopened = NiceStore(db_path)
                try:
                    self.assertEqual(reopened.get_project_calls_used(mission.mission_id), 1)
                    accepted, reason = reopened.consume_project_dispatch(
                        mission.mission_id, mission.owner_generation,
                    )
                    self.assertFalse(accepted)
                    self.assertEqual(reason, "POLICY_CALL_BUDGET_EXHAUSTED")
                finally:
                    reopened.close()
            finally:
                store.close()

    def test_e3_zero_click_unattended_l2_self_heal_l3_rework_and_cas_auto_merge(self) -> None:
        """Full 0-human-click loop: L2 code_test_failure self-heal -> L2 pass -> L3 rework -> L3 pass -> local CAS auto-merge."""
        with tempfile.TemporaryDirectory(prefix="nice_p4e_loop_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                repo_sha = compute_repo_common_dir_sha256(repo)
                gate_cmd = [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sys; sys.path.insert(0, 'src'); import calc; assert calc.add(2, 3) == 5, 'expected 5'",
                ]
                pol = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allowed_command_prefixes=[[sys.executable]],
                    gate_commands=[("unit_add", gate_cmd)],
                    max_calls_per_mission=12,
                    max_concurrency=2,
                    allow_network=False,
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol)

                gate_runner = FixtureStrictGate()
                sched = WorkflowDagScheduler(
                    store=store,
                    workspace_manager=WorkspaceManager(),
                    gate_runner=gate_runner,
                    require_sandboxed_gates=False,
                    worktree_root=root / "wts",
                )

                impl_calls = {"n": 0}
                review_calls = {"n": 0}

                async def _unattended_exec(mission, node, sources, cwd: Path):
                    if node.node_id == "node_implement":
                        impl_calls["n"] += 1
                        if impl_calls["n"] == 1:
                            # Attempt 1: introduce a bug -> L2 AssertionError (code_test_failure)
                            (cwd / "src" / "calc.py").write_text(
                                "def add(a: int, b: int) -> int:\n    return a - b\n",
                                encoding="utf-8",
                            )
                            return WorkflowNodeExecutionResult(output_text="attempt 1 (buggy)")
                        if impl_calls["n"] == 2:
                            # Attempt 2 (L2 self-heal round 1): verify failure summary was passed in sources, fix bug with real diff vs base!
                            self.assertTrue(any(s.get("kind") == "gate_failure" for s in sources))
                            (cwd / "src" / "calc.py").write_text(
                                "def add(a: int, b: int) -> int:\n    return int(a) + int(b)\n",
                                encoding="utf-8",
                            )
                            return WorkflowNodeExecutionResult(output_text="attempt 2 (L2 healed)")
                        # Attempt 3 (L3 rework round 1): add docstring requested by reviewer
                        (cwd / "src" / "calc.py").write_text(
                            'def add(a: int, b: int) -> int:\n    """Add two integers."""\n    return int(a) + int(b)\n',
                            encoding="utf-8",
                        )
                        return WorkflowNodeExecutionResult(output_text="attempt 3 (L3 reworked)")

                    # Independent Codex L3 code review
                    review_calls["n"] += 1
                    diff_src = next(s for s in sources if s.get("kind") == "candidate_diff")
                    txt = str(diff_src["output_text"])
                    import re

                    base_sha = re.search(r"^Base SHA:\s*([0-9a-f]{40})$", txt, re.M).group(1)
                    head_sha = re.search(r"^Head SHA:\s*([0-9a-f]{40})$", txt, re.M).group(1)
                    if review_calls["n"] == 1:
                        payload = {
                            "verdict": "REVIEW_FAIL",
                            "approved": False,
                            "blocking_issues": [{"id": "ADD", "title": "Add docstring to add()",
                            "requirement": "Document add()", "evidence": "No function docstring",
                            "impact": "Missing API help", "verification": "Inspect add.__doc__"}],
                            "reviewed_base_sha": base_sha,
                            "reviewed_head_sha": head_sha,
                            "full_diff_reviewed": True,
                        }
                        return WorkflowNodeExecutionResult(
                            output_text=json.dumps(payload),
                            output_json=payload,
                            review_verdict="changes_requested",
                        )
                    payload = {
                        "verdict": "REVIEW_PASS",
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": base_sha,
                        "reviewed_head_sha": head_sha,
                        "full_diff_reviewed": True,
                    }
                    return WorkflowNodeExecutionResult(
                        output_text=json.dumps(payload),
                        output_json=payload,
                        review_verdict="approved",
                    )

                old_main_sha = get_branch_head_sha(repo, "main")
                mission, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Unattended Loop",
                    prompt="Fix add() in src/calc.py",
                    workflow=_make_lean_write_graph(),
                    target_branch="main",
                    gate_commands=[("unit_add", gate_cmd)],
                    project_policy_id=pol.policy_id,
                )
                wf_done = asyncio.run(sched.run_workflow(mission.mission_id, node_executor=_unattended_exec))
                self.assertEqual(wf_done.status, "completed")
                self.assertEqual(impl_calls["n"], 3)
                l3_retry = store.get_workflow_node_run(mission.mission_id, "node_implement", attempt_no=3)
                self.assertEqual(json.loads(l3_retry.conflict_info_json)["l2_self_heal_round"], 1)
                self.assertEqual(review_calls["n"], 2)

                # Verify main branch advanced via dual-SHA CAS auto-merge and main checkout contains final code!
                new_main_sha = get_branch_head_sha(repo, "main")
                self.assertNotEqual(new_main_sha, old_main_sha)
                self.assertIn('"""Add two integers."""', (repo / "src" / "calc.py").read_text(encoding="utf-8"))

                # Verify candidate supersession & merge authorization policy binding
                cands = store.list_workflow_candidates(mission.mission_id)
                self.assertEqual(len(cands), 3)
                self.assertEqual(cands[0].status, "superseded")
                self.assertEqual(cands[1].status, "superseded")
                self.assertEqual(cands[2].status, "merged")
                auths = store.list_workflow_merge_authorizations(mission.mission_id)
                self.assertEqual(len(auths), 1)
                self.assertEqual(auths[0].status, "merged")
                self.assertEqual(auths[0].policy_id, pol.policy_id)
                self.assertEqual(auths[0].policy_version_sha256, pol.policy_version_sha256)
                self.assertEqual(auths[0].merged_commit_sha, new_main_sha)

                # Verify L2 self-heal event was recorded
                evs = store.list_mission_events(mission.mission_id, limit=200)
                self.assertTrue(any(e.kind == "workflow_l2_self_heal_triggered" for e in evs))
            finally:
                store.close()

    def test_e2_e3_adversarial_revocation_toctou_infra_no_heal_dirty_checkout_and_legacy_auth(self) -> None:
        with tempfile.TemporaryDirectory(prefix="nice_p4e_adv_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            store = NiceStore(db_path)
            try:
                repo_sha = compute_repo_common_dir_sha256(repo)
                pass_gate = [sys.executable, "-c", "print('ok')"]
                pol = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    allowed_command_prefixes=[[sys.executable]],
                    gate_commands=[("ok_gate", pass_gate)],
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol)

                gate_runner = FixtureStrictGate()
                sched = WorkflowDagScheduler(
                    store=store,
                    workspace_manager=WorkspaceManager(),
                    gate_runner=gate_runner,
                    require_sandboxed_gates=False,
                    worktree_root=root / "wts",
                )

                # 1. Infra failure MUST NOT blindly self-heal (stops after 1 attempt, pauses QUALITY_GATE_INFRA_FAILURE)
                infra_gate = [sys.executable, "-c", "import nonexistent_infra_pkg_xyz"]
                pol_infra = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=[("infra_gate", infra_gate)],
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol_infra)
                infra_attempts = {"n": 0}

                async def _infra_exec(mission, node, sources, cwd: Path):
                    infra_attempts["n"] += 1
                    (cwd / "src" / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
                    return WorkflowNodeExecutionResult(output_text="edited")

                m_infra, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="Infra No Heal",
                    prompt="Edit src/calc.py",
                    workflow=_make_lean_write_graph(),
                    target_branch="main",
                    gate_commands=[("infra_gate", infra_gate)],
                    project_policy_id=pol_infra.policy_id,
                )
                wf_infra = asyncio.run(sched.run_workflow(m_infra.mission_id, node_executor=_infra_exec))
                self.assertEqual(wf_infra.status, "paused_for_human")
                self.assertEqual(infra_attempts["n"], 1, "Infra failure MUST NOT trigger L2 self-heal retries!")
                nr_infra = store.get_workflow_node_run(m_infra.mission_id, "node_implement")
                self.assertIsNotNone(nr_infra)
                self.assertEqual(nr_infra.error_code, "QUALITY_GATE_INFRA_FAILURE")

                # Re-activate active policy with pass_gate for merge adversarial tests
                pol_m = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=[("ok_gate", pass_gate)],
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol_m)

                # Helper to create a reviewed ready_to_merge candidate WITHOUT auto-merging yet
                def _make_ready_candidate(rel_file: str, content: str, *, policy=pol_m):
                    # Freeze the exact policy; pause delivery so the merge service can be exercised directly.
                    m_cur, _ = sched.create_workflow_mission(
                        repo_root=repo,
                        title=f"Merge test {rel_file}",
                        prompt=f"Update {rel_file}",
                        workflow=_make_lean_write_graph(),
                        target_branch="main",
                        gate_commands=[("ok_gate", pass_gate)],
                        project_policy_id=policy.policy_id,
                    )

                    async def _ex(mission, node, sources, cwd: Path):
                        if node.node_id == "node_implement":
                            target_f = cwd / rel_file
                            target_f.parent.mkdir(parents=True, exist_ok=True)
                            target_f.write_text(content, encoding="utf-8")
                            return WorkflowNodeExecutionResult(output_text="wrote")
                        import re

                        diff_src = next(s for s in sources if s.get("kind") == "candidate_diff")
                        txt = str(diff_src["output_text"])
                        b_sha = re.search(r"^Base SHA:\s*([0-9a-f]{40})$", txt, re.M).group(1)
                        h_sha = re.search(r"^Head SHA:\s*([0-9a-f]{40})$", txt, re.M).group(1)
                        p = {
                            "verdict": "REVIEW_PASS",
                            "approved": True,
                            "blocking_issues": [],
                            "reviewed_base_sha": b_sha,
                            "reviewed_head_sha": h_sha,
                            "full_diff_reviewed": True,
                        }
                        return WorkflowNodeExecutionResult(
                            output_text=json.dumps(p), output_json=p, review_verdict="approved"
                        )

                    with patch.object(
                        sched.merge_service, "execute_policy_auto_merge",
                        side_effect=MissionError("TEST_HOLD_DELIVERY", "pause before delivery"),
                    ):
                        wf_r = asyncio.run(sched.run_workflow(m_cur.mission_id, node_executor=_ex))
                    cands = store.list_workflow_candidates(m_cur.mission_id)
                    return m_cur, wf_r, cands[-1]

                # 2. Out-of-scope committed diff path (`docs/readme.md`) MUST be blocked by execute_policy_auto_merge
                m_oos, wf_oos, c_oos = _make_ready_candidate("docs/readme.md", "# Out of scope\n")
                self.assertEqual(wf_oos.status, "paused_for_human")
                with self.assertRaises(MissionError) as oos_err:
                    sched.merge_service.execute_policy_auto_merge(
                        m_oos.mission_id,
                        c_oos.candidate_id,
                        policy_id=pol_m.policy_id,
                        policy_version_sha256=pol_m.policy_version_sha256,
                    )
                self.assertEqual(oos_err.exception.code, "POLICY_AUTO_MERGE_PATH_OUT_OF_SCOPE")

                # 3. Policy-bound execute_candidate_merge missing any of the 9 expected_* args MUST fail closed
                m_ok, _, c_ok = _make_ready_candidate("src/calc.py", "def add(a, b):\n    return a + b + 1\n")
                with self.assertRaises(MissionError) as args_err:
                    sched.merge_service.execute_candidate_merge(
                        m_ok.mission_id,
                        c_ok.candidate_id,
                        policy_id=pol_m.policy_id,
                        policy_version_sha256=pol_m.policy_version_sha256,
                    )
                self.assertEqual(args_err.exception.code, "POLICY_AUTO_MERGE_ARGS_INCOMPLETE")

                # 4. Legacy/unbound `authorized` record MUST NOT be reused by policy auto-merge
                legacy_auth = WorkflowMergeAuthorizationRecord(
                    approval_id="wma_legacy_unbound",
                    mission_id=m_ok.mission_id,
                    candidate_id=c_ok.candidate_id,
                    owner_generation=m_ok.owner_generation,
                    receipt_id="rcpt_any",
                    binding_snapshot_sha256="a" * 64,
                    target_base_commit_sha=c_ok.target_base_commit_sha,
                    candidate_ref=f"refs/heads/{c_ok.branch_name}",
                    reviewed_candidate_sha=c_ok.candidate_head_sha,
                    target_ref="refs/heads/main",
                    old_target_sha=c_ok.target_base_commit_sha,
                    diff_sha256=c_ok.diff_sha256,
                    gate_receipt_ids_sha256="b" * 64,
                    status="authorized",
                    policy_id=None,
                    policy_version_sha256=None,
                )
                store.create_workflow_merge_authorization(legacy_auth)
                with self.assertRaises(MissionError) as leg_err:
                    sched.merge_service.execute_policy_auto_merge(
                        m_ok.mission_id,
                        c_ok.candidate_id,
                        policy_id=pol_m.policy_id,
                        policy_version_sha256=pol_m.policy_version_sha256,
                        approval_id="wma_legacy_unbound",
                    )
                self.assertEqual(leg_err.exception.code, "LEGACY_MERGE_AUTHORIZATION_NOT_POLICY_BOUND")

                # 5. Revocation TOCTOU inside before_executing_git_hook (microseconds before BEGIN IMMEDIATE transition)
                sha_before_toctou = get_branch_head_sha(repo, "main")

                def _revoke_right_before_txn(_auth):
                    store.revoke_project_policy(pol_m.policy_id, reason="CONCURRENT_REVOKE_TOCTOU")

                with self.assertRaises(MissionError) as toctou_err:
                    sched.merge_service.execute_policy_auto_merge(
                        m_ok.mission_id,
                        c_ok.candidate_id,
                        policy_id=pol_m.policy_id,
                        policy_version_sha256=pol_m.policy_version_sha256,
                        before_executing_git_hook=_revoke_right_before_txn,
                    )
                self.assertEqual(toctou_err.exception.code, "POLICY_MERGE_AUTHORIZATION_DENIED")
                self.assertEqual(get_branch_head_sha(repo, "main"), sha_before_toctou)

                # 6. Dirty main checkout AFTER ref lands MUST pause with needs_human_sync and NEVER overwrite user edits!
                pol_dirty = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=[("ok_gate", pass_gate)],
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol_dirty)
                user_dirty_text = "# USER UNCOMMITTED WORK - MUST NOT BE LOST\n"

                def _dirty_main_after_ref_landed() -> None:
                    (repo / "docs" / "readme.md").write_text(user_dirty_text, encoding="utf-8")

                with self.assertRaises(MissionError) as wrong_policy:
                    sched.merge_service.execute_policy_auto_merge(
                        m_ok.mission_id, c_ok.candidate_id, policy_id=pol_dirty.policy_id,
                        policy_version_sha256=pol_dirty.policy_version_sha256,
                    )
                self.assertEqual(wrong_policy.exception.code, "POLICY_BINDING_MISMATCH")
                m_dirty, _, c_dirty = _make_ready_candidate(
                    "src/calc.py", "def add(a, b):\n    return a + b + 2\n", policy=pol_dirty,
                )
                auth_dirty = sched.merge_service.execute_policy_auto_merge(
                    m_dirty.mission_id,
                    c_dirty.candidate_id,
                    policy_id=pol_dirty.policy_id,
                    policy_version_sha256=pol_dirty.policy_version_sha256,
                    before_working_tree_sync=_dirty_main_after_ref_landed,
                )
                self.assertEqual(auth_dirty.status, "ref_landed")
                self.assertEqual(auth_dirty.worktree_sync_status, "needs_human_sync")
                self.assertEqual((repo / "docs" / "readme.md").read_text(encoding="utf-8"), user_dirty_text)
                reconciled = sched.merge_service.reconcile_crash_state(m_dirty.mission_id)
                self.assertEqual(reconciled["outcome"], "LANDED")
                self.assertEqual(reconciled["worktree_sync_status"], "needs_human_sync")
                self.assertEqual((repo / "docs" / "readme.md").read_text(encoding="utf-8"), user_dirty_text)

                # 7. L2 persistent code failure MUST stop strictly after 2 self-heal rounds (3 attempts total -> L2_SELF_HEAL_EXHAUSTED)
                always_fail_gate = [sys.executable, "-c", "assert False, 'persistent_assertion_bug'"]
                pol_exh = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=[("fail_gate", always_fail_gate)],
                    auto_merge_local=True,
                    expires_at=_future_iso(),
                )
                store.create_project_policy(pol_exh)
                exh_attempts = {"n": 0}

                async def _exh_exec(mission, node, sources, cwd: Path):
                    exh_attempts["n"] += 1
                    (cwd / "src" / "calc.py").write_text(
                        f"def add(a, b):\n    return a + b + {10 + exh_attempts['n']}\n",
                        encoding="utf-8",
                    )
                    return WorkflowNodeExecutionResult(output_text=f"still buggy {exh_attempts['n']}")

                m_exh, _ = sched.create_workflow_mission(
                    repo_root=repo,
                    title="L2 Self Heal Exhaustion",
                    prompt="Edit src/calc.py",
                    workflow=_make_lean_write_graph(),
                    target_branch="main",
                    gate_commands=[("fail_gate", always_fail_gate)],
                    project_policy_id=pol_exh.policy_id,
                )
                wf_exh = asyncio.run(sched.run_workflow(m_exh.mission_id, node_executor=_exh_exec))
                self.assertEqual(wf_exh.status, "paused_for_human")
                self.assertEqual(exh_attempts["n"], 3, "1 initial + 2 self-heal rounds = 3 attempts max")
                nr_exh = store.get_workflow_node_run(m_exh.mission_id, "node_implement", attempt_no=3)
                self.assertIsNotNone(nr_exh)
                self.assertEqual(nr_exh.error_code, "L2_SELF_HEAL_EXHAUSTED")

                # 8. Expired policy MUST be rejected by merge & binding
                exp_pol = build_signed_project_policy(
                    repo_common_dir_sha256=repo_sha,
                    target_branch="main",
                    allowed_write_globs=["src/**"],
                    gate_commands=[("ok_gate", pass_gate)],
                    auto_merge_local=True,
                    signed_at=(datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(),
                    expires_at=_past_iso(hours=1),
                )
                store.create_project_policy(exp_pol)
                with self.assertRaises(MissionError) as exp_err:
                    sched.create_workflow_mission(
                        repo_root=repo,
                        title="Expired Policy",
                        prompt="Should fail",
                        workflow=_make_lean_write_graph(),
                        target_branch="main",
                        gate_commands=[("ok_gate", pass_gate)],
                        project_policy_id=exp_pol.policy_id,
                    )
                self.assertEqual(exp_err.exception.code, "POLICY_EXPIRED")
            finally:
                store.close()

    def test_e1_e3_worker_policy_rpcs_and_gate_failure_classifier(self) -> None:
        # 1. Deterministic gate failure classifier coverage
        code_res = QualityGateResult(
            gate_name="pytest",
            commit_sha="1" * 40,
            passed=False,
            command="pytest",
            exit_code=1,
            summary="1 failed",
            output_tail="AssertionError: expected 5 got 3",
            worktree_clean_after=True,
        )
        self.assertEqual(classify_gate_failure(code_res)[0], "code_test_failure")

        self.assertEqual(
            classify_gate_failure({
                "passed": False,
                "exit_code": 1,
                "summary": "Quality gate pytest failed",
                "output_tail": "",
                "worktree_clean_after": True,
            })[0],
            "environment_or_infra_failure",
        )

        infra_sandbox = QualityGateResult(
            gate_name="pytest",
            commit_sha="1" * 40,
            passed=False,
            command="pytest",
            exit_code=1,
            summary="AppContainer firewall probe failed",
            output_tail="",
            worktree_clean_after=True,
        )
        self.assertEqual(classify_gate_failure(infra_sandbox)[0], "environment_or_infra_failure")

        infra_dirty = QualityGateResult(
            gate_name="pytest",
            commit_sha="1" * 40,
            passed=False,
            command="pytest",
            exit_code=1,
            summary="AssertionError",
            output_tail="AssertionError",
            worktree_clean_after=False,
        )
        self.assertEqual(classify_gate_failure(infra_dirty)[0], "environment_or_infra_failure")

        # 2. Worker RPCs: sign requires native confirmation, rejects allow_network=True, revoke works immediately
        with tempfile.TemporaryDirectory(prefix="nice_p4e_rpc_") as td:
            root = Path(td)
            repo = _init_temp_git_repo(root)
            db_path = root / "state.db"
            worker = WorkflowWorkerServer(
                unsafe_test_db=db_path,
                default_mock_mode=True,
                in_stream=io.BytesIO(),
                out_stream=io.BytesIO(),
            )
            try:
                worker._handle_request(1, "bind_workspace", {"repo_path": str(repo)})
                with patch("nice.desktop_workflow_worker._confirm_project_policy_native", return_value=False), \
                        self.assertRaises(WorkerProtocolError) as no_native_err:
                    worker._handle_request(
                        2,
                        "sign_project_policy",
                        {
                            "repo_path": str(repo),
                            "target_branch": "main",
                            "allowed_write_globs": ["src/**"],
                            "expires_at": _future_iso(),
                            "human_confirmed_native_dialog": True,
                        },
                    )
                self.assertEqual(no_native_err.exception.code, "NATIVE_CONFIRMATION_REQUIRED")

                with patch("nice.desktop_workflow_worker._confirm_project_policy_native", return_value=False) as network_confirm, \
                        self.assertRaises(WorkerProtocolError) as net_err:
                    worker._handle_request(
                        3,
                        "sign_project_policy",
                        {
                            "repo_path": str(repo),
                            "target_branch": "main",
                            "allowed_write_globs": ["src/**"],
                            "allow_network": True,
                            "expires_at": _future_iso(),
                            "human_confirmed_native_dialog": True,
                        },
                    )
                self.assertEqual(net_err.exception.code, "POLICY_NETWORK_FORBIDDEN")
                network_confirm.assert_not_called()

                with patch(
                    "nice.desktop_workflow_worker._confirm_project_policy_native", return_value=True
                ) as confirm:
                    signed = worker._handle_request(
                        4,
                        "sign_project_policy",
                        {
                            "repo_path": str(repo),
                            "target_branch": "main",
                            "allowed_write_globs": ["src/**"],
                            "allowed_command_prefixes": [["pytest"]],
                            "gate_commands": [["pytest", "-q", "tests/test_calc.py"]],
                            "auto_merge_local": True,
                            "expires_at": _future_iso(),
                            "human_confirmed_native_dialog": True,
                        },
                    )
                consent_repo, consent_policy = confirm.call_args.args
                self.assertEqual(Path(consent_repo).resolve(), repo.resolve())
                canonical_gates = json.loads(consent_policy.frozen_gate_commands_json)
                self.assertEqual(canonical_gates[0]["argv"], ["pytest", "-q", "tests/test_calc.py"])
                pol_dto = signed["policy"]
                self.assertTrue(pol_dto["currently_valid"])
                self.assertFalse(pol_dto["allow_network"])
                self.assertTrue(pol_dto["auto_merge_local"])

                fetched = worker._handle_request(5, "get_project_policy", {"repo_path": str(repo)})
                self.assertEqual(fetched["policy"]["policy_id"], pol_dto["policy_id"])

                revoked = worker._handle_request(
                    6,
                    "revoke_project_policy",
                    {"repo_path": str(repo), "policy_id": pol_dto["policy_id"], "reason": "USER_CLICKED_REVOKE"},
                )
                self.assertTrue(revoked["revoked"])
                self.assertFalse(revoked["policy"]["currently_valid"])
                self.assertEqual(revoked["policy"]["validity_reason"], "POLICY_REVOKED")

                after_rev = worker._handle_request(7, "get_project_policy", {"repo_path": str(repo)})
                self.assertIsNone(after_rev["policy"])
            finally:
                if worker._store is not None:
                    worker._store.close()


if __name__ == "__main__":
    unittest.main()
