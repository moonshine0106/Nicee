"""Phase 4B.1 Observability-first Telemetry & Schema v11 Migration Tests (0 live models)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid

from nice.adapters.antigravity import AntigravityAdapter
from nice.adapters.base import (
    AdapterApprovalDecision,
    AdapterApprovalRequest,
    AdapterEvent,
    DatabaseProbeError,
    RpcError,
    classify_provider_error,
)
from nice.adapters.codex import CodexAdapter
from nice.config import ModelProfileName, PermissionMode, Provider
from nice.core.approval import ApprovalBroker
from nice.core.models import (
    MissionRecord,
    NodeTelemetryRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    StagePolicySpec,
)
from nice.core.quality_gate import QualityGateRunner
from nice.core.store import NiceStore, _SCHEMA_VERSION, probe_sqlite_schema_version_zero_mutation
from nice.core.workflow_candidates import run_candidate_review
from nice.core.workflow_graph import build_default_four_stage_workflow
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.desktop_workflow_worker import _serialize_mission_bundle

_MOCK_SERVER_SCRIPT = str(Path(__file__).resolve().parent / "fakes" / "mock_servers.py")


def _mock_argv(protocol: str, scenario: str = "standard_workflow", *, rework_once: bool = False) -> list[str]:
    argv = [sys.executable, _MOCK_SERVER_SCRIPT, "--protocol", protocol, "--scenario", scenario]
    if rework_once:
        argv.append("--rework-once")
    return argv


def _create_v10_wal_db(db_path: Path, *, uncheckpointed_wal: bool = False) -> None:
    """Create an authentic Schema v10 SQLite WAL database, optionally with committed-but-uncheckpointed WAL frames."""
    # Bootstrap full authentic schema, then downgrade cleanly to exact v10 (drop 3 v11 tables + user_version = 10).
    boot = NiceStore(db_path)
    boot.close()
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS node_telemetry")
        conn.execute("DROP TABLE IF EXISTS budget_reservations")
        conn.execute("DROP TABLE IF EXISTS provider_quota_snapshots")
        conn.execute(
            """
            INSERT INTO missions (
                mission_id, title, goal, repo_root, repo_common_dir, target_branch,
                base_commit_sha, status, stage_models_json, created_at, updated_at
            ) VALUES (
                'msn_v10_base', 'Base v10', 'base goal', 'repo', 'repo/.git', 'main',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'completed', '{}',
                '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z'
            )
            """
        )
        conn.execute("PRAGMA user_version = 10")
        conn.execute("COMMIT")
        if uncheckpointed_wal:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO missions (
                    mission_id, title, goal, repo_root, repo_common_dir, target_branch,
                    base_commit_sha, status, stage_models_json, created_at, updated_at
                ) VALUES (
                    'msn_v10_wal_only', 'WAL Only v10', 'committed in wal only', 'repo', 'repo/.git', 'main',
                    'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 'running', '{}',
                    '2026-12-07T01:00:00Z', '2026-12-07T01:00:00Z'
                )
                """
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
            return
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Nice Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "nice@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Telemetry Test\n", encoding="utf-8")
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "feature.py").write_text("def greet() -> str:\n    return 'init'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo_dir), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


class TestPhase4BTelemetryAndMigration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="nice_4b1_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_schema_v10_to_v11_migration_uncheckpointed_wal_and_backup_integrity(self) -> None:
        db_path = self.root / "v10_wal.db"
        _create_v10_wal_db(db_path, uncheckpointed_wal=True)
        wal_path = Path(f"{db_path}-wal")
        self.assertTrue(wal_path.exists() and wal_path.stat().st_size > 0, "Expected non-empty uncheckpointed WAL")
        self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_path), 10)

        store = NiceStore(db_path)
        self.addCleanup(store.close)

        ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(ver, _SCHEMA_VERSION)
        self.assertGreaterEqual(ver, 11)

        # Upgraded DB must preserve BOTH base and previously uncheckpointed WAL rows
        self.assertIsNotNone(store.get_mission("msn_v10_base"))
        wal_mission = store.get_mission("msn_v10_wal_only")
        self.assertIsNotNone(wal_mission)
        self.assertEqual(wal_mission.goal, "committed in wal only")

        # Backup `<db>.v10.bak` must be a consistent v10 snapshot containing the WAL-only row!
        bak_path = Path(f"{db_path}.v10.bak")
        self.assertTrue(bak_path.exists())
        bak_conn = sqlite3.connect(str(bak_path))
        try:
            self.assertEqual(bak_conn.execute("PRAGMA user_version").fetchone()[0], 10)
            ids = {r[0] for r in bak_conn.execute("SELECT mission_id FROM missions").fetchall()}
            self.assertIn("msn_v10_base", ids)
            self.assertIn("msn_v10_wal_only", ids)
        finally:
            bak_conn.close()

        # Verify `budget_reservations` enforces non-null `scope_key` uniqueness (no SQLite NULL bypass)
        store._conn.execute(
            """
            INSERT INTO budget_reservations (
                reservation_id, mission_id, owner_generation, scope_kind, scope_key,
                node_id, candidate_id, attempt_no, provider, native_model, status, created_at, updated_at
            ) VALUES ('res1', 'msn_v10_base', 1, 'candidate_review', 'rev:cand1', '', 'cand1', 1, 'codex', 'gpt-6.2-sol', 'reserved', '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z')
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO budget_reservations (
                    reservation_id, mission_id, owner_generation, scope_kind, scope_key,
                    node_id, candidate_id, attempt_no, provider, native_model, status, created_at, updated_at
                ) VALUES ('res2', 'msn_v10_base', 1, 'candidate_review', 'rev:cand1', '', 'cand1', 1, 'codex', 'gpt-6.2-sol', 'reserved', '2026-12-07T00:00:01Z', '2026-12-07T00:00:01Z')
                """
            )

    def test_schema_v10_to_v11_migration_fails_closed_on_concurrent_open_connection(self) -> None:
        db_path = self.root / "v10_contended.db"
        _create_v10_wal_db(db_path, uncheckpointed_wal=False)

        # Hold an already-open legacy v10 connection (simulates another running v0.4.0 Nice process!)
        ext_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            ext_conn.execute("SELECT COUNT(*) FROM missions").fetchone()
            with self.assertRaises(DatabaseProbeError) as ctx:
                NiceStore(db_path)
            self.assertIn("MIGRATION_LOCK_CONTENDED", str(ctx.exception))
            # Original DB MUST remain untouched at v10 and readable by the existing connection!
            self.assertEqual(ext_conn.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertFalse(Path(f"{db_path}.v10.bak").exists())
        finally:
            ext_conn.close()

        # Once external connection closes, upgrade succeeds cleanly
        store = NiceStore(db_path)
        self.addCleanup(store.close)
        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], _SCHEMA_VERSION)
        self.assertTrue(Path(f"{db_path}.v10.bak").exists())

    def test_schema_v10_to_v11_migration_rollback_on_mid_txn_error(self) -> None:
        db_path = self.root / "v10_rollback.db"
        _create_v10_wal_db(db_path, uncheckpointed_wal=False)

        def _boom() -> None:
            raise RuntimeError("injected_migration_crash")

        with self.assertRaises(RuntimeError):
            NiceStore(db_path, _migration_test_hook=_boom)

        # DB must cleanly roll back to v10 with zero corruption and original row intact
        self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_path), 10)
        chk = sqlite3.connect(str(db_path))
        try:
            self.assertEqual(chk.execute("PRAGMA user_version").fetchone()[0], 10)
            row = chk.execute("SELECT goal FROM missions WHERE mission_id = 'msn_v10_base'").fetchone()
            self.assertEqual(row[0], "base goal")
            tbls = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn("node_telemetry", tbls)
        finally:
            chk.close()

        # P2-1: Real SQLite DDL failure preserves `MIGRATION_DDL_FAILED` classification and rolls back cleanly!
        def _sql_ddl_boom() -> None:
            raise sqlite3.OperationalError("simulated DDL syntax/disk error")

        with self.assertRaises(DatabaseProbeError) as ddl_ctx:
            NiceStore(db_path, _migration_test_hook=_sql_ddl_boom)
        self.assertIn("MIGRATION_DDL_FAILED", str(ddl_ctx.exception))
        self.assertEqual(probe_sqlite_schema_version_zero_mutation(db_path), 10)

    def test_codex_rate_limits_sparse_merge_token_dedup_and_will_retry_vs_rate_limit(self) -> None:
        async def _run() -> None:
            # Part A: read_rate_limits + sparse update merge + duplicate/wrong-turn tokenUsage + willRetry=True
            observed_snapshots: list[ProviderQuotaSnapshotRecord] = []
            events_a: list[AdapterEvent] = []
            adapter_a = CodexAdapter(
                cwd=self.root,
                argv=_mock_argv("codex", "telemetry_edge_cases"),
                on_rate_limits_updated=lambda snaps: observed_snapshots.extend(snaps),
            )
            try:
                snaps = await adapter_a.read_rate_limits()
                self.assertEqual(len(snaps), 1)
                self.assertEqual(snaps[0].account_id, "acct-mock-1234")
                self.assertEqual(snaps[0].limit_id, "codex")
                self.assertEqual(snaps[0].plan_type, "plus")
                self.assertEqual(snaps[0].primary_used_percent, 10)
                self.assertEqual(snaps[0].secondary_used_percent, 82)
                self.assertTrue(snaps[0].ordinary_usage_allowed)

                handle = await adapter_a.open_session(
                    cwd=self.root,
                    model_profile=ModelProfileName.SOL,
                    permission_mode=PermissionMode.READ_ONLY,
                )

                async def _on_ev(ev: AdapterEvent) -> None:
                    events_a.append(ev)

                async def _on_apr(req: AdapterApprovalRequest) -> AdapterApprovalDecision:
                    return AdapterApprovalDecision(approved=False, reason="read-only")

                res_a = await adapter_a.run_turn(handle, "run edge telemetry", on_event=_on_ev, on_approval=_on_apr)
                self.assertEqual(res_a.status, "completed")
                self.assertEqual(res_a.text, "TELEMETRY_EDGE_OK")
                # Transient `willRetry=True` error emitted warning, NOT terminal failure/rate_limited
                self.assertIsNone(res_a.error)
                self.assertIsNone(res_a.error_code)
                self.assertFalse(res_a.rate_limited)
                retry_warnings = [e for e in events_a if e.kind == "warning" and e.payload.get("will_retry") is True]
                self.assertEqual(len(retry_warnings), 1)
                self.assertEqual(retry_warnings[0].payload.get("error_code"), "serverOverloaded")

                # Token usage MUST reflect ONLY the latest `last` block for this exact `(threadId, turnId)`:
                # NOT summed across duplicates, NOT cumulative `total` (6825), NOT wrong turn (19998)!
                nu = res_a.normalized_usage
                self.assertEqual(nu["observation"], ObservationKind.OBSERVED.value)
                self.assertEqual(nu["input_tokens"], 250)
                self.assertEqual(nu["cached_input_tokens"], 60)
                self.assertEqual(nu["cache_write_tokens"], 10)
                self.assertEqual(nu["output_tokens"], 75)
                self.assertEqual(nu["reasoning_tokens"], 25)
                self.assertEqual(nu["total_tokens"], 325)
                self.assertEqual(nu["context_window"], 256000)

                # Sparse `account/rateLimits/updated` must update primary=37 while preserving secondary=82, plan=plus, accountId, ordinaryUsageAllowed
                latest = adapter_a.last_rate_limits["codex"]
                self.assertEqual(latest.primary_used_percent, 37)
                self.assertEqual(latest.primary_window_mins, 300)
                self.assertEqual(latest.secondary_used_percent, 82)
                self.assertEqual(latest.secondary_window_mins, 10080)
                self.assertEqual(latest.plan_type, "plus")
                self.assertEqual(latest.account_id, "acct-mock-1234")
                self.assertTrue(latest.ordinary_usage_allowed)
                self.assertGreaterEqual(len(observed_snapshots), 2)
            finally:
                await adapter_a.close(grace_s=0.3)

            # Part B: Terminal `ErrorNotification(willRetry=False, codexErrorInfo="rateLimitExceeded")`
            events_b: list[AdapterEvent] = []
            adapter_b = CodexAdapter(cwd=self.root, argv=_mock_argv("codex", "rate_limit_error"))
            try:
                handle_b = await adapter_b.open_session(
                    cwd=self.root,
                    model_profile=ModelProfileName.SOL,
                    permission_mode=PermissionMode.READ_ONLY,
                )

                async def _on_ev_b(ev: AdapterEvent) -> None:
                    events_b.append(ev)

                async def _on_apr_b(req: AdapterApprovalRequest) -> AdapterApprovalDecision:
                    return AdapterApprovalDecision(approved=False, reason="read-only")

                res_b = await adapter_b.run_turn(handle_b, "trigger rl", on_event=_on_ev_b, on_approval=_on_apr_b)
                self.assertEqual(res_b.status, "failed")
                self.assertTrue(res_b.rate_limited)
                self.assertEqual(res_b.error_code, "rateLimitExceeded")
                self.assertIn("Rate limit exceeded", res_b.error or "")
                err_evs = [e for e in events_b if e.kind == "error"]
                self.assertEqual(len(err_evs), 1)
                self.assertEqual(err_evs[0].payload.get("error_code"), "rateLimitExceeded")
                self.assertFalse(err_evs[0].payload.get("will_retry"))
            finally:
                await adapter_b.close(grace_s=0.3)

        asyncio.run(_run())

    def test_antigravity_acp_usage_normalization_unknown_and_429_classification(self) -> None:
        async def _run() -> None:
            # 1. Observed usage from prompt_result.usage + context window from usage_update
            agy1 = AntigravityAdapter(cwd=self.root, argv=_mock_argv("acp", "standard_workflow"))
            try:
                h1 = await agy1.open_session(
                    cwd=self.root,
                    model_profile=ModelProfileName.HYDROGEN,
                    permission_mode=PermissionMode.READ_ONLY,
                )

                async def _noop_ev(ev: AdapterEvent) -> None:
                    return None

                async def _deny_apr(req: AdapterApprovalRequest) -> AdapterApprovalDecision:
                    return AdapterApprovalDecision(approved=False, reason="read-only")

                res1 = await agy1.run_turn(h1, "Reply OK", on_event=_noop_ev, on_approval=_deny_apr)
                self.assertEqual(res1.status, "completed")
                nu1 = res1.normalized_usage
                self.assertEqual(nu1["observation"], ObservationKind.OBSERVED.value)
                self.assertEqual(nu1["input_tokens"], 420)
                self.assertEqual(nu1["cached_input_tokens"], 120)
                self.assertEqual(nu1["cache_write_tokens"], 0)
                self.assertEqual(nu1["output_tokens"], 85)
                self.assertEqual(nu1["reasoning_tokens"], 30)
                self.assertEqual(nu1["total_tokens"], 625)
                self.assertEqual(nu1["context_used_tokens"], 17810)
                self.assertEqual(nu1["context_window"], 1048576)
            finally:
                await agy1.close(grace_s=0.3)

            # 2. Missing prompt_result.usage -> honest UNKNOWN (never 0!), still preserves context_window
            agy2 = AntigravityAdapter(cwd=self.root, argv=_mock_argv("acp", "no_usage"))
            try:
                h2 = await agy2.open_session(
                    cwd=self.root,
                    model_profile=ModelProfileName.HYDROGEN,
                    permission_mode=PermissionMode.READ_ONLY,
                )
                res2 = await agy2.run_turn(h2, "Reply OK", on_event=_noop_ev, on_approval=_deny_apr)
                self.assertEqual(res2.status, "completed")
                nu2 = res2.normalized_usage
                self.assertEqual(nu2["observation"], ObservationKind.UNKNOWN.value)
                self.assertIsNone(nu2["total_tokens"])
                self.assertEqual(nu2["context_used_tokens"], 1024)
                self.assertEqual(nu2["context_window"], 1048576)
            finally:
                await agy2.close(grace_s=0.3)

            # 3. ACP 429 RpcError classification
            agy3 = AntigravityAdapter(cwd=self.root, argv=_mock_argv("acp", "rate_limit_429"))
            try:
                h3 = await agy3.open_session(
                    cwd=self.root,
                    model_profile=ModelProfileName.HYDROGEN,
                    permission_mode=PermissionMode.READ_ONLY,
                )
                with self.assertRaises(RpcError) as ctx:
                    await agy3.run_turn(h3, "trigger 429", on_event=_noop_ev, on_approval=_deny_apr)
                rl, cat, retry_s = classify_provider_error(
                    message=ctx.exception.rpc_message,
                    rpc_code=ctx.exception.code,
                    data=ctx.exception.data,
                )
                self.assertTrue(rl)
                self.assertEqual(cat, "RESOURCE_EXHAUSTED")
                self.assertEqual(retry_s, 12.0)
            finally:
                await agy3.close(grace_s=0.3)

        asyncio.run(_run())

    def test_scheduler_and_candidate_review_persist_telemetry_and_bundle_dto(self) -> None:
        repo = self.root / "repo"
        base_sha = _init_git_repo(repo)
        db_path = self.root / "state" / "nice.db"
        store = NiceStore(db_path)
        self.addCleanup(store.close)
        broker = ApprovalBroker(store=store)

        wf = build_default_four_stage_workflow()
        sched = WorkflowDagScheduler(
            store=store,
            approval_broker=broker,
            gate_runner=QualityGateRunner(sandbox_mode="unsandboxed_test_only", require_network_isolation=False),
            require_sandboxed_gates=False,
            agy_custom_argv=_mock_argv("acp", "standard_workflow"),
            codex_custom_argv=_mock_argv("codex", "standard_workflow"),
        )

        async def _run() -> None:
            mission, _wf_run = sched.create_workflow_mission(
                repo_root=repo,
                title="Telemetry Check",
                prompt="Implement telemetry check",
                workflow=wf,
                gate_commands=[("py-check", [sys.executable, "-c", "import src.feature; assert src.feature.greet() == 'hello-nice'"])],
            )
            await sched.run_workflow(mission.mission_id)

            # Confirm candidate exists and run standalone formal `run_candidate_review`
            cands = store.list_workflow_candidates(mission.mission_id)
            self.assertGreaterEqual(len(cands), 1)
            cand = cands[-1]
            rev_rec = await run_candidate_review(
                store,
                store.get_mission(mission.mission_id) or mission,
                store.get_workflow_run(mission.mission_id) or _wf_run,
                cand.candidate_id,
                reviewer_provider=Provider.CODEX.value,
                reviewer_model="gpt-6.2-sol",
                reasoning_level="medium",
                require_sandboxed_gates=False,
                codex_custom_argv=_mock_argv("codex", "standard_workflow"),
            )
            self.assertEqual(rev_rec.verdict, "approved")

            # Verify node_telemetry recorded BOTH `dag_node` and `candidate_review` scopes with Observed tokens!
            rows = store.list_node_telemetry(mission.mission_id)
            scopes = {r.scope_kind for r in rows}
            self.assertIn("dag_node", scopes)
            self.assertIn("candidate_review", scopes)
            self.assertTrue(any(r.provider == "antigravity" and r.total_tokens == 625 for r in rows))
            self.assertTrue(any(r.provider == "codex" and r.scope_kind == "candidate_review" and r.total_tokens == 165 for r in rows))

            # Verify provider_quota_snapshots persisted Codex rate limits
            quotas = store.list_latest_provider_quota_snapshots()
            self.assertTrue(any(q.provider == "codex" and q.limit_id == "codex" and q.primary_used_percent == 10 for q in quotas))

            # Verify idempotent deduplication on `(provider, native_session_id, native_turn_id)`
            codex_row = next(r for r in rows if r.provider == "codex" and r.native_turn_id)
            before_count = len(rows)
            store.upsert_node_telemetry(
                NodeTelemetryRecord(
                    id=f"tel_dup_{uuid.uuid4().hex[:8]}",
                    mission_id=mission.mission_id,
                    owner_generation=codex_row.owner_generation,
                    scope_kind=codex_row.scope_kind,
                    node_id=codex_row.node_id,
                    candidate_id=codex_row.candidate_id,
                    attempt_no=codex_row.attempt_no,
                    provider=codex_row.provider,
                    native_model=codex_row.native_model,
                    reasoning_level=codex_row.reasoning_level,
                    native_session_id=codex_row.native_session_id,
                    native_turn_id=codex_row.native_turn_id,
                    duration_s=codex_row.duration_s,
                    usage_observation=ObservationKind.OBSERVED.value,
                    input_tokens=120,
                    output_tokens=45,
                    total_tokens=165,
                )
            )
            self.assertEqual(len(store.list_node_telemetry(mission.mission_id)), before_count)

            # Verify Desktop Worker bundle exposes read-only `telemetry_summary` and `provider_quotas`
            bundle = _serialize_mission_bundle(store, mission.mission_id)
            tsum = bundle["telemetry_summary"]
            self.assertEqual(tsum["observation"], ObservationKind.OBSERVED.value)
            self.assertGreaterEqual(tsum["total_calls"], 4)
            self.assertGreater(tsum["observed_total_tokens"], 0)
            self.assertEqual(tsum["rate_limited_calls"], 0)
            self.assertTrue(any(q["provider"] == "codex" and q["limit_id"] == "codex" for q in bundle["provider_quotas"]))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
