"""SQLite WAL persistence for Nice Studio DAG workflows, approvals, worktrees, gates, reviews, and merges."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import uuid

from nice.adapters.base import (
    DatabaseProbeError,
    UnsupportedSchemaVersionError,
)
from nice.config import ModelProfileName, Provider
from nice.core.models import (
    ApprovalRecord,
    ApprovalStatus,
    ApprovalType,
    BudgetReservationRecord,
    ManagedWorktreeRecord,
    MissionEventRecord,
    MissionRecord,
    NodeTelemetryRecord,
    ObservationKind,
    ProjectPolicyRecord,
    ProviderQuotaSnapshotRecord,
    QualityGateResult,
    ReviewReceipt,
    WorkflowCandidateGateRecord,
    WorkflowCandidateRecord,
    WorkflowCandidateReviewRecord,
    WorkflowMergeAuthorizationRecord,
    WorkflowNodeRunRecord,
    WorkflowRunRecord,
    utc_now_iso,
)
from nice.core.rework import ReworkLimitReached, available, ledger, limits
from nice.core.acceptance import normalize_requirements
from nice.adapters.base import MissionError
from nice.core.scrubbing import scrub_secret_text

# Schema version 12: Phase 4E human-signed project pre-authorization policies + merge policy binding.
_SCHEMA_VERSION = 12
MAX_MISSION_EVENTS_PER_MISSION = 5000

_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
_WAL_MAGIC_LE = 0x377F0682
_WAL_MAGIC_BE = 0x377F0683
_WAL_FORMAT_VERSION = 3007000


def _wal_checksum(data: bytes, endian: str, s0: int = 0, s1: int = 0) -> tuple[int, int]:
    fmt = endian + "II"
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def probe_sqlite_schema_version_zero_mutation(db_path: Path | str) -> int:
    """Pure-Python zero-mutation probe of SQLite main DB header + WAL checksum chain.

    NEVER calls `sqlite3.connect()` and NEVER creates, modifies, or deletes `-wal`/`-shm` sidecars.
    Raises `DatabaseProbeError` on unreadable/malformed DB or WAL headers, and raises
    `UnsupportedSchemaVersionError` when the committed snapshot `user_version > _SCHEMA_VERSION`.
    """
    path = Path(db_path)
    wal_path = Path(f"{path}-wal")

    if not path.exists():
        if wal_path.exists():
            try:
                wal_size = wal_path.stat().st_size
            except OSError as exc:
                raise DatabaseProbeError(f"Unreadable WAL sidecar `{wal_path}`: {exc}") from exc
            if wal_size > 0:
                raise DatabaseProbeError(f"Orphan non-empty WAL sidecar `{wal_path}` with missing DB `{path}`.")
        return 0

    try:
        with open(path, "rb") as f:
            hdr = f.read(100)
    except OSError as exc:
        raise DatabaseProbeError(f"Unable to read SQLite database `{path}`: {exc}") from exc

    if len(hdr) == 0:
        if wal_path.exists():
            try:
                wal_size = wal_path.stat().st_size
            except OSError as exc:
                raise DatabaseProbeError(f"Unreadable WAL sidecar `{wal_path}`: {exc}") from exc
            if wal_size > 0:
                raise DatabaseProbeError(f"Non-empty WAL sidecar `{wal_path}` for 0-byte DB `{path}`.")
        return 0

    if len(hdr) < 100 or hdr[:16] != _SQLITE_HEADER_MAGIC:
        raise DatabaseProbeError(f"Malformed SQLite header in `{path}`.")

    raw_ps = struct.unpack(">H", hdr[16:18])[0]
    page_size = 65536 if raw_ps == 1 else raw_ps
    if page_size < 512 or page_size > 65536 or (page_size & (page_size - 1)) != 0:
        raise DatabaseProbeError(f"Invalid SQLite page size `{page_size}` in `{path}`.")

    effective_uv = struct.unpack(">i", hdr[60:64])[0]

    if wal_path.exists():
        try:
            wal_size = wal_path.stat().st_size
        except OSError as exc:
            raise DatabaseProbeError(f"Unable to stat WAL `{wal_path}`: {exc}") from exc
        if wal_size > 0:
            try:
                with open(wal_path, "rb") as wf:
                    wal_hdr = wf.read(32)
                    if len(wal_hdr) < 32:
                        raise DatabaseProbeError(f"Malformed/truncated WAL header in `{wal_path}` ({len(wal_hdr)} bytes).")
                    magic, fmt_ver, wal_ps, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">IIIIIIII", wal_hdr)
                    if magic not in (_WAL_MAGIC_LE, _WAL_MAGIC_BE):
                        raise DatabaseProbeError(f"Invalid WAL magic `0x{magic:08x}` in `{wal_path}`.")
                    if fmt_ver != _WAL_FORMAT_VERSION:
                        raise DatabaseProbeError(f"Unsupported WAL format_version `{fmt_ver}` in `{wal_path}`.")
                    if wal_ps != page_size:
                        raise DatabaseProbeError(
                            f"WAL page_size `{wal_ps}` does not match DB page_size `{page_size}` in `{wal_path}`."
                        )
                    endian = "<" if magic == _WAL_MAGIC_LE else ">"
                    s0, s1 = _wal_checksum(wal_hdr[:24], endian, 0, 0)
                    if (s0, s1) != (hdr_s0, hdr_s1):
                        raise DatabaseProbeError(f"Invalid WAL header checksum in `{wal_path}`.")

                    pending_page1_uv: int | None = None
                    frame_idx = 0
                    while True:
                        frame_hdr = wf.read(24)
                        if len(frame_hdr) == 0:
                            break
                        if len(frame_hdr) < 24:
                            raise DatabaseProbeError(
                                f"Truncated WAL frame header at frame #{frame_idx} in `{wal_path}`; cannot safely determine committed snapshot."
                            )
                        payload = wf.read(page_size)
                        if len(payload) < page_size:
                            raise DatabaseProbeError(
                                f"Truncated WAL frame payload at frame #{frame_idx} in `{wal_path}`; cannot safely determine committed snapshot."
                            )
                        page_no, db_size_after_commit, f_salt1, f_salt2, f_s0, f_s1 = struct.unpack(">IIIIII", frame_hdr)
                        if (f_salt1, f_salt2) != (salt1, salt2):
                            # Frame belongs to a prior WAL generation prior to wrap-around -> normal end of valid WAL.
                            break
                        if page_no == 0:
                            raise DatabaseProbeError(
                                f"Corrupted current-generation WAL frame #{frame_idx} (page_no=0) in `{wal_path}`."
                            )
                        s0, s1 = _wal_checksum(frame_hdr[:8], endian, s0, s1)
                        s0, s1 = _wal_checksum(payload, endian, s0, s1)
                        if (s0, s1) != (f_s0, f_s1):
                            raise DatabaseProbeError(
                                f"Corrupted current-generation WAL checksum at frame #{frame_idx} in `{wal_path}`; refusing fail-closed without SQLite sidecar mutation."
                            )
                        if page_no == 1:
                            pending_page1_uv = struct.unpack(">i", payload[60:64])[0]
                        if db_size_after_commit > 0:
                            if pending_page1_uv is not None:
                                effective_uv = pending_page1_uv
                                pending_page1_uv = None
                        frame_idx += 1
            except DatabaseProbeError:
                raise
            except OSError as exc:
                raise DatabaseProbeError(f"Unable to read WAL `{wal_path}`: {exc}") from exc

    if effective_uv > _SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"Database `{path}` has committed schema user_version={effective_uv} > supported {_SCHEMA_VERSION}; "
            "refusing to open or mutate newer database."
        )
    return effective_uv


@contextmanager
def _acquire_open_lock(lock_path: Path, *, timeout_s: float = 5.0) -> Iterator[None]:
    """Acquire sibling OS exclusive file lock `<db_path>.open.lock` around pre-probe + open + migration."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(lock_path), flags, 0o666)
    except OSError as exc:
        raise DatabaseProbeError(f"Unable to open sibling lock `{lock_path}`: {exc}") from exc

    locked = False
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise DatabaseProbeError(
                            f"LOCK_CONTENDED: Timed out waiting for DB open lock `{lock_path}`: {exc}"
                        ) from exc
                    time.sleep(0.01)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise DatabaseProbeError(
                            f"LOCK_CONTENDED: Timed out waiting for DB open lock `{lock_path}`: {exc}"
                        ) from exc
                    time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    run_id TEXT,
    approval_type TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    summary TEXT NOT NULL,
    request_json TEXT NOT NULL,
    status TEXT NOT NULL,
    decided_by TEXT,
    comment TEXT NOT NULL DEFAULT '',
    mission_id TEXT,
    mission_generation INTEGER,
    operation_summary_sha256 TEXT,
    deadline_at TEXT,
    dispatch_state TEXT,
    revoked_reason TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, status);

CREATE TABLE IF NOT EXISTS managed_worktrees (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    worktree_root TEXT NOT NULL,
    worktree_path TEXT NOT NULL UNIQUE,
    branch_name TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_worktrees_task ON managed_worktrees(task_id, status);

CREATE TABLE IF NOT EXISTS quality_gates (
    gate_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    gate_name TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    command TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    sandbox_backend TEXT NOT NULL DEFAULT '',
    sandbox_enforced INTEGER NOT NULL DEFAULT 0,
    network_policy TEXT NOT NULL DEFAULT 'unverified',
    network_isolated INTEGER NOT NULL DEFAULT 0,
    head_sha_before TEXT NOT NULL DEFAULT '',
    head_sha_after TEXT NOT NULL DEFAULT '',
    worktree_clean_after INTEGER NOT NULL DEFAULT 0,
    duration_s REAL NOT NULL DEFAULT 0.0,
    output_tail TEXT NOT NULL DEFAULT '',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    gate_index INTEGER NOT NULL DEFAULT 0,
    argv_json TEXT NOT NULL DEFAULT '[]',
    argv_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quality_gates_task_sha ON quality_gates(task_id, commit_sha, created_at);

CREATE TABLE IF NOT EXISTS review_receipts (
    receipt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    review_run_id TEXT NOT NULL,
    handoff_id TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    diff_complete INTEGER NOT NULL DEFAULT 0,
    diff_truncated INTEGER NOT NULL DEFAULT 0,
    full_diff_reviewed INTEGER NOT NULL DEFAULT 0,
    reviewer_profile TEXT NOT NULL,
    verdict TEXT NOT NULL,
    verdict_raw TEXT NOT NULL DEFAULT '',
    gate_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_receipts_task ON review_receipts(task_id, created_at);

CREATE TABLE IF NOT EXISTS missions (
    mission_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    repo_common_dir TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_commit_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    pause_reason TEXT NOT NULL DEFAULT '',
    current_stage INTEGER NOT NULL DEFAULT 1,
    stage_models_json TEXT NOT NULL,
    high_risk_confirmed INTEGER NOT NULL DEFAULT 0,
    plan_rounds INTEGER NOT NULL DEFAULT 0,
    impl_rounds INTEGER NOT NULL DEFAULT 0,
    approved_plan_artifact_id TEXT,
    canonical_plan_sha256 TEXT,
    worktree_path TEXT,
    candidate_branch TEXT,
    candidate_head_sha TEXT,
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    latest_receipt_id TEXT,
    owner_generation INTEGER NOT NULL DEFAULT 1,
    supervisor_pid INTEGER,
    supervisor_create_time_ns INTEGER,
    worker_pid INTEGER,
    worker_create_time_ns INTEGER,
    job_tree_cleaned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_missions_status ON missions(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS mission_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    step_id TEXT,
    run_id TEXT,
    stage INTEGER,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mission_events_mission ON mission_events(mission_id, seq);

CREATE TABLE IF NOT EXISTS workflow_runs (
    mission_id TEXT PRIMARY KEY REFERENCES missions(mission_id) ON DELETE CASCADE,
    format_version INTEGER NOT NULL DEFAULT 2,
    snapshot_json TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    project_calls_dispatched INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL,
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_node_runs (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    review_verdict TEXT,
    provider TEXT NOT NULL,
    native_model TEXT NOT NULL,
    reasoning_level TEXT NOT NULL,
    input_sources_json TEXT NOT NULL DEFAULT '[]',
    output_text TEXT NOT NULL DEFAULT '',
    output_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    worktree_path TEXT,
    candidate_branch TEXT,
    target_base_commit_sha TEXT,
    worktree_start_commit_sha TEXT,
    candidate_id TEXT,
    candidate_head_sha TEXT,
    parent_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    conflict_info_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    ended_at TEXT,
    UNIQUE(mission_id, node_id, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_workflow_node_runs_mission_status
    ON workflow_node_runs(mission_id, status);

CREATE TABLE IF NOT EXISTS workflow_candidates (
    candidate_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    version_no INTEGER NOT NULL DEFAULT 1,
    supersedes_candidate_id TEXT,
    branch_name TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    worktree_start_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    has_code_changes INTEGER NOT NULL DEFAULT 0,
    files_changed_json TEXT NOT NULL DEFAULT '[]',
    protected_paths_touched_json TEXT NOT NULL DEFAULT '[]',
    is_high_risk INTEGER NOT NULL DEFAULT 0,
    contributing_providers_json TEXT NOT NULL DEFAULT '[]',
    parent_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    plan_output_sha256 TEXT NOT NULL DEFAULT '',
    gate_commands_json TEXT NOT NULL DEFAULT '[]',
    gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    protected_auth_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(mission_id, node_id, attempt_no, version_no)
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidates_mission
    ON workflow_candidates(mission_id, node_id, version_no DESC);

CREATE INDEX IF NOT EXISTS idx_workflow_candidates_status
    ON workflow_candidates(mission_id, status);

CREATE TABLE IF NOT EXISTS project_notes (
    common_dir TEXT PRIMARY KEY,
    notes_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_inputs (
    mission_id TEXT PRIMARY KEY REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    files_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_requirements (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    request TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_requirements ON workflow_requirements(mission_id, seq);

CREATE TABLE IF NOT EXISTS workflow_web_checks (
    candidate_id TEXT PRIMARY KEY REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    head_sha TEXT NOT NULL,
    gates_sha TEXT NOT NULL,
    report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_candidate_gates (
    gate_evidence_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    gate_id TEXT NOT NULL,
    gate_index INTEGER NOT NULL DEFAULT 0,
    argv_json TEXT NOT NULL DEFAULT '[]',
    argv_sha256 TEXT NOT NULL DEFAULT '',
    gate_commands_sha256 TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    exit_code INTEGER NOT NULL,
    sandbox_backend TEXT NOT NULL,
    sandbox_enforced INTEGER NOT NULL,
    network_policy TEXT NOT NULL,
    network_isolated INTEGER NOT NULL DEFAULT 0,
    worktree_clean_after INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidate_gates_cand
    ON workflow_candidate_gates(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_candidate_reviews (
    evidence_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES workflow_runs(mission_id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES workflow_candidates(candidate_id) ON DELETE CASCADE,
    receipt_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    binding_snapshot_sha256 TEXT NOT NULL,
    target_base_commit_sha TEXT NOT NULL,
    candidate_head_sha TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    target_head_sha_at_review TEXT NOT NULL,
    diff_sha256 TEXT NOT NULL,
    gate_commands_sha256 TEXT NOT NULL,
    gate_receipt_ids_sha256 TEXT NOT NULL,
    reviewer_provider TEXT NOT NULL,
    reviewer_model TEXT NOT NULL,
    reviewer_spec_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    full_diff_reviewed INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'valid',
    invalidation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_candidate_reviews_cand
    ON workflow_candidate_reviews(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS workflow_merge_authorizations (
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
    policy_id TEXT,
    policy_version_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_merges_cand
    ON workflow_merge_authorizations(candidate_id, created_at);

CREATE TABLE IF NOT EXISTS node_telemetry (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    owner_generation INTEGER NOT NULL,
    scope_kind TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    candidate_id TEXT NOT NULL DEFAULT '',
    attempt_no INTEGER NOT NULL DEFAULT 1,
    provider TEXT NOT NULL DEFAULT '',
    native_model TEXT NOT NULL DEFAULT '',
    reasoning_level TEXT NOT NULL DEFAULT '',
    native_session_id TEXT NOT NULL DEFAULT '',
    native_turn_id TEXT NOT NULL DEFAULT '',
    duration_s REAL NOT NULL DEFAULT 0.0,
    usage_observation TEXT NOT NULL DEFAULT 'unknown',
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    total_tokens INTEGER,
    context_window INTEGER,
    estimation_basis TEXT NOT NULL DEFAULT '',
    rate_limited INTEGER NOT NULL DEFAULT 0,
    error_category TEXT NOT NULL DEFAULT '',
    human_intervention_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_node_telemetry_mission
    ON node_telemetry(mission_id, created_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_node_telemetry_native_turn
    ON node_telemetry(mission_id, scope_kind, node_id, candidate_id, attempt_no, provider, native_session_id, native_turn_id)
    WHERE native_session_id <> '' AND native_turn_id <> '';

CREATE TABLE IF NOT EXISTS budget_reservations (
    reservation_id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
    owner_generation INTEGER NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    node_id TEXT NOT NULL DEFAULT '',
    candidate_id TEXT NOT NULL DEFAULT '',
    attempt_no INTEGER NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    native_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'reserved',
    estimated_tokens INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(mission_id, owner_generation, scope_key, attempt_no)
);

CREATE INDEX IF NOT EXISTS idx_budget_reservations_mission
    ON budget_reservations(mission_id, status);

CREATE TABLE IF NOT EXISTS provider_quota_snapshots (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    limit_id TEXT NOT NULL DEFAULT '',
    plan_type TEXT NOT NULL DEFAULT '',
    primary_used_percent INTEGER,
    primary_window_mins INTEGER,
    primary_resets_at INTEGER,
    secondary_used_percent INTEGER,
    secondary_window_mins INTEGER,
    secondary_resets_at INTEGER,
    ordinary_usage_allowed INTEGER,
    rate_limit_reached_type TEXT NOT NULL DEFAULT '',
    cooldown_until_epoch_s REAL,
    observation TEXT NOT NULL DEFAULT 'unknown',
    raw_sanitized_json TEXT NOT NULL DEFAULT '{}',
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_provider_quota_latest
    ON provider_quota_snapshots(provider, limit_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS project_policies (
    policy_id TEXT PRIMARY KEY,
    repo_common_dir_sha256 TEXT NOT NULL,
    policy_version_sha256 TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    allowed_write_globs_json TEXT NOT NULL DEFAULT '[]',
    allowed_command_prefixes_json TEXT NOT NULL DEFAULT '[]',
    frozen_gate_commands_json TEXT NOT NULL DEFAULT '[]',
    frozen_gate_commands_sha256 TEXT NOT NULL DEFAULT '',
    max_calls_per_mission INTEGER NOT NULL DEFAULT 16,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    allow_network INTEGER NOT NULL DEFAULT 0 CHECK (allow_network = 0),
    auto_merge_local INTEGER NOT NULL DEFAULT 0,
    signed_by_human INTEGER NOT NULL DEFAULT 1,
    signed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_project_policies_repo
    ON project_policies(repo_common_dir_sha256, signed_at DESC);
"""


class NiceStore:
    """Deterministic SQLite WAL state store with atomic multi-process run exclusion."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        _migration_test_hook: Any | None = None,
    ) -> None:
        raw_path = Path(db_path)
        resolved_parent = Path(os.path.realpath(str(raw_path.parent)))
        canonical_db = Path(os.path.normcase(str((resolved_parent / raw_path.name).resolve())))
        if raw_path.exists():
            canonical_db = Path(os.path.normcase(os.path.realpath(str(raw_path))))
        self.db_path = canonical_db
        self._migration_test_hook = _migration_test_hook
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Key the sibling lock deterministically by canonical physical DB file identity so aliases/symlinks serialize!
        open_lock_hash = hashlib.sha256(str(self.db_path).encode("utf-8")).hexdigest()[:16]
        self.open_lock_path = self.db_path.parent / f".nice_db_{open_lock_hash}.open.lock"
        self._lock = threading.RLock()
        with _acquire_open_lock(self.open_lock_path):
            probe_sqlite_schema_version_zero_mutation(self.db_path)
            self._conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                isolation_level=None,
                timeout=5.0,
            )
            self._conn.row_factory = sqlite3.Row
            try:
                with self._lock:
                    self._conn.execute("PRAGMA busy_timeout = 5000")
                    self._conn.execute("PRAGMA foreign_keys = ON")
                    self._ensure_schema_columns()
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
                raise

    def sensitive_paths(self) -> tuple[Path, ...]:
        """Return exact DB, WAL/SHM sidecar, and open-lock file paths (never the parent directory)."""
        if str(self.db_path) == ":memory:":
            return ()
        base = str(self.db_path)
        return (
            self.db_path,
            Path(f"{base}-wal"),
            Path(f"{base}-shm"),
            self.open_lock_path,
        )

    def _execute_schema_ddl_in_txn(self) -> None:
        for raw_stmt in SCHEMA_SQL.split(";"):
            stmt = raw_stmt.strip()
            if not stmt:
                continue
            if stmt.upper().startswith("PRAGMA"):
                continue
            self._conn.execute(stmt)

    def _backup_database_consistent(self, backup_path: Path) -> None:
        """Create a consistent SQLite snapshot via `sqlite3.Connection.backup()` covering all committed WAL frames."""
        tmp_path = Path(f"{backup_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        dst: sqlite3.Connection | None = None
        try:
            dst = sqlite3.connect(str(tmp_path))
            self._conn.backup(dst)
            dst.commit()
            dst.close()
            dst = None
            os.replace(str(tmp_path), str(backup_path))
        except Exception:
            if dst is not None:
                try:
                    dst.close()
                except Exception:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

    def _apply_schema_migrations_in_txn(
        self,
        *,
        current_ver: int,
        existing_tables: set[str],
    ) -> None:
        required_tables = {
            "missions",
            "approvals",
            "workflow_runs",
            "workflow_node_runs",
            "workflow_candidates",
            "workflow_candidate_gates",
            "workflow_web_checks",
            "workflow_requirements",
            "project_notes",
            "workflow_inputs",
            "workflow_candidate_reviews",
            "workflow_merge_authorizations",
            "node_telemetry",
            "budget_reservations",
            "provider_quota_snapshots",
            "project_policies",
        }
        if current_ver < _SCHEMA_VERSION or not required_tables.issubset(existing_tables):
            self._execute_schema_ddl_in_txn()

        apr_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(approvals)").fetchall()}
        if "mission_id" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN mission_id TEXT")
        if "mission_generation" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN mission_generation INTEGER")
        if "operation_summary_sha256" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN operation_summary_sha256 TEXT")
        if "deadline_at" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN deadline_at TEXT")
        if "dispatch_state" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN dispatch_state TEXT")
        if "revoked_reason" not in apr_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN revoked_reason TEXT")

        gate_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(quality_gates)").fetchall()}
        if "network_isolated" not in gate_cols:
            self._conn.execute("ALTER TABLE quality_gates ADD COLUMN network_isolated INTEGER NOT NULL DEFAULT 0")
        if "gate_index" not in gate_cols:
            self._conn.execute("ALTER TABLE quality_gates ADD COLUMN gate_index INTEGER NOT NULL DEFAULT 0")
        if "argv_json" not in gate_cols:
            self._conn.execute("ALTER TABLE quality_gates ADD COLUMN argv_json TEXT NOT NULL DEFAULT '[]'")
        if "argv_sha256" not in gate_cols:
            self._conn.execute("ALTER TABLE quality_gates ADD COLUMN argv_sha256 TEXT NOT NULL DEFAULT ''")

        wfr_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_runs)").fetchall()}
        if "project_calls_dispatched" not in wfr_cols:
            self._conn.execute("ALTER TABLE workflow_runs ADD COLUMN project_calls_dispatched INTEGER NOT NULL DEFAULT 0")
            # Pre-ledger policy missions have no provable remaining quota. Never grant a fresh budget on upgrade.
            self._conn.execute("""UPDATE workflow_runs SET project_calls_dispatched = 2147483647
                WHERE json_valid(snapshot_json) AND json_extract(snapshot_json, '$.project_policy_id') IS NOT NULL""")
        if "gate_commands_json" not in wfr_cols:
            self._conn.execute("ALTER TABLE workflow_runs ADD COLUMN gate_commands_json TEXT NOT NULL DEFAULT '[]'")
        if "gate_commands_sha256" not in wfr_cols:
            self._conn.execute("ALTER TABLE workflow_runs ADD COLUMN gate_commands_sha256 TEXT NOT NULL DEFAULT ''")

        wfn_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_node_runs)").fetchall()}
        if "worktree_path" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN worktree_path TEXT")
        if "candidate_branch" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN candidate_branch TEXT")
        if "target_base_commit_sha" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN target_base_commit_sha TEXT")
        if "worktree_start_commit_sha" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN worktree_start_commit_sha TEXT")
        if "candidate_id" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN candidate_id TEXT")
        if "candidate_head_sha" not in wfn_cols:
            self._conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN candidate_head_sha TEXT")
        if "parent_candidate_ids_json" not in wfn_cols:
            self._conn.execute(
                "ALTER TABLE workflow_node_runs ADD COLUMN parent_candidate_ids_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "conflict_info_json" not in wfn_cols:
            self._conn.execute(
                "ALTER TABLE workflow_node_runs ADD COLUMN conflict_info_json TEXT NOT NULL DEFAULT '{}'"
            )

        wma_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(workflow_merge_authorizations)").fetchall()
        }
        if "policy_id" not in wma_cols:
            self._conn.execute("ALTER TABLE workflow_merge_authorizations ADD COLUMN policy_id TEXT")
        if "policy_version_sha256" not in wma_cols:
            self._conn.execute("ALTER TABLE workflow_merge_authorizations ADD COLUMN policy_version_sha256 TEXT")

        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_approvals_pending
            ON approvals(task_id)
            WHERE status = 'pending'
            """
        )
        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_approvals_mission_pending
            ON approvals(mission_id, mission_generation, status)
            WHERE mission_id IS NOT NULL
            """
        )
        if self._migration_test_hook is not None and 0 < current_ver < _SCHEMA_VERSION:
            self._migration_test_hook()
        if current_ver < _SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _ensure_schema_columns(self) -> None:
        """Forward-compatible atomic migration driven by `PRAGMA user_version` (P0-1 / P0-3 / P1-5 / 4B.1).

        Checks `PRAGMA user_version <= _SCHEMA_VERSION` inside `BEGIN IMMEDIATE` BEFORE any WAL/DDL
        mutation. When upgrading an existing persistent database (`0 < user_version < _SCHEMA_VERSION`),
        acquires a true DB-level exclusive lock (`PRAGMA locking_mode = EXCLUSIVE` + `BEGIN EXCLUSIVE`,
        fail-closed if any other connection is open), runs `wal_checkpoint(TRUNCATE)` + `sqlite3.Connection.backup()`
        to `<db_path>.v<old>.bak`, and performs the DDL + `user_version` upgrade on the same exclusive connection.
        """
        # A writer can already own the DB before the migration-exclusive phase begins.
        try:
            self._begin_immediate()
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise DatabaseProbeError(f"MIGRATION_LOCK_CONTENDED: {exc}") from exc
            raise
        try:
            current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if current_ver > _SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(
                    f"Database `{self.db_path}` has schema user_version={current_ver} > supported {_SCHEMA_VERSION}."
                )
            jm_row = self._conn.execute("PRAGMA journal_mode").fetchone()
            jm = str(jm_row[0] or "").strip().lower() if jm_row is not None else ""
            existing_tables = {
                str(r["name"])
                for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

        is_existing_upgrade = (
            0 < current_ver < _SCHEMA_VERSION
            and bool(existing_tables)
            and str(self.db_path) != ":memory:"
        )

        if is_existing_upgrade:
            # Acquire true DB-level exclusive lock so no already-open legacy writer/reader can race backup or DDL.
            self._conn.execute("PRAGMA busy_timeout = 250")
            exclusive_acquired = False

            def _is_lock_busy_err(exc: sqlite3.OperationalError) -> bool:
                msg_l = str(exc).lower()
                return "locked" in msg_l or "busy" in msg_l

            try:
                try:
                    self._conn.execute("PRAGMA locking_mode = EXCLUSIVE")
                    self._conn.execute("BEGIN EXCLUSIVE")
                    exclusive_acquired = True
                    current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                    if current_ver > _SCHEMA_VERSION:
                        self._conn.execute("ROLLBACK")
                        raise UnsupportedSchemaVersionError(
                            f"Database `{self.db_path}` concurrently upgraded to user_version={current_ver} > {_SCHEMA_VERSION}."
                        )
                    self._conn.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    if _is_lock_busy_err(exc):
                        raise DatabaseProbeError(
                            f"MIGRATION_LOCK_CONTENDED: Cannot upgrade `{self.db_path}` from v{current_ver} to "
                            f"v{_SCHEMA_VERSION} while another SQLite connection is open; close other Nice processes and retry. ({exc})"
                        ) from exc
                    raise DatabaseProbeError(
                        f"MIGRATION_LOCK_FAILED: Exclusive lock setup failed while upgrading `{self.db_path}`: {exc}"
                    ) from exc

                if current_ver < _SCHEMA_VERSION:
                    if jm == "wal":
                        try:
                            ckpt = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        except sqlite3.OperationalError as exc:
                            code = "MIGRATION_LOCK_CONTENDED" if _is_lock_busy_err(exc) else "MIGRATION_CHECKPOINT_FAILED"
                            raise DatabaseProbeError(
                                f"{code}: WAL checkpoint failed while upgrading `{self.db_path}` from v{current_ver} to v{_SCHEMA_VERSION}: {exc}"
                            ) from exc
                        if ckpt is not None and int(ckpt[0]) != 0:
                            raise DatabaseProbeError(
                                f"MIGRATION_LOCK_CONTENDED: WAL checkpoint blocked while upgrading `{self.db_path}` "
                                f"from v{current_ver} to v{_SCHEMA_VERSION}; close other Nice processes and retry."
                            )
                    backup_path = Path(f"{self.db_path}.v{current_ver}.bak")
                    try:
                        self._backup_database_consistent(backup_path)
                    except Exception as exc:
                        raise DatabaseProbeError(
                            f"MIGRATION_BACKUP_FAILED: Failed to create consistent backup `{backup_path}` before upgrading `{self.db_path}`: {exc}"
                        ) from exc

                    try:
                        self._conn.execute("BEGIN EXCLUSIVE")
                    except sqlite3.OperationalError as exc:
                        code = "MIGRATION_LOCK_CONTENDED" if _is_lock_busy_err(exc) else "MIGRATION_DDL_FAILED"
                        raise DatabaseProbeError(
                            f"{code}: Failed to begin exclusive DDL transaction for `{self.db_path}`: {exc}"
                        ) from exc
                    try:
                        self._apply_schema_migrations_in_txn(
                            current_ver=current_ver,
                            existing_tables=existing_tables,
                        )
                        self._conn.execute("COMMIT")
                    except DatabaseProbeError:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                    except sqlite3.Error as exc:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        code = "MIGRATION_LOCK_CONTENDED" if _is_lock_busy_err(exc) else "MIGRATION_DDL_FAILED"
                        raise DatabaseProbeError(
                            f"{code}: Schema migration DDL/COMMIT failed while upgrading `{self.db_path}` "
                            f"from v{current_ver} to v{_SCHEMA_VERSION}: {exc}"
                        ) from exc
                    except Exception:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            finally:
                try:
                    self._conn.execute("PRAGMA locking_mode = NORMAL")
                    if exclusive_acquired:
                        self._conn.execute("BEGIN IMMEDIATE")
                        self._conn.execute("COMMIT")
                except sqlite3.Error:
                    pass
                try:
                    self._conn.execute("PRAGMA busy_timeout = 5000")
                except sqlite3.Error:
                    pass

            if jm != "wal":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            return

        # Step 2: Enable WAL mode ONLY after confirming user_version <= _SCHEMA_VERSION (cannot run inside txn).
        if jm != "wal":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")

        # Step 3: Re-check user_version inside BEGIN IMMEDIATE (guards non-cooperating external upgrades) and migrate atomically.
        self._begin_immediate()
        try:
            current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if current_ver > _SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(
                    f"Database `{self.db_path}` concurrently upgraded to user_version={current_ver} > {_SCHEMA_VERSION}."
                )
            self._apply_schema_migrations_in_txn(
                current_ver=current_ver,
                existing_tables=existing_tables,
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def read_snapshot(self):
        """Read related records at one WAL snapshot without taking a write lock."""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            self._conn.execute("BEGIN")
            try:
                yield
            finally:
                self._conn.rollback()

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    # ---- Safe PID + CreateTime verified orphan recovery (P0-2) ----

    # ---- Tasks ----

    # ---- Sessions ----

    # ---- Runs (atomic single-active exclusion + zero-write on contention loss) ----

    # ---- Events ----

    # ---- Approvals ----

    def create_approval(self, rec: ApprovalRecord) -> ApprovalRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO approvals (
                        id, task_id, run_id, approval_type, risk_level, summary,
                        request_json, status, decided_by, comment,
                        mission_id, mission_generation, operation_summary_sha256,
                        deadline_at, dispatch_state, revoked_reason,
                        created_at, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.id,
                        rec.task_id,
                        rec.run_id,
                        rec.approval_type.value,
                        rec.risk_level,
                        rec.summary,
                        json.dumps(rec.request_payload, ensure_ascii=False),
                        rec.status.value,
                        rec.decided_by,
                        rec.comment,
                        rec.mission_id,
                        rec.mission_generation,
                        rec.operation_summary_sha256,
                        rec.deadline_at,
                        rec.dispatch_state,
                        rec.revoked_reason,
                        rec.created_at,
                        rec.decided_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return rec

    def resolve_approval(
        self,
        approval_id: str,
        *,
        status: ApprovalStatus,
        decided_by: str,
        comment: str = "",
    ) -> None:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    UPDATE approvals
                    SET status = ?, decided_by = ?, comment = ?, decided_at = ?
                    WHERE id = ? AND status = 'pending' AND mission_generation IS NULL
                    """,
                    (status.value, decided_by, comment, utc_now_iso(), approval_id),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_approval(r: sqlite3.Row) -> ApprovalRecord:
        keys = set(r.keys())
        return ApprovalRecord(
            id=r["id"],
            task_id=r["task_id"],
            run_id=r["run_id"],
            approval_type=ApprovalType(r["approval_type"]),
            risk_level=r["risk_level"],
            summary=r["summary"],
            request_payload=json.loads(r["request_json"]),
            status=ApprovalStatus(r["status"]),
            decided_by=r["decided_by"],
            comment=r["comment"],
            mission_id=r["mission_id"] if "mission_id" in keys else None,
            mission_generation=(
                int(r["mission_generation"])
                if ("mission_generation" in keys and r["mission_generation"] is not None)
                else None
            ),
            operation_summary_sha256=r["operation_summary_sha256"] if "operation_summary_sha256" in keys else None,
            deadline_at=r["deadline_at"] if "deadline_at" in keys else None,
            dispatch_state=r["dispatch_state"] if "dispatch_state" in keys else None,
            revoked_reason=r["revoked_reason"] if "revoked_reason" in keys else None,
            created_at=r["created_at"],
            decided_at=r["decided_at"],
        )

    def list_approvals(self, task_id: str | None = None, limit: int = 100) -> list[ApprovalRecord]:
        with self._lock:
            if task_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM approvals WHERE task_id = ? ORDER BY created_at DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    # ---- Row mappers ----

    # ---- Phase 2: Persistent Directory RWLock (multi-reader / single-writer) ----

    # ---- Phase 2: Managed Worktrees ----

    def register_managed_worktree(self, rec: ManagedWorktreeRecord) -> ManagedWorktreeRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO managed_worktrees (
                        id, task_id, repo_root, worktree_root, worktree_path,
                        branch_name, target_branch, base_commit_sha, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.id,
                        rec.task_id,
                        rec.repo_root,
                        rec.worktree_root,
                        rec.worktree_path,
                        rec.branch_name,
                        rec.target_branch,
                        rec.base_commit_sha,
                        rec.status,
                        rec.created_at,
                        utc_now_iso(),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return rec

    # ---- Phase 2: HandoffPackets ----

    # ---- Phase 2: Quality Gates ----

    def record_quality_gate(self, gate: QualityGateResult) -> QualityGateResult:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO quality_gates (
                        gate_id, task_id, gate_name, commit_sha, passed, command, exit_code,
                        summary, sandbox_backend, sandbox_enforced, network_policy, network_isolated,
                        head_sha_before, head_sha_after, worktree_clean_after,
                        duration_s, output_tail, warnings_json,
                        gate_index, argv_json, argv_sha256, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gate.gate_id or f"qgt_{uuid.uuid4().hex[:12]}",
                        gate.task_id,
                        gate.gate_name,
                        gate.commit_sha,
                        int(gate.passed),
                        gate.command,
                        gate.exit_code,
                        gate.summary[:2000],
                        gate.sandbox_backend,
                        int(gate.sandbox_enforced),
                        gate.network_policy,
                        int(gate.network_isolated),
                        gate.head_sha_before,
                        gate.head_sha_after,
                        int(gate.worktree_clean_after),
                        gate.duration_s,
                        gate.output_tail[:4000],
                        json.dumps(list(gate.warnings), ensure_ascii=False),
                        int(gate.gate_index),
                        gate.argv_json,
                        gate.argv_sha256,
                        gate.created_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return gate

    # ---- Phase 2: Formal Sol Review Receipts (P0-4) ----

    def create_review_receipt(self, rec: ReviewReceipt) -> ReviewReceipt:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO review_receipts (
                        receipt_id, task_id, review_run_id, handoff_id,
                        base_commit_sha, candidate_head_sha, target_base_commit_sha,
                        diff_sha256, diff_complete, diff_truncated, full_diff_reviewed,
                        reviewer_profile, verdict, verdict_raw, gate_ids_json,
                        status, invalidation_reason, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.receipt_id,
                        rec.task_id,
                        rec.review_run_id,
                        rec.handoff_id,
                        rec.base_commit_sha,
                        rec.candidate_head_sha,
                        rec.target_base_commit_sha,
                        rec.diff_sha256,
                        int(rec.diff_complete),
                        int(rec.diff_truncated),
                        int(rec.full_diff_reviewed),
                        rec.reviewer_profile.value,
                        rec.verdict,
                        rec.verdict_raw[:32_000],
                        json.dumps(list(rec.gate_ids), ensure_ascii=False),
                        rec.status,
                        rec.invalidation_reason,
                        rec.created_at,
                        utc_now_iso(),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return rec

    def get_review_receipt(self, receipt_id: str) -> ReviewReceipt | None:
        if not receipt_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM review_receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            return self._row_to_review_receipt(row) if row else None

    # ---- Phase 2: Dual-SHA Commit-Bound Merge Approvals ----

    # ---- Phase 2 Milestone 2: Persistent Parallel Batches & Dependency Task Queue ----

    @staticmethod
    def _row_to_quality_gate(r: sqlite3.Row) -> QualityGateResult:
        keys = set(r.keys())
        return QualityGateResult(
            gate_id=r["gate_id"],
            task_id=r["task_id"],
            gate_name=r["gate_name"],
            commit_sha=r["commit_sha"],
            passed=bool(r["passed"]),
            command=r["command"],
            exit_code=int(r["exit_code"]),
            summary=r["summary"],
            sandbox_backend=r["sandbox_backend"],
            sandbox_enforced=bool(r["sandbox_enforced"]),
            network_policy=r["network_policy"],
            network_isolated=bool(r["network_isolated"]) if "network_isolated" in keys else False,
            head_sha_before=r["head_sha_before"],
            head_sha_after=r["head_sha_after"],
            worktree_clean_after=bool(r["worktree_clean_after"]),
            duration_s=float(r["duration_s"]),
            output_tail=r["output_tail"],
            warnings=tuple(json.loads(r["warnings_json"])),
            gate_index=int(r["gate_index"]) if ("gate_index" in keys and r["gate_index"] is not None) else 0,
            argv_json=r["argv_json"] if "argv_json" in keys else "",
            argv_sha256=r["argv_sha256"] if "argv_sha256" in keys else "",
            created_at=r["created_at"],
        )

    @staticmethod
    def _row_to_review_receipt(r: sqlite3.Row) -> ReviewReceipt:
        return ReviewReceipt(
            receipt_id=r["receipt_id"],
            task_id=r["task_id"],
            review_run_id=r["review_run_id"],
            handoff_id=r["handoff_id"],
            base_commit_sha=r["base_commit_sha"],
            candidate_head_sha=r["candidate_head_sha"],
            target_base_commit_sha=r["target_base_commit_sha"],
            diff_sha256=r["diff_sha256"],
            diff_complete=bool(r["diff_complete"]),
            diff_truncated=bool(r["diff_truncated"]),
            full_diff_reviewed=bool(r["full_diff_reviewed"]),
            reviewer_profile=ModelProfileName(r["reviewer_profile"]),
            verdict=r["verdict"],
            verdict_raw=r["verdict_raw"],
            gate_ids=tuple(json.loads(r["gate_ids_json"])),
            status=r["status"],
            invalidation_reason=r["invalidation_reason"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    # ---- Phase 3 M2: Missions, Artifacts, Steps, Events, Evidence, Merge Authorizations & Approvals ----

    def _insert_mission_locked(self, rec: MissionRecord) -> None:
        self._conn.execute(
            """
            INSERT INTO missions (
                mission_id, title, goal, repo_root, repo_common_dir, target_branch,
                base_commit_sha, status, pause_reason, current_stage, stage_models_json,
                high_risk_confirmed, plan_rounds, impl_rounds, approved_plan_artifact_id,
                canonical_plan_sha256, worktree_path, candidate_branch, candidate_head_sha,
                gate_commands_json, gate_commands_sha256, latest_receipt_id, owner_generation,
                supervisor_pid, supervisor_create_time_ns, worker_pid, worker_create_time_ns,
                job_tree_cleaned, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.mission_id,
                rec.title,
                rec.goal,
                rec.repo_root,
                rec.repo_common_dir,
                rec.target_branch,
                rec.base_commit_sha,
                rec.status,
                rec.pause_reason,
                int(rec.current_stage),
                json.dumps(rec.stage_models, ensure_ascii=False, sort_keys=True),
                int(rec.high_risk_confirmed),
                int(rec.plan_rounds),
                int(rec.impl_rounds),
                rec.approved_plan_artifact_id,
                rec.canonical_plan_sha256,
                rec.worktree_path,
                rec.candidate_branch,
                rec.candidate_head_sha,
                json.dumps(rec.gate_commands, ensure_ascii=False),
                rec.gate_commands_sha256,
                rec.latest_receipt_id,
                int(rec.owner_generation),
                rec.supervisor_pid,
                rec.supervisor_create_time_ns,
                rec.worker_pid,
                rec.worker_create_time_ns,
                int(rec.job_tree_cleaned),
                rec.created_at,
                rec.updated_at,
            ),
        )

    def create_mission(self, rec: MissionRecord) -> MissionRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._insert_mission_locked(rec)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return rec

    def get_mission(self, mission_id: str) -> MissionRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM missions WHERE mission_id = ?", (mission_id,)).fetchone()
            return self._row_to_mission(row) if row else None

    def list_missions(self, limit: int = 50) -> list[MissionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM missions WHERE status != 'planner_scope' ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_mission(r) for r in rows]

    def list_mission_summary_rows(self, limit: int = 50) -> list[tuple[MissionRecord, bool, bool, dict]]:
        """Fetch status and timeline together without loading full workflow snapshots."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.*,
                       EXISTS(SELECT 1 FROM approvals a
                              WHERE a.mission_id = m.mission_id AND a.status = 'pending'
                                AND a.mission_generation = m.owner_generation
                                AND m.status NOT IN ('completed','failed','cancelled')
                                AND (a.deadline_at IS NULL OR a.deadline_at >= ?)) AS has_pending,
                       w.mission_id IS NOT NULL AS is_dag,
                       CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,
                           '$.parent_mission_id', '$.wish_text', '$.iteration.source') END AS lineage
                FROM missions m
                LEFT JOIN workflow_runs w ON w.mission_id = m.mission_id
                WHERE m.status != 'planner_scope'
                ORDER BY m.updated_at DESC, m.created_at DESC
                LIMIT ?
                """,
                (utc_now_iso(), limit),
            ).fetchall()
            result = []
            for row in rows:
                summary = {}
                if row["lineage"]:
                    parent, wish, source = json.loads(row["lineage"])
                    if parent:
                        summary = {"parent_mission_id": parent, "wish_text": wish, "iteration": {"source": source}}
                result.append((self._row_to_mission(row), bool(row["has_pending"]), bool(row["is_dag"]), summary))
            return result

    def ensure_planner_scope_mission(
        self,
        scope_id: str,
        *,
        repo_root: str,
        repo_common_dir: str,
        goal: str,
        target_branch: str = "main",
        base_commit_sha: str = "",
    ) -> MissionRecord:
        """Atomically ensure a persistent read-only planner accounting scope row in `missions`."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO missions (
                        mission_id, title, goal, repo_root, repo_common_dir,
                        target_branch, base_commit_sha, status, pause_reason, current_stage,
                        stage_models_json, high_risk_confirmed, plan_rounds, impl_rounds,
                        gate_commands_json, gate_commands_sha256, owner_generation,
                        job_tree_cleaned, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'planner_scope', '', 0, '{}', 0, 0, 0, '[]', '', 1, 1, ?, ?)
                    """,
                    (
                        scope_id,
                        "Planner Scope",
                        goal,
                        repo_root,
                        repo_common_dir,
                        target_branch,
                        base_commit_sha,
                        now,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM missions WHERE mission_id = ?",
                    (scope_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        assert row is not None
        return self._row_to_mission(row)

    def get_planner_calls_used(self, mission_id: str, owner_generation: int) -> int:
        """Read durable pre-dispatch planner call counter (`missions.plan_rounds`) without row-limit blind spots."""
        with self._lock:
            row = self._conn.execute(
                "SELECT plan_rounds FROM missions WHERE mission_id = ? AND owner_generation = ?",
                (mission_id, int(owner_generation)),
            ).fetchone()
            return int(row["plan_rounds"] or 0) if row is not None else 0

    def try_consume_planner_call_slot(
        self,
        mission_id: str,
        owner_generation: int,
        *,
        max_calls: int,
        reservation_id: str | None = None,
    ) -> tuple[bool, int, str]:
        """Atomically persist planner dispatch slot BEFORE RPC send in one `BEGIN IMMEDIATE` transaction.

        Independent of `BudgetPolicy.enabled`: increments `missions.plan_rounds` strictly when
        `plan_rounds < max_calls`, and if a `reservation_id` is supplied, transitions it from
        `reserved -> dispatched` in the same transaction so crash after send never undercounts.
        """
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                m_row = self._conn.execute(
                    "SELECT owner_generation, plan_rounds FROM missions WHERE mission_id = ?",
                    (mission_id,),
                ).fetchone()
                if m_row is None:
                    self._conn.execute("ROLLBACK")
                    return False, 0, "MISSION_NOT_FOUND"
                if int(m_row["owner_generation"]) != int(owner_generation):
                    self._conn.execute("ROLLBACK")
                    return False, int(m_row["plan_rounds"] or 0), "STALE_MISSION_GENERATION"
                used = int(m_row["plan_rounds"] or 0)
                if used >= int(max_calls):
                    self._conn.execute("ROLLBACK")
                    return False, used, "PLANNER_GENERATION_LIMIT_EXCEEDED"
                if reservation_id is not None:
                    r_cur = self._conn.execute(
                        """
                        UPDATE budget_reservations
                        SET status = 'dispatched', updated_at = ?
                        WHERE reservation_id = ? AND mission_id = ? AND owner_generation = ? AND status = 'reserved'
                        """,
                        (now, reservation_id, mission_id, int(owner_generation)),
                    )
                    if r_cur.rowcount != 1:
                        self._conn.execute("ROLLBACK")
                        return False, used, "PLANNER_DISPATCH_FENCED"
                new_used = used + 1
                self._conn.execute(
                    "UPDATE missions SET plan_rounds = ?, updated_at = ? WHERE mission_id = ? AND owner_generation = ?",
                    (new_used, now, mission_id, int(owner_generation)),
                )
                self._conn.execute("COMMIT")
                return True, new_used, ""
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def update_mission(
        self,
        mission_id: str,
        *,
        only_if_generation: int | None = None,
        only_if_statuses: Iterable[str] | None = None,
        **updates: Any,
    ) -> int:
        mapping = {
            "title": lambda v: ("title = ?", str(v)),
            "target_branch": lambda v: ("target_branch = ?", str(v)),
            "base_commit_sha": lambda v: ("base_commit_sha = ?", str(v)),
            "status": lambda v: ("status = ?", str(v)),
            "pause_reason": lambda v: ("pause_reason = ?", str(v)),
            "current_stage": lambda v: ("current_stage = ?", int(v)),
            "stage_models": lambda v: ("stage_models_json = ?", json.dumps(v, ensure_ascii=False, sort_keys=True)),
            "high_risk_confirmed": lambda v: ("high_risk_confirmed = ?", int(bool(v))),
            "plan_rounds": lambda v: ("plan_rounds = ?", int(v)),
            "impl_rounds": lambda v: ("impl_rounds = ?", int(v)),
            "approved_plan_artifact_id": lambda v: ("approved_plan_artifact_id = ?", v),
            "canonical_plan_sha256": lambda v: ("canonical_plan_sha256 = ?", v),
            "worktree_path": lambda v: ("worktree_path = ?", v),
            "candidate_branch": lambda v: ("candidate_branch = ?", v),
            "candidate_head_sha": lambda v: ("candidate_head_sha = ?", v),
            "gate_commands": lambda v: ("gate_commands_json = ?", json.dumps(v, ensure_ascii=False)),
            "gate_commands_sha256": lambda v: ("gate_commands_sha256 = ?", str(v)),
            "latest_receipt_id": lambda v: ("latest_receipt_id = ?", v),
            "owner_generation": lambda v: ("owner_generation = ?", int(v)),
            "supervisor_pid": lambda v: ("supervisor_pid = ?", int(v) if v is not None else None),
            "supervisor_create_time_ns": lambda v: ("supervisor_create_time_ns = ?", int(v) if v is not None else None),
            "worker_pid": lambda v: ("worker_pid = ?", int(v) if v is not None else None),
            "worker_create_time_ns": lambda v: ("worker_create_time_ns = ?", int(v) if v is not None else None),
            "job_tree_cleaned": lambda v: ("job_tree_cleaned = ?", int(bool(v))),
        }
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [utc_now_iso()]
        for k, val in updates.items():
            if k in mapping:
                clause, param = mapping[k](val)
                fields.append(clause)
                vals.append(param)
        where = "mission_id = ?"
        vals.append(mission_id)
        if only_if_generation is not None:
            where += " AND owner_generation = ?"
            vals.append(int(only_if_generation))
        if only_if_statuses is not None:
            allowed = [str(s) for s in only_if_statuses]
            placeholders = ", ".join("?" for _ in allowed)
            where += f" AND status IN ({placeholders})"
            vals.extend(allowed)

        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(f"UPDATE missions SET {', '.join(fields)} WHERE {where}", vals)
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def abort_legacy_mission(self, mission_id: str, generation: int) -> bool:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                stopped = self._conn.execute(
                    """UPDATE missions SET status = 'cancelled', pause_reason = 'ABORTED_BY_USER', updated_at = ?
                       WHERE mission_id = ? AND owner_generation = ?
                         AND status NOT IN ('completed', 'failed', 'cancelled')
                         AND NOT EXISTS (SELECT 1 FROM workflow_runs WHERE mission_id = ?)""",
                    (now, mission_id, generation, mission_id),
                ).rowcount
                if stopped:
                    self._conn.execute(
                        """UPDATE approvals SET status = 'expired', dispatch_state = 'revoked',
                             revoked_reason = 'ABORTED_BY_USER', decided_at = ?
                           WHERE mission_id = ? AND status = 'pending'""",
                        (now, mission_id),
                    )
                self._conn.execute("COMMIT")
                return bool(stopped)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def advance_mission_generation(
        self,
        mission_id: str,
        *,
        expected_generation: int | None = None,
        supervisor_pid: int | None = None,
        supervisor_create_time_ns: int | None = None,
        worker_pid: int | None = None,
        worker_create_time_ns: int | None = None,
        reset_job_tree_cleaned: bool = True,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                row = self._conn.execute(
                    "SELECT owner_generation FROM missions WHERE mission_id = ?", (mission_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Mission `{mission_id}` not found.")
                cur_gen = int(row["owner_generation"])
                if expected_generation is not None and cur_gen != expected_generation:
                    raise ConcurrentRunError(
                        f"Mission `{mission_id}` generation changed ({expected_generation} -> {cur_gen})."
                    )
                new_gen = cur_gen + 1
                self._conn.execute(
                    """
                    UPDATE missions
                    SET owner_generation = ?,
                        supervisor_pid = ?,
                        supervisor_create_time_ns = ?,
                        worker_pid = ?,
                        worker_create_time_ns = ?,
                        job_tree_cleaned = CASE WHEN ? = 1 THEN 0 ELSE job_tree_cleaned END,
                        updated_at = ?
                    WHERE mission_id = ? AND owner_generation = ?
                    """,
                    (
                        new_gen,
                        supervisor_pid,
                        supervisor_create_time_ns,
                        worker_pid,
                        worker_create_time_ns,
                        int(reset_job_tree_cleaned),
                        now,
                        mission_id,
                        cur_gen,
                    ),
                )
                # Revoke stale pending approvals & stale L4 merge authorizations from prior generations
                self._conn.execute(
                    """
                    UPDATE approvals
                    SET status = ?, dispatch_state = 'revoked',
                        revoked_reason = 'Superseded by newer owner_generation',
                        decided_at = ?
                    WHERE mission_id = ? AND status = 'pending' AND (mission_generation IS NULL OR mission_generation < ?)
                    """,
                    (ApprovalStatus.EXPIRED.value, now, mission_id, new_gen),
                )
                self._conn.execute(
                    """
                    UPDATE workflow_merge_authorizations
                    SET status = 'revoked',
                        revoked_reason = 'Superseded by newer owner_generation',
                        updated_at = ?
                    WHERE mission_id = ? AND owner_generation < ? AND status = 'authorized'
                    """,
                    (now, mission_id, new_gen),
                )
                self._conn.execute("COMMIT")
                return new_gen
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_mission_job_tree_cleaned(self, mission_id: str, *, generation: int | None = None) -> int:
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    "UPDATE missions SET job_tree_cleaned = 1, updated_at = ? WHERE mission_id = ? AND owner_generation = ?"
                    if generation is not None
                    else "UPDATE missions SET job_tree_cleaned = 1, updated_at = ? WHERE mission_id = ?",
                    (utc_now_iso(), mission_id, int(generation))
                    if generation is not None
                    else (utc_now_iso(), mission_id),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_quality_gate(self, gate_id: str) -> QualityGateResult | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM quality_gates WHERE gate_id = ?", (gate_id,)
            ).fetchone()
            return self._row_to_quality_gate(row) if row is not None else None

    @staticmethod
    def _sanitize_mission_payload(payload: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in payload.items():
            if isinstance(v, str):
                out[str(k)] = scrub_secret_text(v, max_len=4000)
            elif isinstance(v, dict):
                out[str(k)] = NiceStore._sanitize_mission_payload(v)
            elif isinstance(v, list):
                out[str(k)] = [
                    scrub_secret_text(x, max_len=1000) if isinstance(x, str) else x
                    for x in v[:100]
                ]
            else:
                out[str(k)] = v
        return out

    def append_mission_event(self, ev: MissionEventRecord) -> MissionEventRecord:
        safe_summary = scrub_secret_text(ev.summary, max_len=500)
        safe_payload = self._sanitize_mission_payload(ev.payload or {})
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO mission_events (
                        mission_id, step_id, run_id, stage, kind, summary, payload_json, ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev.mission_id,
                        ev.step_id,
                        ev.run_id,
                        ev.stage,
                        ev.kind,
                        safe_summary,
                        json.dumps(safe_payload, ensure_ascii=False),
                        ev.ts,
                    ),
                )
                ev.seq = int(cur.lastrowid or 0)
                # Find the newest excess row via (mission_id, seq); no cutoff means nothing to trim.
                self._conn.execute(
                    """
                    DELETE FROM mission_events
                    WHERE mission_id = ?
                      AND seq <= (
                          SELECT seq FROM mission_events
                          WHERE mission_id = ?
                          ORDER BY seq DESC
                          LIMIT 1 OFFSET ?
                      )
                    """,
                    (ev.mission_id, ev.mission_id, MAX_MISSION_EVENTS_PER_MISSION),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return ev

    def list_model_speech_page(self, mission_id: str, since_seq: int) -> dict[str, Any]:
        # Only the scrubbed adapter text channel, never tool payloads or scheduler-generated node outputs.
        with self._lock:
            rows = self._conn.execute(
                """SELECT seq, step_id, ts, payload_json FROM mission_events
                   WHERE mission_id = ? AND seq > ? AND kind = 'stream_delta'
                   ORDER BY seq LIMIT 33""",
                (mission_id, since_seq),
            ).fetchall()
        chunks = []
        for row in rows[:32]:
            payload = json.loads(row["payload_json"])
            text = payload.get("text")
            if isinstance(text, str) and text:
                chunks.append({
                    "seq": str(row["seq"]), "ts": row["ts"], "text": text,
                    "node_id": row["step_id"] or payload.get("node_id"),
                    "attempt_no": payload.get("attempt_no"), "native_model": payload.get("native_model"),
                })
        return {
            "chunks": chunks, "has_more": len(rows) > 32,
            "cursor": str(rows[min(len(rows), 32) - 1]["seq"]) if rows else str(since_seq),
        }

    def list_mission_events(
        self,
        mission_id: str,
        *,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[MissionEventRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM mission_events
                WHERE mission_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (mission_id, int(since_seq), int(limit)),
            ).fetchall()
            return [
                MissionEventRecord(
                    seq=int(r["seq"]),
                    mission_id=r["mission_id"],
                    step_id=r["step_id"],
                    run_id=r["run_id"],
                    stage=int(r["stage"]) if r["stage"] is not None else None,
                    kind=r["kind"],
                    summary=r["summary"],
                    payload=json.loads(r["payload_json"]),
                    ts=r["ts"],
                )
                for r in rows
            ]

    def close_unanswered_mission_approval(
        self, approval_id: str, *, mission_id: str, mission_generation: int,
        expected_summary_sha256: str, status: ApprovalStatus, reason: str,
    ) -> bool:
        """Audit an unanswered request. This transition never creates a dispatchable receipt."""
        if status not in (ApprovalStatus.TIMEOUT, ApprovalStatus.CANCELLED):
            raise ValueError("Only unanswered terminal states are allowed")

        def close(conn: sqlite3.Connection) -> bool:
            return conn.execute(
                """
                UPDATE approvals SET status = ?, dispatch_state = 'denied', decided_by = ?,
                                     comment = ?, decided_at = ?
                WHERE id = ? AND mission_id = ? AND mission_generation = ?
                  AND operation_summary_sha256 = ? AND status = 'pending'
                  AND dispatch_state = 'pending' AND revoked_reason IS NULL
                  AND EXISTS (SELECT 1 FROM missions m WHERE m.mission_id = approvals.mission_id
                              AND m.owner_generation = approvals.mission_generation)
                """,
                (status.value, "timeout_guard" if status == ApprovalStatus.TIMEOUT else "cancellation_guard",
                 reason, utc_now_iso(), approval_id, mission_id, mission_generation, expected_summary_sha256),
            ).rowcount == 1

        return self.run_in_immediate_transaction(close)

    def resolve_mission_approval_atomic(
        self,
        approval_id: str,
        *,
        mission_id: str,
        mission_generation: int,
        expected_summary_sha256: str | None,
        approved: bool,
        decided_by: str,
        comment: str = "",
        now_iso: str | None = None,
        require_policy_id: str | None = None,
        require_policy_version_sha256: str | None = None,
    ) -> ApprovalRecord | None:
        new_status = ApprovalStatus.APPROVED.value if approved else ApprovalStatus.DENIED.value
        new_dispatch = "approved_decided" if approved else "denied"
        with self._lock:
            self._begin_immediate()
            try:
                now = now_iso or utc_now_iso()
                if approved and (require_policy_id is not None or require_policy_version_sha256 is not None):
                    m_pol = self._conn.execute(
                        "SELECT owner_generation, status, target_branch, repo_common_dir FROM missions WHERE mission_id = ?",
                        (mission_id,),
                    ).fetchone()
                    if (
                        m_pol is None
                        or int(m_pol["owner_generation"]) != int(mission_generation)
                        or str(m_pol["status"] or "") in ("cancelled", "failed", "completed")
                    ):
                        self._conn.execute("ROLLBACK")
                        return None
                    m_repo_sha = hashlib.sha256(str(m_pol["repo_common_dir"]).encode("utf-8")).hexdigest()
                    if not self._verify_project_policy_in_txn(
                        policy_id=require_policy_id,
                        policy_version_sha256=require_policy_version_sha256,
                        now_iso=now,
                        expected_repo_common_dir_sha256=m_repo_sha,
                        expected_target_branch=str(m_pol["target_branch"] or ""),
                        require_auto_merge_local=False,
                    ):
                        self._conn.execute("ROLLBACK")
                        return None
                where = (
                    "id = ? AND mission_id = ? AND mission_generation = ? "
                    "AND status = 'pending' AND revoked_reason IS NULL "
                    "AND (deadline_at IS NULL OR deadline_at >= ?) "
                    "AND EXISTS ("
                    "  SELECT 1 FROM missions m "
                    "  WHERE m.mission_id = approvals.mission_id "
                    "    AND m.owner_generation = approvals.mission_generation "
                    "    AND m.status NOT IN ('cancelled', 'failed', 'completed')"
                    ")"
                )
                params: list[Any] = [new_status, decided_by, comment, new_dispatch, now, approval_id, mission_id, int(mission_generation), now]
                if expected_summary_sha256 is not None:
                    where += " AND operation_summary_sha256 = ?"
                    params.append(expected_summary_sha256)
                binding = ""
                if approved and require_policy_id is not None:
                    binding = ", request_json = json_set(request_json, '$._dispatch_policy_id', ?, '$._dispatch_policy_version', ?)"
                    params[5:5] = [require_policy_id, require_policy_version_sha256]
                cur = self._conn.execute(
                    f"""
                    UPDATE approvals
                    SET status = ?, decided_by = ?, comment = ?, dispatch_state = ?, decided_at = ?{binding}
                    WHERE {where}
                    """,
                    params,
                )
                if cur.rowcount != 1:
                    self._conn.execute("ROLLBACK")
                    return None
                row = self._conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_approval(row) if row else None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_approval_reply_dispatched(
        self,
        approval_id: str,
        *,
        mission_id: str,
        mission_generation: int,
        expected_summary_sha256: str | None = None,
        now_iso: str | None = None,
        require_policy_id: str | None = None,
        require_policy_version_sha256: str | None = None,
    ) -> bool:
        with self._lock:
            self._begin_immediate()
            try:
                now = now_iso or utc_now_iso()
                decision = self._conn.execute(
                    """
                    SELECT request_json, decided_by FROM approvals WHERE id = ?
                      AND mission_id = ? AND mission_generation = ? AND dispatch_state = 'approved_decided'
                    """,
                    (approval_id, mission_id, int(mission_generation)),
                ).fetchone()
                if decision is None:
                    self._conn.execute("COMMIT")
                    return False
                payload = json.loads(decision["request_json"])
                stored_id = payload.get("_dispatch_policy_id")
                stored_version = payload.get("_dispatch_policy_version")
                policy_bound = (
                    stored_id is not None or stored_version is not None
                    or str(decision["decided_by"] or "").startswith("project_policy:")
                )
                if policy_bound or require_policy_id is not None or require_policy_version_sha256 is not None:
                    m_pol = self._conn.execute(
                        "SELECT owner_generation, status, target_branch, repo_common_dir FROM missions WHERE mission_id = ?",
                        (mission_id,),
                    ).fetchone()
                    pol_ok = False
                    if (
                        stored_id is not None
                        and stored_version is not None
                        and require_policy_id == stored_id
                        and require_policy_version_sha256 == stored_version
                        and m_pol is not None
                        and int(m_pol["owner_generation"]) == int(mission_generation)
                        and str(m_pol["status"] or "") not in ("cancelled", "failed", "completed")
                    ):
                        m_repo_sha = hashlib.sha256(str(m_pol["repo_common_dir"]).encode("utf-8")).hexdigest()
                        pol_ok = self._verify_project_policy_in_txn(
                            policy_id=require_policy_id,
                            policy_version_sha256=require_policy_version_sha256,
                            now_iso=now,
                            expected_repo_common_dir_sha256=m_repo_sha,
                            expected_target_branch=str(m_pol["target_branch"] or ""),
                            require_auto_merge_local=False,
                        )
                    if not pol_ok:
                        self._conn.execute(
                            """
                            UPDATE approvals
                            SET status = ?, dispatch_state = 'revoked',
                                revoked_reason = 'POLICY_INVALIDATED_BEFORE_DISPATCH'
                            WHERE id = ? AND mission_id = ? AND mission_generation = ? AND dispatch_state = 'approved_decided'
                            """,
                            (ApprovalStatus.CANCELLED.value, approval_id, mission_id, int(mission_generation)),
                        )
                        self._conn.execute("COMMIT")
                        return False
                cur = self._conn.execute(
                    """
                    UPDATE approvals
                    SET dispatch_state = 'reply_dispatched'
                    WHERE id = ? AND mission_id = ? AND mission_generation = ?
                      AND dispatch_state = 'approved_decided' AND revoked_reason IS NULL
                      AND (? IS NULL OR operation_summary_sha256 = ?)
                      AND (deadline_at IS NULL OR deadline_at >= ?)
                      AND EXISTS (
                        SELECT 1 FROM missions m
                        WHERE m.mission_id = approvals.mission_id
                          AND m.owner_generation = approvals.mission_generation
                          AND m.status NOT IN ('cancelled', 'failed', 'completed')
                      )
                    """,
                    (approval_id, mission_id, int(mission_generation), expected_summary_sha256, expected_summary_sha256, now),
                )
                if cur.rowcount != 1:
                    self._conn.execute(
                        """
                        UPDATE approvals SET status = ?, dispatch_state = 'revoked',
                            revoked_reason = 'APPROVAL_INVALIDATED_BEFORE_DISPATCH'
                        WHERE id = ? AND mission_id = ? AND mission_generation = ?
                          AND dispatch_state = 'approved_decided'
                        """,
                        (ApprovalStatus.CANCELLED.value, approval_id, mission_id, int(mission_generation)),
                    )
                self._conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def revoke_undispatched_approval(
        self, approval_id: str, *, mission_id: str, mission_generation: int, reason: str
    ) -> None:
        """Retire only this decision; a reply past the dispatch cut-off stays dispatched."""
        def _revoke(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE approvals SET status = ?, dispatch_state = 'revoked', revoked_reason = ?
                WHERE id = ? AND mission_id = ? AND mission_generation = ?
                  AND dispatch_state = 'approved_decided'
                """,
                (ApprovalStatus.CANCELLED.value, reason, approval_id, mission_id, int(mission_generation)),
            )

        self.run_in_immediate_transaction(_revoke)

    def revoke_pending_mission_approvals(
        self, mission_id: str, reason: str, *, expected_generation: int | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    UPDATE approvals
                    SET status = :status, dispatch_state = 'revoked', revoked_reason = :reason,
                        decided_by = CASE WHEN :reason = 'MISSION_CANCELLED' AND status = 'pending'
                                          THEN COALESCE(decided_by, 'cancellation_guard') ELSE decided_by END,
                        decided_at = COALESCE(decided_at, :now)
                    WHERE mission_id = :mission_id AND (status = 'pending' OR dispatch_state = 'approved_decided')
                      AND (:gen IS NULL OR (mission_generation = :gen AND EXISTS (
                        SELECT 1 FROM missions WHERE mission_id = :mission_id AND owner_generation = :gen
                      )))
                    """,
                    {"status": ApprovalStatus.CANCELLED.value, "reason": reason[:500], "now": now,
                     "mission_id": mission_id, "gen": expected_generation},
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_mission_prompt_records(self, mission_id: str, generation: int) -> list[ApprovalRecord]:
        """Exclude decided tool calls and previous owners from desktop updates."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM approvals WHERE mission_id = ? AND mission_generation = ?
                   AND (status IN ('pending','timeout','expired')
                        OR (status = 'cancelled' AND decided_by = 'cancellation_guard'))
                   ORDER BY created_at DESC, rowid DESC""", (mission_id, generation),
            ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    def list_mission_approvals(self, mission_id: str, *, pending_only: bool = False) -> list[ApprovalRecord]:
        with self._lock:
            sql = "SELECT * FROM approvals WHERE mission_id = ?"
            if pending_only:
                sql += " AND status = 'pending'"
            sql += " ORDER BY created_at DESC"
            rows = self._conn.execute(sql, (mission_id,)).fetchall()
            return [self._row_to_approval(r) for r in rows]

    @staticmethod
    def _row_to_mission(r: sqlite3.Row) -> MissionRecord:
        return MissionRecord(
            mission_id=r["mission_id"],
            title=r["title"],
            goal=r["goal"],
            repo_root=r["repo_root"],
            repo_common_dir=r["repo_common_dir"],
            target_branch=r["target_branch"],
            base_commit_sha=r["base_commit_sha"],
            status=r["status"],
            pause_reason=r["pause_reason"],
            current_stage=int(r["current_stage"]),
            stage_models=json.loads(r["stage_models_json"]),
            high_risk_confirmed=bool(r["high_risk_confirmed"]),
            plan_rounds=int(r["plan_rounds"]),
            impl_rounds=int(r["impl_rounds"]),
            approved_plan_artifact_id=r["approved_plan_artifact_id"],
            canonical_plan_sha256=r["canonical_plan_sha256"],
            worktree_path=r["worktree_path"],
            candidate_branch=r["candidate_branch"],
            candidate_head_sha=r["candidate_head_sha"],
            gate_commands=json.loads(r["gate_commands_json"]),
            gate_commands_sha256=r["gate_commands_sha256"],
            latest_receipt_id=r["latest_receipt_id"],
            owner_generation=int(r["owner_generation"]),
            supervisor_pid=int(r["supervisor_pid"]) if r["supervisor_pid"] is not None else None,
            supervisor_create_time_ns=(
                int(r["supervisor_create_time_ns"]) if r["supervisor_create_time_ns"] is not None else None
            ),
            worker_pid=int(r["worker_pid"]) if r["worker_pid"] is not None else None,
            worker_create_time_ns=(
                int(r["worker_create_time_ns"]) if r["worker_create_time_ns"] is not None else None
            ),
            job_tree_cleaned=bool(r["job_tree_cleaned"]),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    def project_notes(self, common_dir, notes=None) -> dict:
        with self._lock:
            key = os.path.normcase(str(common_dir))
            if notes is not None:
                self._conn.execute("INSERT OR REPLACE INTO project_notes VALUES(?,?)",
                                   (key, json.dumps(notes, ensure_ascii=False)))
            row = self._conn.execute("SELECT notes_json FROM project_notes WHERE common_dir=?", (key,)).fetchone()
            return json.loads(row[0]) if row else {}

    def workflow_inputs(self, mid: str) -> list:
        with self._lock:
            row = self._conn.execute("SELECT files_json FROM workflow_inputs WHERE mission_id=?", (mid,)).fetchone()
            return json.loads(row[0]) if row else []

    def _queue_tail_locked(self, common_dir: str, source_mid: str | None = None):
        # A selected, immutable candidate can be refined before its own parent is approved.
        # Other running or queued jobs still own their place. Never silently queue a pinned
        # version behind a job that may move its target branch.
        row = self._conn.execute("""
            WITH RECURSIVE origins(mid) AS (
                SELECT ? WHERE ? IS NOT NULL
                UNION
                SELECT json_extract(p.snapshot_json,'$.iteration.source.mission_id')
                FROM workflow_runs p JOIN origins o ON p.mission_id=o.mid
                WHERE json_extract(p.snapshot_json,'$.iteration.source.mission_id') IS NOT NULL
            )
            SELECT w.mission_id FROM workflow_runs w JOIN missions m USING(mission_id)
            WHERE m.repo_common_dir=?
                AND NOT (w.status IN ('completed','paused_for_human') AND w.mission_id IN (SELECT mid FROM origins))
                AND (w.status NOT IN ('completed','failed','cancelled')
                OR (w.status='completed' AND json_extract(w.snapshot_json,'$.workflow.delivery_mode') IN ('confirm','competition')
                    AND EXISTS (SELECT 1 FROM workflow_candidates c WHERE c.mission_id=w.mission_id
                                AND c.status='ready_to_merge')
                    AND NOT EXISTS (SELECT 1 FROM workflow_runs child
                        WHERE child.status NOT IN ('failed','cancelled')
                        AND json_extract(child.snapshot_json,'$.iteration.source.mission_id')=w.mission_id)))
            ORDER BY w.rowid DESC LIMIT 1""", (source_mid, source_mid, common_dir)).fetchone()
        return row[0] if row else None

    def queue_front(self, common_dir) -> str | None:
        with self._lock:
            first = self._conn.execute("""
                SELECT w.mission_id FROM workflow_runs w JOIN missions m USING(mission_id)
                WHERE m.repo_common_dir=? AND w.status='queued' ORDER BY w.rowid LIMIT 1""",
                (str(common_dir),)).fetchone()
            return first[0] if first else None

    def dependency(self, mid: str) -> dict:
        with self._lock:
            run = self.get_workflow_run(mid)
            if not run or run.status != "queued":
                return {}
            parent = json.loads(run.snapshot_json)["after"]
            row = self._conn.execute("""
                SELECT m.title,w.status,json_extract(w.snapshot_json,'$.workflow.delivery_mode') AS delivery,
                    EXISTS(SELECT 1 FROM workflow_candidates c WHERE c.mission_id=w.mission_id
                           AND c.status='ready_to_merge') AS review_ready
                FROM workflow_runs w JOIN missions m USING(mission_id) WHERE w.mission_id=?""", (parent,)).fetchone()
            status = row["status"] if row else "missing"
            if status == "completed" and row["delivery"] in ("confirm", "competition") and row["review_ready"]:
                status = "awaiting_merge"
            return {"mission_id": parent, "title": row["title"] if row else parent, "status": status}

    def fail_queued(self, mid, reason):
        with self._lock:
            self._begin_immediate()
            try:
                updated = self._conn.execute(
                    "UPDATE workflow_runs SET status='failed' WHERE mission_id=? AND status='queued'", (mid,))
                if updated.rowcount:
                    self._conn.execute("UPDATE missions SET status='failed',pause_reason=? WHERE mission_id=?",
                                       (reason, mid))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def claim_queued(self, mid, sha, *, proceed=False, owner: dict) -> bool:
        """Recheck the dependency and bind the branch tip exactly once, before the first dispatch."""
        with self._lock:
            self._begin_immediate()
            try:
                m = self.get_mission(mid)
                dep = self.dependency(mid)
                allowed = ("completed", "cancelled", "failed", "missing") if proceed else ("completed",)
                if (not m or dep.get("status") not in allowed or self.queue_front(m.repo_common_dir) != mid
                        or self._conn.execute("""SELECT 1 FROM workflow_runs w JOIN missions m USING(mission_id)
                            WHERE m.repo_common_dir=? AND w.status NOT IN ('completed','failed','cancelled','queued')""",
                            (m.repo_common_dir,)).fetchone()):
                    self._conn.execute("ROLLBACK")
                    return False
                snap = json.loads(self.get_workflow_run(mid).snapshot_json)
                snap["base_commit_sha"] = sha
                snap["project_notes"] = self.project_notes(m.repo_common_dir)
                encoded = json.dumps(snap, ensure_ascii=False, sort_keys=True)
                now = utc_now_iso()
                self._conn.execute("""UPDATE workflow_runs SET status='running',snapshot_json=?,snapshot_sha256=?,
                                      updated_at=? WHERE mission_id=?""",
                                   (encoded, hashlib.sha256(encoded.encode()).hexdigest(), now, mid))
                self._conn.execute("""UPDATE missions SET status='running',base_commit_sha=?,pause_reason='',
                                      owner_generation=owner_generation+1, supervisor_pid=?,supervisor_create_time_ns=?,
                                      worker_pid=?,worker_create_time_ns=?,job_tree_cleaned=0,updated_at=? WHERE mission_id=?""",
                                   (sha, owner["supervisor_pid"], owner["supervisor_create_time_ns"],
                                    owner["worker_pid"], owner["worker_create_time_ns"], now, mid))
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def create_workflow_run(
        self,
        mission: MissionRecord,
        wf_run: WorkflowRunRecord,
        initial_nodes: list[WorkflowNodeRunRecord],
        *, serial: bool = False, inputs: list | None = None,
    ) -> WorkflowRunRecord:
        """Atomically create a mission, frozen DAG snapshot, and initial pending node records."""
        with self._lock:
            self._begin_immediate()
            try:
                data = json.loads(wf_run.snapshot_json) if serial else {}
                source = (data.get("iteration") or {}).get("source")
                source_mid = source["mission_id"] if source else None
                if source_mid:
                    original = self.get_workflow_run(source_mid)
                    if (not original or original.status not in ("completed", "paused_for_human")
                            or source_mid != data.get("parent_mission_id")):
                        raise MissionError("ITERATION_CHANGED", "来源任务已变化，请重新核对版本。")
                parent = self._queue_tail_locked(mission.repo_common_dir, source_mid) if serial else None
                if source_mid and parent:
                    raise MissionError("ITERATION_BUSY", "项目中还有其他待处理任务，请先完成后再续改该版本。")
                if parent:
                    data.update(after=parent, base_commit_sha="")
                    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
                    mission = replace(mission, status="queued", base_commit_sha="")
                    wf_run = replace(wf_run, status="queued", base_commit_sha="", snapshot_json=encoded,
                                     snapshot_sha256=hashlib.sha256(encoded.encode()).hexdigest())
                self._insert_mission_locked(mission)
                self._conn.execute(
                    """
                    INSERT INTO workflow_runs (
                        mission_id, format_version, snapshot_json, snapshot_sha256,
                        max_concurrency, status, gate_commands_json, gate_commands_sha256,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wf_run.mission_id,
                        int(wf_run.workflow_format_version),
                        wf_run.snapshot_json,
                        wf_run.snapshot_sha256,
                        int(wf_run.max_concurrency),
                        wf_run.status,
                        wf_run.gate_commands_json,
                        wf_run.gate_commands_sha256,
                        wf_run.created_at,
                        wf_run.updated_at,
                    ),
                )
                if inputs:
                    self._conn.execute("INSERT INTO workflow_inputs VALUES(?,?)",
                                       (mission.mission_id, json.dumps(inputs, ensure_ascii=False)))
                for node in initial_nodes:
                    self._insert_workflow_node_run_locked(node)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return wf_run

    def get_workflow_run(self, mission_id: str) -> WorkflowRunRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT w.*, m.target_branch AS mission_target_branch, m.base_commit_sha AS mission_base_commit_sha
                FROM workflow_runs w
                JOIN missions m ON m.mission_id = w.mission_id
                WHERE w.mission_id = ?
                """,
                (mission_id,),
            ).fetchone()
            return self._row_to_workflow_run(row) if row is not None else None

    def _insert_workflow_node_run_locked(self, node: WorkflowNodeRunRecord) -> None:
        self._conn.execute(
            """
            INSERT INTO workflow_node_runs (
                id, mission_id, node_id, kind, title, attempt_no,
                status, review_verdict, provider, native_model, reasoning_level,
                input_sources_json, output_text, output_json,
                error_code, error_message,
                worktree_path, candidate_branch, target_base_commit_sha, worktree_start_commit_sha,
                candidate_id, candidate_head_sha, parent_candidate_ids_json, conflict_info_json,
                started_at, ended_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node.id,
                node.mission_id,
                node.node_id,
                node.kind,
                node.title,
                int(node.attempt_no),
                node.status,
                node.review_verdict,
                node.provider,
                node.native_model,
                node.reasoning_level,
                node.input_sources_json,
                scrub_secret_text(node.output_text) if node.output_text else "",
                scrub_secret_text(node.output_json, max_len=200_000) if node.output_json else "{}",
                node.error_code,
                scrub_secret_text(node.error_message, max_len=4000) if node.error_message else None,
                node.worktree_path,
                node.candidate_branch,
                node.target_base_commit_sha,
                node.worktree_start_commit_sha,
                node.candidate_id,
                node.candidate_head_sha,
                node.parent_candidate_ids_json,
                node.conflict_info_json,
                node.started_at,
                node.ended_at,
            ),
        )

    def insert_workflow_node_run(self, node: WorkflowNodeRunRecord) -> WorkflowNodeRunRecord:
        """Persist a new attempt row for a DAG node (e.g., loopback retry or recovery attempt)."""
        with self._lock:
            self._begin_immediate()
            try:
                self._insert_workflow_node_run_locked(node)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return node

    def _check_rework_slot_locked(self, mission_id: str, kind: str) -> None:
        # Called inside the same BEGIN IMMEDIATE that inserts the ready attempt.
        run = self.get_workflow_run(mission_id)
        caps = json.loads(run.snapshot_json).get("rework_limits") or limits()
        book = ledger(self.list_workflow_node_runs(mission_id), caps, include_pending=True)
        if not available(book, kind):
            raise ReworkLimitReached(kind)

    def previous_review_timed_out(self, provider: str, model: str, current_id: str) -> bool:
        with self._lock:
            last = self._conn.execute(
                """SELECT error_code FROM workflow_node_runs WHERE kind='review' AND provider=?
                   AND native_model=? AND id<>? AND ended_at IS NOT NULL AND started_at IS NOT NULL
                   ORDER BY ended_at DESC, rowid DESC LIMIT 1""", (provider, model, current_id),
            ).fetchone()
            return bool(last and last["error_code"] == "REVIEW_TIMEOUT")

    def workflow_requirements(self, mission_id: str) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(
                "SELECT seq, node_id, attempt_no, request FROM workflow_requirements WHERE mission_id=? ORDER BY seq",
                (mission_id,),
            )]

    def queue_requirement(self, mid: str, node_id: str, generation: int, request: str) -> int:
        """Bind to a dispatch that has not yet started. Never edit an in-flight prompt."""
        with self._lock:
            self._begin_immediate()
            try:
                if not self._workflow_action_allowed_locked(mid, generation):
                    raise MissionError("STALE_MISSION_GENERATION", "任务已结束或已由其他实例接管。")
                row = self._conn.execute(
                    "SELECT attempt_no,status,candidate_id FROM workflow_node_runs WHERE mission_id=? AND node_id=? "
                    "ORDER BY attempt_no DESC LIMIT 1", (mid, node_id),
                ).fetchone()
                if not row or row["status"] not in ("pending", "ready", "running", "completed"):
                    raise MissionError("WORKFLOW_NOT_RUNNING", "该节点已暂停，请先处理暂停原因。")
                if self._conn.execute(
                    "SELECT 1 FROM workflow_merge_authorizations WHERE mission_id=? AND status IN "
                    "('authorized','executing_git','ref_landed','merged')", (mid,),
                ).fetchone():
                    raise MissionError("MERGE_STARTED", "已进入合并阶段，请在完成后继续许愿。")
                if sum(len(r["request"]) for r in self.workflow_requirements(mid)) + len(request) > 12000:
                    raise MissionError("INVALID_ARGS", "本任务追加要求过长，请在完成后继续许愿。")
                attempt = row["attempt_no"] + int(row["status"] in ("running", "completed") or bool(row["candidate_id"]))
                self._conn.execute(
                    "INSERT INTO workflow_requirements(mission_id,node_id,attempt_no,request) VALUES(?,?,?,?)",
                    (mid, node_id, attempt, request),
                )
                self._conn.execute("COMMIT")
                return attempt
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def schedule_requirement(self, mid: str, generation: int, rows: list[WorkflowNodeRunRecord]) -> bool:
        """Publish a new implementation and invalidate only its descendants in one transaction."""
        with self._lock:
            self._begin_immediate()
            try:
                if not self._workflow_action_allowed_locked(mid, generation):
                    self._conn.execute("ROLLBACK")
                    return False
                current = {r.node_id: r for r in self.list_latest_workflow_node_runs(mid)}
                for row in rows:
                    prev = current[row.node_id]
                    if (prev.attempt_no + 1 != row.attempt_no or prev.status == "running"
                            or (row is rows[0] and prev.status != "completed")):
                        self._conn.execute("ROLLBACK")
                        return False
                    self._insert_workflow_node_run_locked(row)
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_rework_dispatched(self, mission_id: str, node_id: str, attempt: int, generation: int) -> bool:
        """Mark the reserved attempt without reserializing or truncating its handoff."""
        with self._lock:
            self._begin_immediate()
            try:
                if not self._workflow_action_allowed_locked(mission_id, generation):
                    self._conn.execute("ROLLBACK")
                    return False
                result = self._conn.execute(
                    """UPDATE workflow_node_runs
                       SET input_sources_json=json_set(input_sources_json, '$[#-1].dispatched', 1)
                       WHERE mission_id=? AND node_id=? AND attempt_no=? AND status='running'
                         AND json_extract(input_sources_json, '$[#-1].dispatch_attempt')=attempt_no""",
                    (mission_id, node_id, attempt),
                )
                self._conn.execute("COMMIT")
                return result.rowcount == 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def complete_review_and_schedule_rework_atomic(
        self,
        mission_id: str,
        review_node_id: str,
        *,
        review_attempt_no: int,
        expected_statuses: Iterable[str],
        expected_generation: int,
        sibling_node_ids: Iterable[str],
        review_verdict: str | None,
        output_text: str,
        output_json: Any,
        ended_at: str,
        target_next_run: WorkflowNodeRunRecord,
        review_next_run: WorkflowNodeRunRecord,
        automatic: bool = False,
        invalidate_candidate: str | None = None,
    ) -> bool:
        """Atomically complete the current review attempt and enqueue next attempts for target + review."""
        statuses = tuple(str(s) for s in expected_statuses)
        siblings = tuple(sibling_node_ids)
        if not statuses:
            return False
        dumped_out = (
            output_json
            if isinstance(output_json, str)
            else json.dumps(output_json, separators=(",", ":"), ensure_ascii=False)
        )
        scrubbed_out_json = scrub_secret_text(dumped_out, max_len=200_000) if dumped_out else "{}"
        scrubbed_out_text = scrub_secret_text(output_text) if output_text else ""
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            self._begin_immediate()
            try:
                if not self._workflow_action_allowed_locked(mission_id, expected_generation):
                    self._conn.execute("ROLLBACK")
                    return False
                current = {
                    str(r["node_id"]): r
                    for r in self._conn.execute(
                        """SELECT node_id, attempt_no, status FROM workflow_node_runs
                           WHERE mission_id = ? ORDER BY attempt_no""",
                        (mission_id,),
                    )
                }
                target = current.get(target_next_run.node_id)
                review = current.get(review_node_id)
                if (
                    target is None or target["status"] != "completed"
                    or target["attempt_no"] != target_next_run.attempt_no - 1
                    or review is None or review["attempt_no"] != review_attempt_no
                    or any(node_id in current and current[node_id]["status"] != "pending" for node_id in siblings)
                ):
                    self._conn.execute("ROLLBACK")
                    return False
                cur = self._conn.execute(
                    f"""
                    UPDATE workflow_node_runs
                    SET status = 'completed',
                        review_verdict = ?,
                        output_text = ?,
                        output_json = ?,
                        error_code = NULL,
                        error_message = NULL,
                        ended_at = ?
                    WHERE mission_id = ? AND node_id = ? AND attempt_no = ? AND status IN ({placeholders})
                    """,
                    (
                        review_verdict,
                        scrubbed_out_text,
                        scrubbed_out_json,
                        ended_at,
                        mission_id,
                        review_node_id,
                        int(review_attempt_no),
                        *statuses,
                    ),
                )
                if cur.rowcount == 0:
                    self._conn.execute("ROLLBACK")
                    return False
                if automatic:
                    self._check_rework_slot_locked(mission_id, "review")
                if invalidate_candidate:
                    self._conn.execute(
                        """UPDATE workflow_candidate_gates SET status='invalidated', invalidation_reason=?
                           WHERE candidate_id=? AND status='valid'""",
                        ("L3_REVIEW_REWORK_REQUESTED", invalidate_candidate),
                    )
                    self._conn.execute(
                        """UPDATE workflow_candidate_reviews SET status='invalidated', invalidation_reason=?, updated_at=?
                           WHERE candidate_id=? AND status='valid'""",
                        ("L3_REVIEW_REWORK_REQUESTED", ended_at, invalidate_candidate),
                    )
                self._insert_workflow_node_run_locked(target_next_run)
                self._insert_workflow_node_run_locked(review_next_run)
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_workflow_node_runs(self, mission_id: str) -> list[WorkflowNodeRunRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM workflow_node_runs WHERE mission_id = ? ORDER BY attempt_no ASC, rowid ASC",
                (mission_id,),
            ).fetchall()
            return [self._row_to_workflow_node_run(r) for r in rows]

    def list_latest_workflow_node_runs(self, mission_id: str) -> list[WorkflowNodeRunRecord]:
        """Return only the highest `attempt_no` row for each `node_id` in the mission."""
        latest: dict[str, WorkflowNodeRunRecord] = {}
        for rec in self.list_workflow_node_runs(mission_id):
            prev = latest.get(rec.node_id)
            if prev is None or rec.attempt_no >= prev.attempt_no:
                latest[rec.node_id] = rec
        return list(latest.values())

    def get_workflow_node_run(
        self, mission_id: str, node_id: str, *, attempt_no: int = 1
    ) -> WorkflowNodeRunRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_node_runs WHERE mission_id = ? AND node_id = ? AND attempt_no = ?",
                (mission_id, node_id, int(attempt_no)),
            ).fetchone()
            return self._row_to_workflow_node_run(row) if row is not None else None

    def get_workflow_node_output_row(
        self, mission_id: str, node_id: str, *, attempt_no: int = 1
    ) -> sqlite3.Row | None:
        """Fetch the output and its metadata without materializing unrelated attempt payloads."""
        with self._lock:
            return self._conn.execute(
                """SELECT node_id, attempt_no, status, review_verdict, output_text
                   FROM workflow_node_runs WHERE mission_id = ? AND node_id = ? AND attempt_no = ?""",
                (mission_id, node_id, int(attempt_no)),
            ).fetchone()

    def _workflow_action_allowed_locked(self, mission_id: str, generation: int) -> bool:
        return self._conn.execute(
            """SELECT 1 FROM missions AS m JOIN workflow_runs AS w USING (mission_id)
               WHERE m.mission_id = ? AND m.owner_generation = ?
                 AND m.pause_reason != 'OWNER_TREE_EXIT_UNPROVEN'
                 AND w.status NOT IN ('completed', 'failed', 'cancelled')""",
            (mission_id, generation),
        ).fetchone() is not None

    def _is_current_checkpoint_locked(self, mission_id: str, node_id: str, attempt_no: int) -> bool:
        row = self._conn.execute(
            """SELECT attempt_no, status FROM workflow_node_runs
               WHERE mission_id = ? AND node_id = ? ORDER BY attempt_no DESC LIMIT 1""",
            (mission_id, node_id),
        ).fetchone()
        return row is not None and row["attempt_no"] == attempt_no and row["status"] == "awaiting_human"

    def update_workflow_node_run(
        self,
        mission_id: str,
        node_id: str,
        *,
        attempt_no: int = 1,
        only_if_statuses: Iterable[str] | None = None,
        checkpoint_generation: int | None = None,
        expected_generation: int | None = None,
        retry_node: WorkflowNodeRunRecord | None = None,
        **updates: Any,
    ) -> int:
        def _serialize_input_sources(raw_val: Any, *, max_json_chars: int = 200_000) -> str:
            parsed: Any = raw_val
            if isinstance(raw_val, str):
                try:
                    parsed = json.loads(raw_val)
                except Exception:
                    return json.dumps(
                        [{"source_node_id": "unknown", "title": "raw", "summary": scrub_secret_text(raw_val, max_len=2000)}],
                        ensure_ascii=False,
                    )
            if not isinstance(parsed, list):
                parsed = [parsed] if parsed is not None else []
            items: list[dict[str, Any]] = []
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                clean_entry: dict[str, Any] = {
                    "source_node_id": str(entry.get("source_node_id") or ""),
                    "title": scrub_secret_text(str(entry.get("title") or ""), max_len=240),
                    "kind": str(entry.get("kind") or ""),
                }
                if entry.get("review_verdict") is not None:
                    clean_entry["review_verdict"] = str(entry.get("review_verdict"))
                if entry.get("rework_round") is not None:
                    clean_entry["rework_round"] = int(entry["rework_round"])
                if entry.get("candidate_id"):
                    clean_entry["candidate_id"] = str(entry["candidate_id"])
                if entry.get("candidate_head_sha"):
                    clean_entry["candidate_head_sha"] = str(entry["candidate_head_sha"])
                if "planned_requirements" in entry:
                    clean_entry["planned_requirements"] = normalize_requirements(entry["planned_requirements"])
                raw_summary = str(entry.get("summary") or "")
                if raw_summary:
                    clean_entry["summary"] = scrub_secret_text(raw_summary, max_len=2000)
                if "output_text" in entry and entry["output_text"] is not None:
                    raw_out = scrub_secret_text(str(entry["output_text"]), max_len=max_json_chars)
                    clean_entry["output_char_count"] = int(entry.get("output_char_count") or len(raw_out))
                    clean_entry["output_text"] = raw_out
                    if entry.get("output_truncated"):
                        clean_entry["output_truncated"] = True
                elif "output_char_count" in entry:
                    clean_entry["output_char_count"] = int(entry["output_char_count"])
                items.append(clean_entry)

            dumped = json.dumps(items, separators=(",", ":"), ensure_ascii=False)
            if len(dumped) <= max_json_chars:
                return dumped

            # Progressively bound output_text per source so ALL upstream entries & verdicts stay valid JSON.
            n_items = max(1, len(items))
            base_items = [
                {k: v for k, v in it.items() if k != "output_text"}
                for it in items
            ]
            for it in base_items:
                if "output_char_count" not in it:
                    it["output_char_count"] = 0
                it["output_truncated"] = True
            base_overhead = len(json.dumps(base_items, separators=(",", ":"), ensure_ascii=False))
            per_text_budget = max(0, (max_json_chars - base_overhead - n_items * 64) // n_items)
            bounded_items: list[dict[str, Any]] = []
            for it in items:
                copy_it = dict(it)
                orig_out = str(copy_it.get("output_text") or "")
                copy_it["output_char_count"] = int(copy_it.get("output_char_count") or len(orig_out))
                if orig_out:
                    if per_text_budget >= 64 and len(orig_out) > per_text_budget:
                        copy_it["output_text"] = orig_out[:per_text_budget]
                        copy_it["output_truncated"] = True
                    elif per_text_budget < 64:
                        copy_it.pop("output_text", None)
                        copy_it["output_truncated"] = True
                bounded_items.append(copy_it)
            dumped = json.dumps(bounded_items, separators=(",", ":"), ensure_ascii=False)
            if len(dumped) <= max_json_chars:
                return dumped

            # Final fallback: strip output_text and bound summaries while preserving every source identity + verdict.
            for it in bounded_items:
                it.pop("output_text", None)
                if "summary" in it:
                    it["summary"] = str(it["summary"])[:160]
                it["output_truncated"] = True
            return json.dumps(bounded_items, separators=(",", ":"), ensure_ascii=False)

        def _serialize_output_json(raw_val: Any, *, max_json_chars: int = 200_000) -> str:
            parsed: Any = raw_val
            if isinstance(raw_val, str):
                try:
                    parsed = json.loads(raw_val)
                except Exception:
                    return json.dumps({"raw_preview": scrub_secret_text(raw_val, max_len=2000), "truncated": True}, ensure_ascii=False)
            scrubbed = json.loads(
                scrub_secret_text(json.dumps(parsed, separators=(",", ":"), ensure_ascii=False))
            )
            dumped = json.dumps(scrubbed, separators=(",", ":"), ensure_ascii=False)
            if len(dumped) <= max_json_chars:
                return dumped
            if isinstance(scrubbed, dict):
                compact = {
                    k: (scrub_secret_text(v, max_len=1000) if isinstance(v, str) else v)
                    for k, v in scrubbed.items()
                }
                compact["truncated"] = True
                compact_dumped = json.dumps(compact, separators=(",", ":"), ensure_ascii=False)
                if len(compact_dumped) <= max_json_chars:
                    return compact_dumped
                return json.dumps(
                    {"summary": scrub_secret_text(str(scrubbed.get("summary") or ""), max_len=1000), "truncated": True},
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
            return json.dumps({"summary": "output truncated", "truncated": True}, separators=(",", ":"), ensure_ascii=False)

        mapping = {
            "provider": lambda v: ("provider = ?", str(v)),
            "native_model": lambda v: ("native_model = ?", str(v)),
            "reasoning_level": lambda v: ("reasoning_level = ?", str(v)),
            "status": lambda v: ("status = ?", str(v)),
            "review_verdict": lambda v: ("review_verdict = ?", str(v) if v is not None else None),
            "input_sources_json": lambda v: (
                "input_sources_json = ?",
                _serialize_input_sources(v, max_json_chars=200_000),
            ),
            "output_text": lambda v: (
                "output_text = ?",
                scrub_secret_text(str(v)) if v else "",
            ),
            "output_json": lambda v: (
                "output_json = ?",
                _serialize_output_json(v, max_json_chars=200_000),
            ),
            "error_code": lambda v: ("error_code = ?", str(v) if v is not None else None),
            "error_message": lambda v: (
                "error_message = ?",
                scrub_secret_text(str(v), max_len=4000) if v is not None else None,
            ),
            "worktree_path": lambda v: ("worktree_path = ?", str(v) if v is not None else None),
            "candidate_branch": lambda v: ("candidate_branch = ?", str(v) if v is not None else None),
            "target_base_commit_sha": lambda v: (
                "target_base_commit_sha = ?",
                str(v) if v is not None else None,
            ),
            "worktree_start_commit_sha": lambda v: (
                "worktree_start_commit_sha = ?",
                str(v) if v is not None else None,
            ),
            "candidate_id": lambda v: ("candidate_id = ?", str(v) if v is not None else None),
            "candidate_head_sha": lambda v: ("candidate_head_sha = ?", str(v) if v is not None else None),
            "parent_candidate_ids_json": lambda v: (
                "parent_candidate_ids_json = ?",
                json.dumps(v, separators=(",", ":"), ensure_ascii=False)
                if not isinstance(v, str)
                else v,
            ),
            "conflict_info_json": lambda v: (
                "conflict_info_json = ?",
                json.dumps(v, separators=(",", ":"), ensure_ascii=False)
                if not isinstance(v, str)
                else v,
            ),
            "started_at": lambda v: ("started_at = ?", str(v) if v is not None else None),
            "ended_at": lambda v: ("ended_at = ?", str(v) if v is not None else None),
        }
        fields: list[str] = []
        vals: list[Any] = []
        for k, val in updates.items():
            if k in mapping:
                clause, param = mapping[k](val)
                fields.append(clause)
                vals.append(param)
        if not fields:
            return 0
        where = "mission_id = ? AND node_id = ? AND attempt_no = ?"
        vals.extend([mission_id, node_id, int(attempt_no)])
        if only_if_statuses is not None:
            allowed = [str(s) for s in only_if_statuses]
            placeholders = ", ".join("?" for _ in allowed)
            where += f" AND status IN ({placeholders})"
            vals.extend(allowed)

        with self._lock:
            self._begin_immediate()
            try:
                if expected_generation is not None and not self._workflow_action_allowed_locked(
                    mission_id, expected_generation
                ):
                    self._conn.execute("ROLLBACK")
                    return 0
                if checkpoint_generation is not None and (
                    not self._workflow_action_allowed_locked(mission_id, checkpoint_generation)
                    or not self._is_current_checkpoint_locked(mission_id, node_id, attempt_no)
                ):
                    self._conn.execute("ROLLBACK")
                    return 0
                cur = self._conn.execute(
                    f"UPDATE workflow_node_runs SET {', '.join(fields)} WHERE {where}",
                    vals,
                )
                # A crash must not leave a failed attempt without its scheduled retry.
                if retry_node is not None and cur.rowcount:
                    if (retry_node.mission_id, retry_node.node_id, retry_node.attempt_no) != (
                        mission_id, node_id, attempt_no + 1,
                    ):
                        raise ValueError("Retry must be the next attempt of the same workflow node.")
                    code = updates.get("error_code")
                    if code == "QUALITY_GATE_FAILED_SELF_HEALING":
                        self._check_rework_slot_locked(mission_id, "test")
                    elif code == "AUTO_GATE_NO_TESTS_SELF_HEALING":
                        self._check_rework_slot_locked(mission_id, "bootstrap")
                    elif code == "REVIEW_EVIDENCE_RETRY":
                        self._check_rework_slot_locked(mission_id, "review")
                    self._insert_workflow_node_run_locked(retry_node)
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def update_workflow_run_status(
        self,
        mission_id: str,
        status: str,
        pause_reason: str | None = None,
        *,
        only_if_non_terminal: bool = False,
        expected_generation: int | None = None,
        allow_owner_recovery: bool = False,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                if expected_generation is not None:
                    owner = self._conn.execute(
                        "SELECT owner_generation, pause_reason FROM missions WHERE mission_id = ?", (mission_id,)
                    ).fetchone()
                    if owner is None or owner["owner_generation"] != expected_generation or (
                        not allow_owner_recovery and owner["pause_reason"] == "OWNER_TREE_EXIT_UNPROVEN"
                    ):
                        self._conn.execute("ROLLBACK")
                        return 0
                guard = " AND status NOT IN ('completed', 'failed', 'cancelled')" if only_if_non_terminal else ""
                cur = self._conn.execute(
                    f"UPDATE workflow_runs SET status = ?, updated_at = ? WHERE mission_id = ?{guard}",
                    (str(status), now, mission_id),
                )
                if cur.rowcount == 0 and only_if_non_terminal:
                    self._conn.execute("COMMIT")
                    return 0
                if pause_reason is not None:
                    self._conn.execute(
                        f"UPDATE missions SET status = ?, pause_reason = ?, updated_at = ? WHERE mission_id = ?{guard}",
                        (str(status), str(pause_reason), now, mission_id),
                    )
                else:
                    self._conn.execute(
                        f"UPDATE missions SET status = ?, updated_at = ? WHERE mission_id = ?{guard}",
                        (str(status), now, mission_id),
                    )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def complete_workflow_run_if_all_nodes_completed(
        self,
        mission_id: str,
        expected_node_ids: Sequence[str],
        *, expected_generation: int | None = None,
    ) -> tuple[bool, list[str], int]:
        """Atomically verify EVERY graph node's latest attempt is `completed` and mark workflow `completed` (P0-1)."""
        node_ids = [str(nid) for nid in expected_node_ids]
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                if expected_generation is not None and not self._workflow_action_allowed_locked(
                    mission_id, expected_generation
                ):
                    self._conn.execute("ROLLBACK")
                    return False, [], 0
                rows = self._conn.execute(
                    """
                    SELECT r.node_id, r.status
                    FROM workflow_node_runs r
                    INNER JOIN (
                        SELECT node_id, MAX(attempt_no) AS max_attempt
                        FROM workflow_node_runs
                        WHERE mission_id = ?
                        GROUP BY node_id
                    ) latest
                      ON r.node_id = latest.node_id AND r.attempt_no = latest.max_attempt
                    WHERE r.mission_id = ?
                    """,
                    (mission_id, mission_id),
                ).fetchall()
                status_by_node = {str(r["node_id"]): str(r["status"]) for r in rows}
                incomplete = [nid for nid in node_ids if status_by_node.get(nid) != "completed"]
                if incomplete:
                    self._conn.execute("ROLLBACK")
                    return False, incomplete, 0
                cur = self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET status = 'completed', updated_at = ?
                    WHERE mission_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                    """,
                    (now, mission_id),
                )
                if cur.rowcount == 0:
                    self._conn.execute("ROLLBACK")
                    return True, [], 0
                self._conn.execute(
                    """
                    UPDATE missions
                    SET status = 'completed', pause_reason = '', updated_at = ?
                    WHERE mission_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                    """,
                    (now, mission_id),
                )
                self._conn.execute("COMMIT")
                return True, [], int(cur.rowcount)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def resume_quota_paused_node_atomic(
        self,
        mission_id: str,
        node_id: str,
        *,
        expected_generation: int,
        expected_attempt_no: int,
        quota_error_code: str,
        clear_cooldown: bool = False,
        observed_at_or_before: str | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Atomically fence owner_generation + node status, transition quota-paused node to `ready`,
        and optionally clear provider cooldown in the SAME SQLite transaction (P0-1 / P1-1 / P1-3).
        """
        now = observed_at_or_before or utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                m_row = self._conn.execute(
                    "SELECT owner_generation, pause_reason FROM missions WHERE mission_id = ?",
                    (mission_id,),
                ).fetchone()
                if m_row is None:
                    self._conn.execute("ROLLBACK")
                    return False, "MISSION_NOT_FOUND", {}
                if int(m_row["owner_generation"]) != int(expected_generation):
                    self._conn.execute("ROLLBACK")
                    return False, "STALE_MISSION_GENERATION", {"current_generation": int(m_row["owner_generation"])}
                if str(m_row["pause_reason"] or "") == "OWNER_TREE_EXIT_UNPROVEN":
                    self._conn.execute("ROLLBACK")
                    return False, "OWNER_TREE_EXIT_UNPROVEN", {}

                nr_row = self._conn.execute(
                    """
                    SELECT * FROM workflow_node_runs
                    WHERE mission_id = ? AND node_id = ?
                    ORDER BY attempt_no DESC
                    LIMIT 1
                    """,
                    (mission_id, node_id),
                ).fetchone()
                if nr_row is None:
                    self._conn.execute("ROLLBACK")
                    return False, "NODE_NOT_QUOTA_PAUSED", {"status": "missing", "error_code": ""}
                if (
                    str(nr_row["status"]) != "awaiting_human"
                    or str(nr_row["error_code"] or "") != str(quota_error_code)
                ):
                    self._conn.execute("ROLLBACK")
                    return (
                        False,
                        "NODE_NOT_QUOTA_PAUSED",
                        {"status": str(nr_row["status"]), "error_code": str(nr_row["error_code"] or "")},
                    )
                if int(nr_row["attempt_no"]) != int(expected_attempt_no):
                    self._conn.execute("ROLLBACK")
                    return False, "STALE_NODE_ATTEMPT", {"attempt_no": int(nr_row["attempt_no"])}

                try:
                    prev_ci = json.loads(nr_row["conflict_info_json"] or "{}")
                    if not isinstance(prev_ci, dict):
                        prev_ci = {}
                except Exception:
                    prev_ci = {}
                manual_resume_count = int(prev_ci.get("manual_resume_count") or 0) + 1
                next_ci = {
                    **prev_ci,
                    "manual_resume_count": manual_resume_count,
                    "auto_rate_limit_retries": 0,
                }
                cur = self._conn.execute(
                    """
                    UPDATE workflow_node_runs
                    SET status = 'ready',
                        error_code = NULL,
                        error_message = NULL,
                        conflict_info_json = ?,
                        started_at = NULL,
                        ended_at = NULL
                    WHERE mission_id = ? AND node_id = ? AND attempt_no = ? AND status = 'awaiting_human'
                    """,
                    (
                        json.dumps(next_ci, separators=(",", ":"), ensure_ascii=False),
                        mission_id,
                        node_id,
                        int(expected_attempt_no),
                    ),
                )
                if cur.rowcount == 0:
                    self._conn.execute("ROLLBACK")
                    return False, "NODE_NOT_QUOTA_PAUSED", {"status": "changed"}

                cleared_cd_rows = 0
                provider = str(nr_row["provider"] or "")
                if clear_cooldown and provider:
                    target_acct = str(prev_ci.get("account_id") or "").strip()
                    target_lim = str(prev_ci.get("limit_id") or "").strip()
                    raw_cd_ids = prev_ci.get("cooldown_snapshot_ids")
                    has_explicit_id_list = isinstance(raw_cd_ids, list)
                    cd_ids = (
                        [str(x).strip() for x in raw_cd_ids if str(x).strip()]
                        if has_explicit_id_list
                        else []
                    )
                    # P1-1: If an explicit empty snapshot ID list was recorded with unknown identity, preserve cooldowns!
                    if has_explicit_id_list and not cd_ids and not (target_acct and target_lim):
                        cleared_cd_rows = 0
                    else:
                        clauses = [
                            "provider = ?",
                            "cooldown_until_epoch_s IS NOT NULL",
                            "observed_at <= ?",
                        ]
                        cd_params: list[Any] = [provider, now]
                        if cd_ids:
                            placeholders = ", ".join("?" for _ in cd_ids)
                            clauses.append(f"id IN ({placeholders})")
                            cd_params.extend(cd_ids)
                            # NEVER treat empty account_id/limit_id as a wildcard across other accounts or limits!
                            if target_acct:
                                clauses.append("(account_id = '' OR account_id = ?)")
                                cd_params.append(target_acct)
                            else:
                                clauses.append("account_id = ''")
                            if target_lim:
                                clauses.append("(limit_id = '' OR limit_id = ?)")
                                cd_params.append(target_lim)
                            else:
                                clauses.append("limit_id = ''")
                        else:
                            # Strictly scope by recorded identity (never clear another account/limit's cooldown!)
                            if target_acct:
                                clauses.append("account_id = ?")
                                cd_params.append(target_acct)
                            else:
                                clauses.append("account_id = ''")
                            if target_lim:
                                clauses.append("limit_id = ?")
                                cd_params.append(target_lim)
                            else:
                                clauses.append("limit_id = ''")
                        cd_where = " AND ".join(clauses)
                        cd_cur = self._conn.execute(
                            f"""
                            UPDATE provider_quota_snapshots
                            SET cooldown_until_epoch_s = NULL
                            WHERE {cd_where}
                            """,
                            cd_params,
                        )
                        cleared_cd_rows = int(cd_cur.rowcount)

                self._conn.execute("COMMIT")
                return (
                    True,
                    "RESUMED",
                    {
                        "provider": provider,
                        "attempt_no": int(nr_row["attempt_no"]),
                        "manual_resume_count": manual_resume_count,
                        "cleared_cooldown_rows": cleared_cd_rows,
                    },
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def cancel_workflow_run_if_active(
        self,
        mission_id: str,
        *,
        pause_reason: str = "ABORTED_BY_USER",
        checkpoint: tuple[str, int, int] | None = None,
        expected_generation: int | None = None,
    ) -> tuple[str, int]:
        """Atomically cancel a non-terminal DAG workflow and converge unfinished nodes without clobbering terminal runs."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                if expected_generation is not None:
                    owner = self._conn.execute(
                        "SELECT owner_generation, pause_reason FROM missions WHERE mission_id = ?", (mission_id,)
                    ).fetchone()
                    if owner is None or owner["owner_generation"] != expected_generation:
                        self._conn.execute("ROLLBACK")
                        return ("stale_generation", 0)
                    if owner["pause_reason"] == "OWNER_TREE_EXIT_UNPROVEN":
                        self._conn.execute("ROLLBACK")
                        return ("owner_unconfirmed", 0)
                if checkpoint is not None:
                    node_id, attempt_no, generation = checkpoint
                    if (
                        not self._workflow_action_allowed_locked(mission_id, generation)
                        or not self._is_current_checkpoint_locked(mission_id, node_id, attempt_no)
                    ):
                        self._conn.execute("ROLLBACK")
                        return ("stale_checkpoint", 0)
                row = self._conn.execute(
                    "SELECT status FROM workflow_runs WHERE mission_id = ?",
                    (mission_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return ("missing", 0)
                cur_status = str(row["status"])
                if cur_status in ("completed", "failed"):
                    self._conn.execute("COMMIT")
                    return (cur_status, 0)
                node_cur = self._conn.execute(
                    """
                    UPDATE workflow_node_runs
                    SET status = 'cancelled',
                        error_code = 'CANCELLED',
                        error_message = '任务已停止',
                        ended_at = COALESCE(ended_at, ?)
                    WHERE mission_id = ?
                      AND status IN ('pending', 'ready', 'running', 'awaiting_approval', 'awaiting_human', 'paused_conflict', 'paused_unknown')
                    """,
                    (now, mission_id),
                )
                run_cur = self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET status = 'cancelled', updated_at = ?
                    WHERE mission_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                    """,
                    (now, mission_id),
                )
                self._conn.execute(
                    """
                    UPDATE missions
                    SET status = 'cancelled', pause_reason = ?, updated_at = ?
                    WHERE mission_id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                    """,
                    (str(pause_reason), now, mission_id),
                )
                self._conn.execute("COMMIT")
                return ("cancelled", max(int(run_cur.rowcount), int(node_cur.rowcount)))
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def update_workflow_run_gate_commands(
        self,
        mission_id: str,
        gate_commands_json: str,
        gate_commands_sha256: str,
    ) -> int:
        """Update frozen run-level gate commands (e.g., when configuring gates after empty setup) and invalidate stale receipts."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET gate_commands_json = ?, gate_commands_sha256 = ?, updated_at = ?
                    WHERE mission_id = ?
                    """,
                    (gate_commands_json, gate_commands_sha256, now, mission_id),
                )
                if cur.rowcount > 0:
                    self._conn.execute(
                        """
                        UPDATE workflow_candidates
                        SET gate_commands_json = ?, gate_commands_sha256 = ?, updated_at = ?
                        WHERE mission_id = ? AND status IN ('active', 'ready_to_merge')
                        """,
                        (gate_commands_json, gate_commands_sha256, now, mission_id),
                    )
                    self._conn.execute(
                        """
                        UPDATE workflow_candidate_gates
                        SET status = 'invalidated',
                            invalidation_reason = '门禁命令已更新'
                        WHERE mission_id = ? AND status = 'valid' AND gate_commands_sha256 != ?
                        """,
                        (mission_id, gate_commands_sha256),
                    )
                    self._conn.execute(
                        """
                        UPDATE workflow_candidate_reviews
                        SET status = 'invalidated',
                            invalidation_reason = '门禁命令已更新，需重新审阅',
                            updated_at = ?
                        WHERE mission_id = ? AND status = 'valid' AND gate_commands_sha256 != ?
                        """,
                        (now, mission_id, gate_commands_sha256),
                    )
                    self._conn.execute(
                        """
                        UPDATE workflow_merge_authorizations
                        SET status = 'revoked',
                            revoked_reason = '门禁命令已更新',
                            updated_at = ?
                        WHERE mission_id = ? AND status = 'authorized'
                        """,
                        (now, mission_id),
                    )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # ---- Phase 3C: Workflow Candidates, Gates, Reviews, & CAS Merge Authorizations ----

    def create_workflow_candidate(self, record: WorkflowCandidateRecord) -> WorkflowCandidateRecord:
        with self._lock:
            self._begin_immediate()
            try:
                record = self._insert_workflow_candidate_locked(record)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return record

    def _insert_workflow_candidate_locked(self, record: WorkflowCandidateRecord) -> WorkflowCandidateRecord:
        # A parallel writer may have registered the shared tests during Git inspection.
        if record.gate_commands_json == "[]":
            run = self.get_workflow_run(record.mission_id)
            if run and run.gate_commands_json != "[]":
                record = replace(record, gate_commands_json=run.gate_commands_json,
                                 gate_commands_sha256=run.gate_commands_sha256)
        self._conn.execute(
            """
            INSERT INTO workflow_candidates (
                candidate_id, mission_id, node_id, attempt_no, version_no, supersedes_candidate_id,
                branch_name, worktree_path, target_base_commit_sha, worktree_start_commit_sha,
                candidate_head_sha, diff_sha256, has_code_changes, files_changed_json,
                protected_paths_touched_json, is_high_risk, contributing_providers_json,
                parent_candidate_ids_json, plan_output_sha256, gate_commands_json,
                gate_commands_sha256, protected_auth_sha256, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.candidate_id,
                record.mission_id,
                record.node_id,
                int(record.attempt_no),
                int(record.version_no),
                record.supersedes_candidate_id,
                record.branch_name,
                record.worktree_path,
                record.target_base_commit_sha,
                record.worktree_start_commit_sha,
                record.candidate_head_sha,
                record.diff_sha256,
                int(bool(record.has_code_changes)),
                record.files_changed_json,
                record.protected_paths_touched_json,
                int(bool(record.is_high_risk)),
                record.contributing_providers_json,
                record.parent_candidate_ids_json,
                record.plan_output_sha256,
                record.gate_commands_json,
                record.gate_commands_sha256,
                record.protected_auth_sha256,
                record.status,
                record.created_at,
                record.updated_at,
            ),
        )

        return record

    def create_superseding_workflow_candidate(
        self,
        old_candidate_id: str,
        new_record: WorkflowCandidateRecord,
        *,
        invalidation_reason: str = "候选已 Rebase 到新版本",
    ) -> WorkflowCandidateRecord:
        """Atomically create a new immutable candidate version while marking the superseded version inactive."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    UPDATE workflow_candidates
                    SET status = 'superseded', updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    (now, old_candidate_id),
                )
                self._conn.execute(
                    """
                    UPDATE workflow_candidate_gates
                    SET status = 'invalidated', invalidation_reason = ?
                    WHERE candidate_id = ? AND status = 'valid'
                    """,
                    (invalidation_reason, old_candidate_id),
                )
                self._conn.execute(
                    """
                    UPDATE workflow_candidate_reviews
                    SET status = 'invalidated', invalidation_reason = ?, updated_at = ?
                    WHERE candidate_id = ? AND status = 'valid'
                    """,
                    (invalidation_reason, now, old_candidate_id),
                )
                self._conn.execute(
                    """
                    UPDATE workflow_merge_authorizations
                    SET status = 'revoked', revoked_reason = ?, updated_at = ?
                    WHERE candidate_id = ? AND status = 'authorized'
                    """,
                    (invalidation_reason, now, old_candidate_id),
                )
                new_record = self._insert_workflow_candidate_locked(new_record)
                self._conn.execute(
                    """
                    UPDATE workflow_node_runs
                    SET candidate_id = ?, candidate_head_sha = ?,
                        target_base_commit_sha = ?, worktree_start_commit_sha = ?,
                        worktree_path = ?, candidate_branch = ?
                    WHERE mission_id = ? AND node_id = ? AND attempt_no = ?
                    """,
                    (
                        new_record.candidate_id,
                        new_record.candidate_head_sha,
                        new_record.target_base_commit_sha,
                        new_record.worktree_start_commit_sha,
                        new_record.worktree_path,
                        new_record.branch_name,
                        new_record.mission_id,
                        new_record.node_id,
                        int(new_record.attempt_no),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return new_record

    def get_workflow_candidate(self, candidate_id: str) -> WorkflowCandidateRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            return self._row_to_workflow_candidate(row) if row is not None else None

    def list_workflow_candidates(self, mission_id: str) -> list[WorkflowCandidateRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workflow_candidates
                WHERE mission_id = ?
                ORDER BY created_at ASC, version_no ASC
                """,
                (mission_id,),
            ).fetchall()
            return [self._row_to_workflow_candidate(r) for r in rows]

    def update_workflow_candidate(self, candidate_id: str, **updates: Any) -> int:
        mapping = {
            "status": lambda v: ("status = ?", str(v)),
            "worktree_path": lambda v: ("worktree_path = ?", str(v)),
            "protected_auth_sha256": lambda v: ("protected_auth_sha256 = ?", str(v)),
            "gate_commands_json": lambda v: ("gate_commands_json = ?", str(v)),
            "gate_commands_sha256": lambda v: ("gate_commands_sha256 = ?", str(v)),
            "protected_paths_touched_json": lambda v: ("protected_paths_touched_json = ?", str(v)),
            "is_high_risk": lambda v: ("is_high_risk = ?", int(bool(v))),
        }
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [utc_now_iso()]
        for k, val in updates.items():
            if k in mapping:
                clause, param = mapping[k](val)
                fields.append(clause)
                vals.append(param)
        if len(fields) == 1:
            return 0
        vals.append(candidate_id)
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    f"UPDATE workflow_candidates SET {', '.join(fields)} WHERE candidate_id = ?",
                    vals,
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def add_workflow_candidate_gate(self, record: WorkflowCandidateGateRecord) -> WorkflowCandidateGateRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO workflow_candidate_gates (
                        gate_evidence_id, mission_id, candidate_id, gate_id, gate_index,
                        argv_json, argv_sha256, gate_commands_sha256, candidate_head_sha,
                        passed, exit_code, sandbox_backend, sandbox_enforced,
                        network_policy, network_isolated, worktree_clean_after,
                        status, invalidation_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.gate_evidence_id,
                        record.mission_id,
                        record.candidate_id,
                        record.gate_id,
                        int(record.gate_index),
                        record.argv_json,
                        record.argv_sha256,
                        record.gate_commands_sha256,
                        record.candidate_head_sha,
                        int(bool(record.passed)),
                        int(record.exit_code),
                        record.sandbox_backend,
                        int(bool(record.sandbox_enforced)),
                        record.network_policy,
                        int(bool(record.network_isolated)),
                        int(bool(record.worktree_clean_after)),
                        record.status,
                        record.invalidation_reason,
                        record.created_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return record

    def list_workflow_candidate_gates(self, candidate_id: str) -> list[WorkflowCandidateGateRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workflow_candidate_gates
                WHERE candidate_id = ?
                ORDER BY created_at ASC, gate_index ASC
                """,
                (candidate_id,),
            ).fetchall()
            return [self._row_to_workflow_candidate_gate(r) for r in rows]

    def list_mission_workflow_candidate_gates(self, mission_id: str) -> list[WorkflowCandidateGateRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workflow_candidate_gates
                WHERE mission_id = ?
                ORDER BY created_at ASC, gate_index ASC
                """,
                (mission_id,),
            ).fetchall()
            return [self._row_to_workflow_candidate_gate(r) for r in rows]

    def summarize_candidate_gate_timing(self, mission_id: str) -> dict[str, Any]:
        """Count distinct L2 executions referenced by this mission, including invalidated history."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS record_count, COUNT(duration_s) AS timed_count,
                       SUM(duration_s) AS duration_s FROM (
                    SELECT g.gate_id, MAX(CASE WHEN q.duration_s > 0 THEN q.duration_s END) AS duration_s
                    FROM workflow_candidates c
                    JOIN workflow_candidate_gates g ON g.candidate_id = c.candidate_id
                        AND g.mission_id = c.mission_id
                    LEFT JOIN quality_gates q ON q.gate_id = g.gate_id
                        AND q.task_id = 'wfc_' || c.candidate_id
                        AND q.commit_sha = g.candidate_head_sha AND q.commit_sha = c.candidate_head_sha
                    WHERE c.mission_id = ?
                    GROUP BY g.gate_id
                )
                """,
                (mission_id,),
            ).fetchone()
            return dict(row)

    def record_web_check(self, candidate: WorkflowCandidateRecord, gates_sha: str, report: dict) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO workflow_web_checks(candidate_id,head_sha,gates_sha,report_json)
                   VALUES(?,?,?,?)""",
                (candidate.candidate_id, candidate.candidate_head_sha, gates_sha, json.dumps(report, ensure_ascii=False)),
            )

    def mission_web_checks(self, mission_id: str) -> dict[tuple[str, str, str], dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT w.candidate_id, w.head_sha, w.gates_sha, w.report_json FROM workflow_web_checks w
                   JOIN workflow_candidates c ON c.candidate_id = w.candidate_id WHERE c.mission_id = ?""",
                (mission_id,),
            ).fetchall()
        return {(row["candidate_id"], row["head_sha"], row["gates_sha"]): json.loads(row["report_json"]) for row in rows}

    def web_check(self, candidate: WorkflowCandidateRecord, gates_sha: str | None = None) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT gates_sha, report_json FROM workflow_web_checks WHERE candidate_id=? AND head_sha=?",
                (candidate.candidate_id, candidate.candidate_head_sha),
            ).fetchone()
        if row and (gates_sha is None or row["gates_sha"] == gates_sha):
            return json.loads(row["report_json"])
        return {}

    def invalidate_workflow_candidate_gates(self, candidate_id: str, *, reason: str) -> int:
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_candidate_gates
                    SET status = 'invalidated', invalidation_reason = ?
                    WHERE candidate_id = ? AND status = 'valid'
                    """,
                    (reason, candidate_id),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def add_workflow_candidate_review(self, record: WorkflowCandidateReviewRecord) -> WorkflowCandidateReviewRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO workflow_candidate_reviews (
                        evidence_id, mission_id, candidate_id, receipt_id, task_id,
                        binding_snapshot_sha256, target_base_commit_sha, candidate_head_sha,
                        target_branch, target_head_sha_at_review, diff_sha256,
                        gate_commands_sha256, gate_receipt_ids_sha256,
                        reviewer_provider, reviewer_model, reviewer_spec_json,
                        verdict, full_diff_reviewed, status, invalidation_reason,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.evidence_id,
                        record.mission_id,
                        record.candidate_id,
                        record.receipt_id,
                        record.task_id,
                        record.binding_snapshot_sha256,
                        record.target_base_commit_sha,
                        record.candidate_head_sha,
                        record.target_branch,
                        record.target_head_sha_at_review,
                        record.diff_sha256,
                        record.gate_commands_sha256,
                        record.gate_receipt_ids_sha256,
                        record.reviewer_provider,
                        record.reviewer_model,
                        record.reviewer_spec_json,
                        record.verdict,
                        int(bool(record.full_diff_reviewed)),
                        record.status,
                        record.invalidation_reason,
                        record.created_at,
                        record.updated_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return record

    def list_workflow_candidate_reviews(self, candidate_id: str) -> list[WorkflowCandidateReviewRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workflow_candidate_reviews
                WHERE candidate_id = ?
                ORDER BY created_at ASC
                """,
                (candidate_id,),
            ).fetchall()
            return [self._row_to_workflow_candidate_review(r) for r in rows]

    def list_mission_workflow_candidate_reviews(self, mission_id: str) -> list[WorkflowCandidateReviewRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workflow_candidate_reviews
                WHERE mission_id = ?
                ORDER BY created_at ASC
                """,
                (mission_id,),
            ).fetchall()
            return [self._row_to_workflow_candidate_review(r) for r in rows]

    def get_workflow_candidate_review_by_receipt(self, receipt_id: str) -> WorkflowCandidateReviewRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_candidate_reviews WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            return self._row_to_workflow_candidate_review(row) if row is not None else None

    def invalidate_workflow_candidate_reviews(
        self,
        candidate_id: str,
        *,
        reason: str,
        except_target_head_sha: str | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                if except_target_head_sha is not None:
                    cur = self._conn.execute(
                        """
                        UPDATE workflow_candidate_reviews
                        SET status = 'invalidated', invalidation_reason = ?, updated_at = ?
                        WHERE candidate_id = ? AND status = 'valid' AND target_head_sha_at_review != ?
                        """,
                        (reason, now, candidate_id, except_target_head_sha),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        UPDATE workflow_candidate_reviews
                        SET status = 'invalidated', invalidation_reason = ?, updated_at = ?
                        WHERE candidate_id = ? AND status = 'valid'
                        """,
                        (reason, now, candidate_id),
                    )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def create_workflow_merge_authorization(
        self, record: WorkflowMergeAuthorizationRecord
    ) -> WorkflowMergeAuthorizationRecord:
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    INSERT INTO workflow_merge_authorizations (
                        approval_id, mission_id, candidate_id, owner_generation, receipt_id,
                        binding_snapshot_sha256, target_base_commit_sha, candidate_ref,
                        reviewed_candidate_sha, target_ref, old_target_sha, diff_sha256,
                        gate_receipt_ids_sha256, expected_merge_commit_oid, status,
                        cas_failed_explicitly, worktree_sync_status, merged_commit_sha,
                        revoked_reason, policy_id, policy_version_sha256, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.approval_id,
                        record.mission_id,
                        record.candidate_id,
                        int(record.owner_generation),
                        record.receipt_id,
                        record.binding_snapshot_sha256,
                        record.target_base_commit_sha,
                        record.candidate_ref,
                        record.reviewed_candidate_sha,
                        record.target_ref,
                        record.old_target_sha,
                        record.diff_sha256,
                        record.gate_receipt_ids_sha256,
                        record.expected_merge_commit_oid,
                        record.status,
                        int(bool(record.cas_failed_explicitly)),
                        record.worktree_sync_status,
                        record.merged_commit_sha,
                        record.revoked_reason,
                        record.policy_id,
                        record.policy_version_sha256,
                        record.created_at,
                        record.updated_at,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return record

    def get_workflow_merge_authorization(self, approval_id: str) -> WorkflowMergeAuthorizationRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_merge_authorizations WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            return self._row_to_workflow_merge_authorization(row) if row is not None else None

    def list_workflow_merge_authorizations(
        self, mission_id: str, *, candidate_id: str | None = None
    ) -> list[WorkflowMergeAuthorizationRecord]:
        with self._lock:
            if candidate_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM workflow_merge_authorizations
                    WHERE mission_id = ? AND candidate_id = ?
                    ORDER BY created_at ASC
                    """,
                    (mission_id, candidate_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM workflow_merge_authorizations
                    WHERE mission_id = ?
                    ORDER BY created_at ASC
                    """,
                    (mission_id,),
                ).fetchall()
            return [self._row_to_workflow_merge_authorization(r) for r in rows]

    def transition_workflow_merge_authorization(
        self,
        approval_id: str,
        *,
        only_if_statuses: Iterable[str] | None = None,
        require_policy_id: str | None = None,
        require_policy_version_sha256: str | None = None,
        require_owner_generation: int | None = None,
        validate_current_evidence: Callable[[WorkflowMergeAuthorizationRecord], bool] | None = None,
        now_iso: str | None = None,
        **updates: Any,
    ) -> int:
        mapping = {
            "status": lambda v: ("status = ?", str(v)),
            "expected_merge_commit_oid": lambda v: ("expected_merge_commit_oid = ?", str(v)),
            "cas_failed_explicitly": lambda v: ("cas_failed_explicitly = ?", int(bool(v))),
            "worktree_sync_status": lambda v: ("worktree_sync_status = ?", str(v)),
            "merged_commit_sha": lambda v: ("merged_commit_sha = ?", str(v) if v is not None else None),
            "revoked_reason": lambda v: ("revoked_reason = ?", str(v)),
        }
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [None]
        for k, val in updates.items():
            if k in mapping:
                clause, param = mapping[k](val)
                fields.append(clause)
                vals.append(param)
        if len(fields) == 1:
            return 0
        where = "approval_id = ?"
        vals.append(approval_id)
        if only_if_statuses is not None:
            allowed = [str(s) for s in only_if_statuses]
            placeholders = ", ".join("?" for _ in allowed)
            where += f" AND status IN ({placeholders})"
            vals.extend(allowed)
        enforce_policy = require_policy_id is not None or require_policy_version_sha256 is not None
        if enforce_policy:
            where += " AND policy_id = ? AND policy_version_sha256 = ?"
            vals.extend([str(require_policy_id or ""), str(require_policy_version_sha256 or "")])
        with self._lock:
            self._begin_immediate()
            try:
                eff_now = now_iso or utc_now_iso()
                vals[0] = eff_now
                enters_git = updates.get("status") == "executing_git"
                auth_row = None
                if enforce_policy or enters_git:
                    auth_row = self._conn.execute(
                        "SELECT * FROM workflow_merge_authorizations WHERE approval_id = ?",
                        (approval_id,),
                    ).fetchone()
                    if auth_row is None:
                        self._conn.execute("ROLLBACK")
                        return 0
                if enters_git and (auth_row["policy_id"] or auth_row["policy_version_sha256"]):
                    if not enforce_policy or validate_current_evidence is None or auth_row["status"] != "authorized":
                        self._conn.execute("ROLLBACK")
                        return 0
                if enters_git and validate_current_evidence is not None:
                    # Validation only reads from this store: same connection, RLock and
                    # write transaction as the transition, so no receipt can change between them.
                    if auth_row is None or not validate_current_evidence(self._row_to_workflow_merge_authorization(auth_row)):
                        self._conn.execute("ROLLBACK")
                        return 0
                if enforce_policy:
                    if not require_policy_id or not require_policy_version_sha256:
                        self._conn.execute("ROLLBACK")
                        return 0
                    if (
                        str(auth_row["policy_id"] or "") != require_policy_id
                        or str(auth_row["policy_version_sha256"] or "") != require_policy_version_sha256
                    ):
                        self._conn.execute("ROLLBACK")
                        return 0
                    m_row = self._conn.execute(
                        "SELECT owner_generation, status, target_branch, repo_common_dir FROM missions WHERE mission_id = ?",
                        (auth_row["mission_id"],),
                    ).fetchone()
                    if m_row is None or str(m_row["status"] or "") in ("cancelled", "failed"):
                        self._conn.execute("ROLLBACK")
                        return 0
                    live_gen = int(m_row["owner_generation"])
                    if live_gen != int(auth_row["owner_generation"]):
                        self._conn.execute("ROLLBACK")
                        return 0
                    if require_owner_generation is not None and live_gen != int(require_owner_generation):
                        self._conn.execute("ROLLBACK")
                        return 0
                    workflow = self._conn.execute(
                        "SELECT snapshot_json,gate_commands_sha256,status FROM workflow_runs WHERE mission_id=?", (auth_row["mission_id"],)
                    ).fetchone()
                    frozen = json.loads(workflow["snapshot_json"]) if workflow is not None else {}
                    if (frozen.get("project_policy_id") != require_policy_id
                            or frozen.get("project_policy_version_sha256") != require_policy_version_sha256
                            or frozen.get("project_policy_auto_merge_local") is not True):
                        self._conn.execute("ROLLBACK")
                        return 0
                    if enters_git and str(workflow["status"]) in ("cancelled", "failed", "completed"):
                        self._conn.execute("ROLLBACK")
                        return 0
                    eff_now = now_iso or utc_now_iso()
                    vals[0] = eff_now
                    repo_sha = hashlib.sha256(str(m_row["repo_common_dir"]).encode("utf-8")).hexdigest()
                    if not self._verify_project_policy_in_txn(
                        policy_id=require_policy_id,
                        policy_version_sha256=require_policy_version_sha256,
                        now_iso=eff_now,
                        expected_repo_common_dir_sha256=repo_sha,
                        expected_target_branch=str(m_row["target_branch"] or ""),
                        require_auto_merge_local=True,
                        expected_gate_commands_sha256=workflow["gate_commands_sha256"],
                    ):
                        self._conn.execute("ROLLBACK")
                        return 0
                cur = self._conn.execute(
                    f"UPDATE workflow_merge_authorizations SET {', '.join(fields)} WHERE {where}",
                    vals,
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def revoke_active_workflow_merge_authorizations(self, candidate_id: str, *, reason: str) -> int:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    """
                    UPDATE workflow_merge_authorizations
                    SET status = 'revoked', revoked_reason = ?, updated_at = ?
                    WHERE candidate_id = ? AND status = 'authorized'
                    """,
                    (reason, now, candidate_id),
                )
                self._conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mark_workflow_candidate_merged(
        self,
        candidate_id: str,
        approval_id: str,
        *,
        merged_commit_sha: str,
        worktree_sync_status: str,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                self._conn.execute(
                    """
                    UPDATE workflow_merge_authorizations
                    SET status = 'merged',
                        merged_commit_sha = ?,
                        worktree_sync_status = ?,
                        updated_at = ?
                    WHERE approval_id = ?
                    """,
                    (merged_commit_sha, worktree_sync_status, now, approval_id),
                )
                self._conn.execute(
                    """
                    UPDATE workflow_candidates
                    SET status = 'merged', updated_at = ?
                    WHERE candidate_id = ?
                    """,
                    (now, candidate_id),
                )
                # Finalize the choice in the same transaction, including recovered merges.
                self._conn.execute("""
                    UPDATE workflow_candidates SET status='superseded', updated_at=?
                    WHERE status IN ('active','ready_to_merge') AND mission_id=(
                        SELECT w.mission_id FROM workflow_runs w JOIN workflow_candidates c USING(mission_id)
                        WHERE c.candidate_id=? AND json_extract(w.snapshot_json,'$.workflow.delivery_mode')='competition'
                    )
                """, (now, candidate_id))
                self._complete_merged_review_locked(approval_id)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def reconcile_merged_reviews(self, mission_id: str | None = None) -> int:
        """Backfill manual merges saved before the final review also closed the workflow."""
        with self._lock, self._conn:
            self._begin_immediate()
            rows = self._conn.execute(
                """SELECT a.approval_id FROM workflow_merge_authorizations a
                   JOIN workflow_runs w USING (mission_id)
                   WHERE a.status = 'merged' AND w.status = 'failed'
                     AND (? IS NULL OR a.mission_id = ?)""", (mission_id, mission_id),
            ).fetchall()
            return sum(self._complete_merged_review_locked(r["approval_id"]) for r in rows)

    def _complete_merged_review_locked(self, approval_id: str) -> bool:
        # Only the approved review actually used for the landed commit can supersede a failed review.
        row = self._conn.execute(
            """SELECT a.mission_id, a.candidate_id, a.reviewed_candidate_sha, a.receipt_id,
                      a.updated_at AS merged_at, a.merged_commit_sha, w.status AS run_status, w.snapshot_json,
                      r.reviewer_provider, r.reviewer_model, r.reviewer_spec_json, r.created_at AS reviewed_at
               FROM workflow_merge_authorizations a
               JOIN workflow_candidates c USING (mission_id, candidate_id)
               JOIN workflow_candidate_reviews r USING (mission_id, candidate_id, receipt_id)
               JOIN workflow_runs w USING (mission_id)
               JOIN missions m USING (mission_id)
               WHERE a.approval_id = ? AND a.status = 'merged' AND a.merged_commit_sha <> ''
                 AND a.owner_generation = m.owner_generation AND c.status = 'merged'
                 AND c.candidate_head_sha = a.reviewed_candidate_sha
                 AND r.candidate_head_sha = a.reviewed_candidate_sha AND r.binding_snapshot_sha256 = a.binding_snapshot_sha256
                 AND r.status = 'valid' AND r.verdict = 'approved' AND r.full_diff_reviewed = 1
                 AND m.status = w.status AND (
                     (m.status = 'failed' AND m.pause_reason = 'WORKFLOW_NODE_FAILED')
                     OR (m.status = 'paused_for_human' AND m.pause_reason IN ('REVIEW_TIMEOUT','REVIEW_UNVERIFIED'))
                 )""",
            (approval_id,),
        ).fetchone()
        if row is None:
            return False
        mid = row["mission_id"]
        latest = self.list_latest_workflow_node_runs(mid)
        unfinished = [n for n in latest if n.status != "completed"]
        if len(unfinished) != 1:
            return False
        node = unfinished[0]
        if row["run_status"] == "paused_for_human":
            if node.status != "awaiting_human" or node.error_code not in ("REVIEW_TIMEOUT", "REVIEW_UNVERIFIED"):
                return False
        elif node.status != "failed":
            return False
        if (node.kind != "review" or node.candidate_id != row["candidate_id"]
                or node.candidate_head_sha != row["reviewed_candidate_sha"]
                or not node.ended_at or node.ended_at > row["reviewed_at"]):
            return False
        try:
            graph = json.loads(row["snapshot_json"])["workflow"]
            specs = {n["node_id"]: n for n in graph["nodes"]}
            if (set(specs) != {n.node_id for n in latest}
                    or specs[node.node_id].get("review_target") != "candidate_diff"
                    or any(e["source_node_id"] == node.node_id for e in graph["edges"])):
                return False
            reasoning = json.loads(row["reviewer_spec_json"]).get("reasoning_level") or ""
        except (KeyError, ValueError, TypeError, AttributeError):
            return False

        # Keep the original error visible in history and attribute the retry to the actual reviewer.
        result = {"receipt_id": row["receipt_id"], "candidate_id": node.candidate_id,
                  "reviewed_head_sha": node.candidate_head_sha, "approved": True, "full_diff_reviewed": True,
                  "merged_commit_sha": row["merged_commit_sha"], "verdict": "REVIEW_PASS"}
        self._insert_workflow_node_run_locked(WorkflowNodeRunRecord(
            id=f"wnr_{uuid.uuid4().hex[:12]}", mission_id=mid, node_id=node.node_id, kind=node.kind,
            title=node.title, attempt_no=node.attempt_no + 1, status="completed", review_verdict="approved",
            provider=row["reviewer_provider"], native_model=row["reviewer_model"], reasoning_level=reasoning,
            target_base_commit_sha=node.target_base_commit_sha, candidate_id=node.candidate_id,
            candidate_head_sha=node.candidate_head_sha, input_sources_json=node.input_sources_json,
            ended_at=row["reviewed_at"], output_text="手动复审通过，已合并。", output_json=json.dumps(result),
        ))
        self._conn.execute("UPDATE workflow_runs SET status='completed', updated_at=? WHERE mission_id=?",
                           (row["merged_at"], mid))
        self._conn.execute("UPDATE missions SET status='completed', pause_reason='', updated_at=? WHERE mission_id=?",
                           (row["merged_at"], mid))
        return True

    @staticmethod
    def _row_to_workflow_run(r: sqlite3.Row) -> WorkflowRunRecord:
        return WorkflowRunRecord(
            mission_id=r["mission_id"],
            workflow_format_version=int(r["format_version"]),
            snapshot_json=r["snapshot_json"],
            snapshot_sha256=r["snapshot_sha256"],
            max_concurrency=int(r["max_concurrency"]),
            status=r["status"],
            target_branch=str(r["mission_target_branch"] or ""),
            base_commit_sha=str(r["mission_base_commit_sha"] or ""),
            gate_commands_json=str(r["gate_commands_json"] or "[]"),
            gate_commands_sha256=str(r["gate_commands_sha256"] or ""),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_workflow_node_run(r: sqlite3.Row) -> WorkflowNodeRunRecord:
        return WorkflowNodeRunRecord(
            id=r["id"],
            mission_id=r["mission_id"],
            node_id=r["node_id"],
            kind=r["kind"],
            title=r["title"],
            attempt_no=int(r["attempt_no"]),
            status=r["status"],
            review_verdict=r["review_verdict"],
            provider=r["provider"],
            native_model=r["native_model"],
            reasoning_level=r["reasoning_level"],
            input_sources_json=r["input_sources_json"],
            output_text=r["output_text"],
            output_json=r["output_json"],
            error_code=r["error_code"],
            error_message=r["error_message"],
            worktree_path=r["worktree_path"],
            candidate_branch=r["candidate_branch"],
            target_base_commit_sha=r["target_base_commit_sha"],
            worktree_start_commit_sha=r["worktree_start_commit_sha"],
            candidate_id=r["candidate_id"],
            candidate_head_sha=r["candidate_head_sha"],
            parent_candidate_ids_json=str(r["parent_candidate_ids_json"] or "[]"),
            conflict_info_json=str(r["conflict_info_json"] or "{}"),
            started_at=r["started_at"],
            ended_at=r["ended_at"],
        )

    @staticmethod
    def _row_to_workflow_candidate(r: sqlite3.Row) -> WorkflowCandidateRecord:
        return WorkflowCandidateRecord(
            candidate_id=r["candidate_id"],
            mission_id=r["mission_id"],
            node_id=r["node_id"],
            attempt_no=int(r["attempt_no"]),
            version_no=int(r["version_no"]),
            supersedes_candidate_id=r["supersedes_candidate_id"],
            branch_name=r["branch_name"],
            worktree_path=r["worktree_path"],
            target_base_commit_sha=r["target_base_commit_sha"],
            worktree_start_commit_sha=r["worktree_start_commit_sha"],
            candidate_head_sha=r["candidate_head_sha"],
            diff_sha256=r["diff_sha256"],
            has_code_changes=bool(r["has_code_changes"]),
            files_changed_json=str(r["files_changed_json"] or "[]"),
            protected_paths_touched_json=str(r["protected_paths_touched_json"] or "[]"),
            is_high_risk=bool(r["is_high_risk"]),
            contributing_providers_json=str(r["contributing_providers_json"] or "[]"),
            parent_candidate_ids_json=str(r["parent_candidate_ids_json"] or "[]"),
            plan_output_sha256=str(r["plan_output_sha256"] or ""),
            gate_commands_json=str(r["gate_commands_json"] or "[]"),
            gate_commands_sha256=str(r["gate_commands_sha256"] or ""),
            protected_auth_sha256=str(r["protected_auth_sha256"] or ""),
            status=r["status"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_workflow_candidate_gate(r: sqlite3.Row) -> WorkflowCandidateGateRecord:
        return WorkflowCandidateGateRecord(
            gate_evidence_id=r["gate_evidence_id"],
            mission_id=r["mission_id"],
            candidate_id=r["candidate_id"],
            gate_id=r["gate_id"],
            gate_index=int(r["gate_index"]),
            argv_json=str(r["argv_json"] or "[]"),
            argv_sha256=str(r["argv_sha256"] or ""),
            gate_commands_sha256=r["gate_commands_sha256"],
            candidate_head_sha=r["candidate_head_sha"],
            passed=bool(r["passed"]),
            exit_code=int(r["exit_code"]),
            sandbox_backend=r["sandbox_backend"],
            sandbox_enforced=bool(r["sandbox_enforced"]),
            network_policy=r["network_policy"],
            network_isolated=bool(r["network_isolated"]),
            worktree_clean_after=bool(r["worktree_clean_after"]),
            status=r["status"],
            invalidation_reason=str(r["invalidation_reason"] or ""),
            created_at=r["created_at"],
        )

    @staticmethod
    def _row_to_workflow_candidate_review(r: sqlite3.Row) -> WorkflowCandidateReviewRecord:
        return WorkflowCandidateReviewRecord(
            evidence_id=r["evidence_id"],
            mission_id=r["mission_id"],
            candidate_id=r["candidate_id"],
            receipt_id=r["receipt_id"],
            task_id=r["task_id"],
            binding_snapshot_sha256=r["binding_snapshot_sha256"],
            target_base_commit_sha=r["target_base_commit_sha"],
            candidate_head_sha=r["candidate_head_sha"],
            target_branch=r["target_branch"],
            target_head_sha_at_review=r["target_head_sha_at_review"],
            diff_sha256=r["diff_sha256"],
            gate_commands_sha256=r["gate_commands_sha256"],
            gate_receipt_ids_sha256=r["gate_receipt_ids_sha256"],
            reviewer_provider=r["reviewer_provider"],
            reviewer_model=r["reviewer_model"],
            reviewer_spec_json=r["reviewer_spec_json"],
            verdict=r["verdict"],
            full_diff_reviewed=bool(r["full_diff_reviewed"]),
            status=r["status"],
            invalidation_reason=str(r["invalidation_reason"] or ""),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_workflow_merge_authorization(r: sqlite3.Row) -> WorkflowMergeAuthorizationRecord:
        return WorkflowMergeAuthorizationRecord(
            approval_id=r["approval_id"],
            mission_id=r["mission_id"],
            candidate_id=r["candidate_id"],
            owner_generation=int(r["owner_generation"]),
            receipt_id=r["receipt_id"],
            binding_snapshot_sha256=r["binding_snapshot_sha256"],
            target_base_commit_sha=r["target_base_commit_sha"],
            candidate_ref=r["candidate_ref"],
            reviewed_candidate_sha=r["reviewed_candidate_sha"],
            target_ref=r["target_ref"],
            old_target_sha=r["old_target_sha"],
            diff_sha256=r["diff_sha256"],
            gate_receipt_ids_sha256=r["gate_receipt_ids_sha256"],
            expected_merge_commit_oid=str(r["expected_merge_commit_oid"] or ""),
            status=r["status"],
            cas_failed_explicitly=bool(r["cas_failed_explicitly"]),
            worktree_sync_status=str(r["worktree_sync_status"] or "pending"),
            merged_commit_sha=r["merged_commit_sha"],
            revoked_reason=str(r["revoked_reason"] or ""),
            policy_id=r["policy_id"] if "policy_id" in r.keys() else None,
            policy_version_sha256=r["policy_version_sha256"] if "policy_version_sha256" in r.keys() else None,
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    # ---- Phase 4B Telemetry & Provider Quota Snapshots ----

    def upsert_node_telemetry(self, rec: NodeTelemetryRecord) -> NodeTelemetryRecord:
        """Persist per-call telemetry idempotently (deduplicating on `(provider, native_session_id, native_turn_id)`)."""
        with self._lock:
            self._begin_immediate()
            try:
                existing_id: str | None = None
                if rec.native_session_id and rec.native_turn_id:
                    row = self._conn.execute(
                        """
                        SELECT id FROM node_telemetry
                        WHERE mission_id = ?
                          AND scope_kind = ?
                          AND node_id = ?
                          AND candidate_id = ?
                          AND attempt_no = ?
                          AND provider = ?
                          AND native_session_id = ?
                          AND native_turn_id = ?
                        """,
                        (
                            rec.mission_id,
                            rec.scope_kind,
                            rec.node_id,
                            rec.candidate_id,
                            int(rec.attempt_no),
                            rec.provider,
                            rec.native_session_id,
                            rec.native_turn_id,
                        ),
                    ).fetchone()
                    if row is not None:
                        existing_id = str(row["id"])

                if existing_id is not None:
                    self._conn.execute(
                        """
                        UPDATE node_telemetry SET
                            duration_s = ?,
                            usage_observation = ?,
                            input_tokens = ?,
                            cached_input_tokens = ?,
                            cache_write_tokens = ?,
                            output_tokens = ?,
                            reasoning_tokens = ?,
                            total_tokens = ?,
                            context_window = ?,
                            estimation_basis = ?,
                            rate_limited = ?,
                            error_category = ?,
                            human_intervention_reason = ?
                        WHERE id = ?
                        """,
                        (
                            float(rec.duration_s),
                            rec.usage_observation,
                            rec.input_tokens,
                            rec.cached_input_tokens,
                            rec.cache_write_tokens,
                            rec.output_tokens,
                            rec.reasoning_tokens,
                            rec.total_tokens,
                            rec.context_window,
                            scrub_secret_text(rec.estimation_basis),
                            1 if rec.rate_limited else 0,
                            scrub_secret_text(rec.error_category),
                            scrub_secret_text(rec.human_intervention_reason),
                            existing_id,
                        ),
                    )
                    out_row = self._conn.execute("SELECT * FROM node_telemetry WHERE id = ?", (existing_id,)).fetchone()
                else:
                    self._conn.execute(
                        """
                        INSERT INTO node_telemetry (
                            id, mission_id, owner_generation, scope_kind, node_id, candidate_id, attempt_no,
                            provider, native_model, reasoning_level, native_session_id, native_turn_id,
                            duration_s, usage_observation, input_tokens, cached_input_tokens, cache_write_tokens,
                            output_tokens, reasoning_tokens, total_tokens, context_window, estimation_basis,
                            rate_limited, error_category, human_intervention_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rec.id,
                            rec.mission_id,
                            int(rec.owner_generation),
                            rec.scope_kind,
                            rec.node_id,
                            rec.candidate_id,
                            int(rec.attempt_no),
                            rec.provider,
                            rec.native_model,
                            rec.reasoning_level,
                            rec.native_session_id,
                            rec.native_turn_id,
                            float(rec.duration_s),
                            rec.usage_observation,
                            rec.input_tokens,
                            rec.cached_input_tokens,
                            rec.cache_write_tokens,
                            rec.output_tokens,
                            rec.reasoning_tokens,
                            rec.total_tokens,
                            rec.context_window,
                            scrub_secret_text(rec.estimation_basis),
                            1 if rec.rate_limited else 0,
                            scrub_secret_text(rec.error_category),
                            scrub_secret_text(rec.human_intervention_reason),
                            rec.created_at,
                        ),
                    )
                    out_row = self._conn.execute("SELECT * FROM node_telemetry WHERE id = ?", (rec.id,)).fetchone()
                self._conn.execute("COMMIT")
                assert out_row is not None
                return self._row_to_node_telemetry(out_row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_node_telemetry(self, mission_id: str, *, limit: int = 500) -> list[NodeTelemetryRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM node_telemetry
                WHERE mission_id = ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (mission_id, int(limit)),
            ).fetchall()
            return [self._row_to_node_telemetry(r) for r in rows]

    def project_bill(self, mission: MissionRecord) -> dict[str, Any]:
        """Aggregate all recorded attempts, including retries and standalone reviews.

        Follow the selected task's parents only for lineage. Other branches and
        standalone planning calls belong to the project, not to that chain.
        """
        with self._lock:
            rows = self._conn.execute("""
                WITH RECURSIVE lineage(mid) AS (
                    SELECT :mid
                    UNION
                    SELECT m.mission_id FROM lineage l JOIN workflow_runs w ON w.mission_id=l.mid
                    JOIN missions m ON m.mission_id=CASE WHEN json_valid(w.snapshot_json)
                        THEN json_extract(w.snapshot_json,'$.parent_mission_id') END
                    WHERE m.repo_common_dir=:common AND m.target_branch=:branch AND m.status!='planner_scope'
                )
                SELECT m.mission_id, m.status='planner_scope' AS planning,
                       m.mission_id IN (SELECT mid FROM lineage) AS related, t.provider,
                       count(t.id) AS calls, count(CASE WHEN t.duration_s>0 THEN 1 END) AS timed,
                       sum(CASE WHEN t.duration_s>0 THEN t.duration_s ELSE 0 END) AS duration_s,
                       sum(CASE WHEN t.usage_observation='observed' THEN t.total_tokens END) AS measured_tokens,
                       sum(CASE WHEN t.usage_observation='estimated' THEN t.total_tokens END) AS estimated_tokens
                FROM missions m LEFT JOIN node_telemetry t ON t.mission_id=m.mission_id
                WHERE m.repo_common_dir=:common
                GROUP BY m.mission_id,t.provider,t.usage_observation,t.total_tokens IS NULL
                ORDER BY m.mission_id,t.provider
            """, {"mid": mission.mission_id, "common": mission.repo_common_dir,
                  "branch": mission.target_branch}).fetchall()

        def totals():
            return dict(calls=0, timed=0, duration_s=0.0, measured=0, estimated=0,
                        measured_tokens=None, estimated_tokens=None)

        def add(bucket, row):
            for key in ("calls", "timed", "duration_s"):
                bucket[key] += row[key]
            for kind in ("measured", "estimated"):
                key = kind + "_tokens"
                if row[key] is not None:
                    bucket[key] = (bucket[key] or 0) + row[key]
                    bucket[kind] += row["calls"]

        current, lineage, project = totals(), totals(), totals()
        providers = {}
        tasks, covered, parents = set(), set(), set()
        planning_calls = 0
        for row in rows:
            mid = row["mission_id"]
            add(project, row)
            if row["calls"]:
                add(providers.setdefault(row["provider"], totals()), row)
            if row["planning"]:
                planning_calls += row["calls"]
                continue
            tasks.add(mid)
            if row["calls"]:
                covered.add(mid)
            if mid == mission.mission_id:
                add(current, row)
            if row["related"]:
                parents.add(mid)
                add(lineage, row)
        return {
            "mission_id": mission.mission_id, "current": current,
            "lineage": dict(lineage, tasks=len(parents), covered=len(covered & parents)),
            "project": dict(project, tasks=len(tasks), covered=len(covered)),
            "providers": [dict(t, provider=p) for p, t in sorted(providers.items())],
            "planning_calls": planning_calls,
        }

    def summarize_mission_telemetry(self, mission_id: str) -> dict[str, Any]:
        """Honesty-first aggregation of mission telemetry (never treats UNKNOWN as 0)."""
        rows = self.list_node_telemetry(mission_id, limit=2000)
        total_calls = len(rows)
        observed_calls = 0
        estimated_calls = 0
        unknown_calls = 0
        rate_limited_calls = 0
        total_duration_s = 0.0
        obs_in = 0
        obs_cached = 0
        obs_out = 0
        obs_reasoning = 0
        obs_total = 0
        has_obs_in = False
        has_obs_cached = False
        has_obs_out = False
        has_obs_reasoning = False
        has_obs_total = False
        by_provider: dict[str, dict[str, Any]] = {}

        for r in rows:
            total_duration_s += float(r.duration_s or 0.0)
            if r.rate_limited:
                rate_limited_calls += 1
            if r.usage_observation == ObservationKind.OBSERVED.value:
                observed_calls += 1
            elif r.usage_observation == ObservationKind.ESTIMATED.value:
                estimated_calls += 1
            else:
                unknown_calls += 1

            if r.input_tokens is not None:
                obs_in += int(r.input_tokens)
                has_obs_in = True
            if r.cached_input_tokens is not None:
                obs_cached += int(r.cached_input_tokens)
                has_obs_cached = True
            if r.output_tokens is not None:
                obs_out += int(r.output_tokens)
                has_obs_out = True
            if r.reasoning_tokens is not None:
                obs_reasoning += int(r.reasoning_tokens)
                has_obs_reasoning = True
            if r.total_tokens is not None:
                obs_total += int(r.total_tokens)
                has_obs_total = True

            prov = r.provider or "unknown"
            bucket = by_provider.setdefault(
                prov,
                {
                    "provider": prov,
                    "call_count": 0,
                    "observed_call_count": 0,
                    "timed_call_count": 0,
                    "unknown_call_count": 0,
                    "rate_limited_count": 0,
                    "total_duration_s": 0.0,
                    "observed_total_tokens": None,
                },
            )
            bucket["call_count"] += 1
            if r.duration_s > 0:  # Untimed RPC failures also persist as 0.
                bucket["timed_call_count"] += 1
            bucket["total_duration_s"] = round(float(bucket["total_duration_s"]) + float(r.duration_s or 0.0), 3)
            if r.usage_observation == ObservationKind.OBSERVED.value:
                bucket["observed_call_count"] += 1
            elif r.usage_observation == ObservationKind.UNKNOWN.value:
                bucket["unknown_call_count"] += 1
            if r.rate_limited:
                bucket["rate_limited_count"] += 1
            if r.total_tokens is not None:
                bucket["observed_total_tokens"] = int(bucket["observed_total_tokens"] or 0) + int(r.total_tokens)

        if total_calls == 0:
            overall_obs = ObservationKind.UNKNOWN.value
        elif unknown_calls == 0 and estimated_calls == 0:
            overall_obs = ObservationKind.OBSERVED.value
        elif observed_calls > 0:
            overall_obs = "partial"
        elif estimated_calls > 0:
            overall_obs = ObservationKind.ESTIMATED.value
        else:
            overall_obs = ObservationKind.UNKNOWN.value

        return {
            "mission_id": mission_id,
            "observation": overall_obs,
            "total_calls": total_calls,
            "observed_calls": observed_calls,
            "estimated_calls": estimated_calls,
            "unknown_calls": unknown_calls,
            "rate_limited_calls": rate_limited_calls,
            "total_duration_s": round(total_duration_s, 3),
            "observed_input_tokens": obs_in if has_obs_in else None,
            "observed_cached_input_tokens": obs_cached if has_obs_cached else None,
            "observed_output_tokens": obs_out if has_obs_out else None,
            "observed_reasoning_tokens": obs_reasoning if has_obs_reasoning else None,
            "observed_total_tokens": obs_total if has_obs_total else None,
            "by_provider": list(by_provider.values()),
        }

    def record_provider_quota_snapshot(self, rec: ProviderQuotaSnapshotRecord) -> ProviderQuotaSnapshotRecord:
        with self._lock:
            self._begin_immediate()
            try:
                allowed_int: int | None = None
                if rec.ordinary_usage_allowed is True:
                    allowed_int = 1
                elif rec.ordinary_usage_allowed is False:
                    allowed_int = 0
                self._conn.execute(
                    """
                    INSERT INTO provider_quota_snapshots (
                        id, provider, account_id, limit_id, plan_type,
                        primary_used_percent, primary_window_mins, primary_resets_at,
                        secondary_used_percent, secondary_window_mins, secondary_resets_at,
                        ordinary_usage_allowed, rate_limit_reached_type, cooldown_until_epoch_s,
                        observation, raw_sanitized_json, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.id,
                        rec.provider,
                        scrub_secret_text(rec.account_id),
                        rec.limit_id,
                        rec.plan_type,
                        rec.primary_used_percent,
                        rec.primary_window_mins,
                        rec.primary_resets_at,
                        rec.secondary_used_percent,
                        rec.secondary_window_mins,
                        rec.secondary_resets_at,
                        allowed_int,
                        rec.rate_limit_reached_type,
                        rec.cooldown_until_epoch_s,
                        rec.observation,
                        scrub_secret_text(rec.raw_sanitized_json),
                        rec.observed_at,
                    ),
                )
                self._conn.execute("COMMIT")
                return rec
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_latest_provider_quota_snapshots(self) -> list[ProviderQuotaSnapshotRecord]:
        """Return the latest observed quota snapshot per `(provider, limit_id)`."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM provider_quota_snapshots
                ORDER BY observed_at DESC, rowid DESC
                LIMIT 200
                """
            ).fetchall()
            seen: set[tuple[str, str]] = set()
            latest: list[ProviderQuotaSnapshotRecord] = []
            for r in rows:
                key = (str(r["provider"]), str(r["limit_id"]))
                if key in seen:
                    continue
                seen.add(key)
                latest.append(self._row_to_provider_quota_snapshot(r))
            return latest

    def list_provider_quota_snapshots(
        self,
        provider: str | None = None,
        *,
        limit: int = 50,
    ) -> list[ProviderQuotaSnapshotRecord]:
        with self._lock:
            if provider is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM provider_quota_snapshots
                    WHERE provider = ?
                    ORDER BY observed_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (provider, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM provider_quota_snapshots
                    ORDER BY observed_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [self._row_to_provider_quota_snapshot(r) for r in rows]

    def list_active_provider_cooldown_ids(
        self,
        provider: str,
        *,
        account_id: str | None = None,
        limit_id: str | None = None,
    ) -> tuple[list[str], float | None]:
        """Return `(snapshot_ids, max_cooldown_until)` for currently uncleared cooldown rows of `provider`."""
        clauses = ["provider = ?", "cooldown_until_epoch_s IS NOT NULL"]
        params: list[Any] = [provider]
        if account_id:
            clauses.append("(account_id = '' OR account_id = ?)")
            params.append(str(account_id))
        if limit_id:
            clauses.append("(limit_id = '' OR limit_id = ?)")
            params.append(str(limit_id))
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, cooldown_until_epoch_s
                FROM provider_quota_snapshots
                WHERE {where_sql}
                ORDER BY rowid ASC
                """,
                params,
            ).fetchall()
        ids = [str(r["id"]) for r in rows]
        max_cd = max((float(r["cooldown_until_epoch_s"]) for r in rows if r["cooldown_until_epoch_s"] is not None), default=None)
        return ids, max_cd

    def clear_provider_cooldown(
        self,
        provider: str,
        *,
        snapshot_ids: Sequence[str] | None = None,
        observed_at_or_before: str | None = None,
        max_cooldown_until: float | None = None,
        account_id: str | None = None,
        limit_id: str | None = None,
    ) -> int:
        """Clear persisted cooldown timestamps scoped to the covered refresh window/rows (never wipes newer concurrent cooldowns)."""
        if snapshot_ids is not None and len(snapshot_ids) == 0:
            return 0
        clauses = ["provider = ?", "cooldown_until_epoch_s IS NOT NULL"]
        params: list[Any] = [provider]
        if snapshot_ids is not None:
            placeholders = ", ".join("?" for _ in snapshot_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(str(sid) for sid in snapshot_ids)
        if observed_at_or_before is not None:
            clauses.append("observed_at <= ?")
            params.append(str(observed_at_or_before))
        if max_cooldown_until is not None:
            clauses.append("cooldown_until_epoch_s <= ?")
            params.append(float(max_cooldown_until))
        if account_id is not None and account_id != "":
            clauses.append("(account_id = '' OR account_id = ?)")
            params.append(str(account_id))
        if limit_id is not None and limit_id != "":
            clauses.append("(limit_id = '' OR limit_id = ?)")
            params.append(str(limit_id))
        where_sql = " AND ".join(clauses)
        with self._lock:
            self._begin_immediate()
            try:
                cur = self._conn.execute(
                    f"""
                    UPDATE provider_quota_snapshots
                    SET cooldown_until_epoch_s = NULL
                    WHERE {where_sql}
                    """,
                    params,
                )
                self._conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # ---- Phase 4B.2 Transactional Budget Reservations ----

    def run_in_immediate_transaction(self, fn: Any) -> Any:
        """Execute `fn(conn)` atomically inside a locked SQLite `BEGIN IMMEDIATE` transaction."""
        with self._lock:
            self._begin_immediate()
            try:
                result = fn(self._conn)
                self._conn.execute("COMMIT")
                return result
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_budget_reservation(self, reservation_id: str) -> BudgetReservationRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM budget_reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            return self._row_to_budget_reservation(row) if row is not None else None

    def list_budget_reservations(
        self,
        mission_id: str,
        *,
        statuses: Iterable[str] | None = None,
    ) -> list[BudgetReservationRecord]:
        with self._lock:
            if statuses is not None:
                st_list = [str(s) for s in statuses]
                if not st_list:
                    return []
                placeholders = ", ".join("?" for _ in st_list)
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM budget_reservations
                    WHERE mission_id = ? AND status IN ({placeholders})
                    ORDER BY created_at ASC, reservation_id ASC
                    """,
                    [mission_id, *st_list],
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM budget_reservations
                    WHERE mission_id = ?
                    ORDER BY created_at ASC, reservation_id ASC
                    """,
                    (mission_id,),
                ).fetchall()
            return [self._row_to_budget_reservation(r) for r in rows]

    def get_project_calls_used(self, mission_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT project_calls_dispatched FROM workflow_runs WHERE mission_id=?", (mission_id,)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def consume_project_dispatch(
        self, mission_id: str, generation: int, reservation_id: str | None = None,
    ) -> tuple[bool, str]:
        """Charge the frozen policy at send, and dispatch its optional budget lease in the same transaction."""
        from nice.core.project_policy import compute_repo_common_dir_sha256, is_policy_currently_valid

        def consume(conn):
            row = conn.execute("""SELECT m.owner_generation, m.repo_common_dir, m.target_branch,
                w.snapshot_json, w.gate_commands_sha256, w.project_calls_dispatched
                FROM workflow_runs w JOIN missions m USING(mission_id) WHERE w.mission_id=?""", (mission_id,)).fetchone()
            if row is None or row["owner_generation"] != generation:
                return False, "STALE_MISSION_GENERATION"
            snap = json.loads(row["snapshot_json"])
            policy_row = conn.execute("SELECT * FROM project_policies WHERE policy_id=?", (snap.get("project_policy_id"),)).fetchone()
            policy = self._row_to_project_policy(policy_row) if policy_row is not None else None
            now = utc_now_iso()
            ok, reason = is_policy_currently_valid(
                policy, now_iso=now,
                expected_policy_version_sha256=str(snap.get("project_policy_version_sha256") or ""),
                expected_repo_common_dir_sha256=compute_repo_common_dir_sha256(row["repo_common_dir"], is_common_dir=True),
                expected_target_branch=row["target_branch"], expected_gate_commands_sha256=row["gate_commands_sha256"],
            )
            if not ok:
                return False, reason
            if policy.max_calls_per_mission != snap.get("project_policy_max_calls"):
                return False, "POLICY_BINDING_MISMATCH"
            if row["project_calls_dispatched"] >= policy.max_calls_per_mission:
                return False, "POLICY_CALL_BUDGET_EXHAUSTED"
            if reservation_id is not None:
                updated = conn.execute("""UPDATE budget_reservations SET status='dispatched', updated_at=?
                    WHERE reservation_id=? AND mission_id=? AND owner_generation=? AND status='reserved'""",
                    (now, reservation_id, mission_id, generation))
                if updated.rowcount != 1:
                    return False, "BUDGET_DISPATCH_REJECTED"
            conn.execute("UPDATE workflow_runs SET project_calls_dispatched=project_calls_dispatched+1 WHERE mission_id=?", (mission_id,))
            return True, "OK"
        return self.run_in_immediate_transaction(consume)

    def _load_fenced_reservation_in_txn(
        self, reservation_id: str, expected_generation: int,
    ) -> tuple[sqlite3.Row | None, str]:
        """Read under the caller's write transaction; only the caller commits or rolls back."""
        row = self._conn.execute(
            "SELECT mission_id, owner_generation, status FROM budget_reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return None, "RESERVATION_NOT_FOUND"
        mission = self._conn.execute(
            "SELECT owner_generation FROM missions WHERE mission_id = ?",
            (row["mission_id"],),
        ).fetchone()
        if (
            mission is None
            or int(mission["owner_generation"]) != int(expected_generation)
            or int(row["owner_generation"]) != int(expected_generation)
        ):
            return None, "STALE_MISSION_GENERATION"
        return row, ""

    def mark_budget_reservation_dispatched(
        self,
        reservation_id: str,
        *,
        expected_generation: int,
    ) -> tuple[bool, str]:
        """Atomically advance a reservation `reserved -> dispatched` fenced by `missions.owner_generation`."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                row, error = self._load_fenced_reservation_in_txn(reservation_id, expected_generation)
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return False, error
                if str(row["status"]) != "reserved":
                    self._conn.execute("ROLLBACK")
                    return False, f"INVALID_STATE:{row['status']}"
                cur = self._conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'dispatched', updated_at = ?
                    WHERE reservation_id = ? AND owner_generation = ? AND status = 'reserved'
                    """,
                    (now, reservation_id, int(expected_generation)),
                )
                self._conn.execute("COMMIT")
                return (cur.rowcount > 0), ("OK" if cur.rowcount > 0 else "CONCURRENT_STATE_CHANGE")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def settle_budget_reservation(
        self,
        reservation_id: str,
        *,
        expected_generation: int,
    ) -> tuple[bool, str]:
        """Atomically settle a `reserved` or `dispatched` reservation fenced by `missions.owner_generation`."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                row, error = self._load_fenced_reservation_in_txn(reservation_id, expected_generation)
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return False, error
                if str(row["status"]) == "settled":
                    self._conn.execute("COMMIT")
                    return True, "ALREADY_SETTLED"
                if str(row["status"]) not in ("reserved", "dispatched"):
                    self._conn.execute("ROLLBACK")
                    return False, f"INVALID_STATE:{row['status']}"
                cur = self._conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'settled', updated_at = ?
                    WHERE reservation_id = ? AND owner_generation = ? AND status IN ('reserved', 'dispatched')
                    """,
                    (now, reservation_id, int(expected_generation)),
                )
                self._conn.execute("COMMIT")
                return (cur.rowcount > 0), ("OK" if cur.rowcount > 0 else "CONCURRENT_STATE_CHANGE")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def refund_budget_reservation_if_undispatched(
        self,
        reservation_id: str,
        *,
        expected_generation: int,
    ) -> tuple[bool, str]:
        """Refund a reservation ONLY if it is still `reserved` (never refunds `dispatched` or `settled`)."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                row, error = self._load_fenced_reservation_in_txn(reservation_id, expected_generation)
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return False, error
                if str(row["status"]) != "reserved":
                    self._conn.execute("ROLLBACK")
                    return False, f"NOT_UNDISPATCHED:{row['status']}"
                cur = self._conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'refunded', updated_at = ?
                    WHERE reservation_id = ? AND owner_generation = ? AND status = 'reserved'
                    """,
                    (now, reservation_id, int(expected_generation)),
                )
                self._conn.execute("COMMIT")
                return (cur.rowcount > 0), ("OK" if cur.rowcount > 0 else "CONCURRENT_STATE_CHANGE")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def reconcile_stale_budget_reservations(
        self,
        mission_id: str,
        *,
        active_generation: int,
    ) -> dict[str, int]:
        """Crash recovery: refund prior-generation `reserved` slots; conservatively settle `dispatched` slots."""
        now = utc_now_iso()
        with self._lock:
            self._begin_immediate()
            try:
                m_row = self._conn.execute(
                    "SELECT owner_generation FROM missions WHERE mission_id = ?",
                    (mission_id,),
                ).fetchone()
                if m_row is None or int(m_row["owner_generation"]) != int(active_generation):
                    self._conn.execute("ROLLBACK")
                    return {"refunded_count": 0, "settled_dispatched_count": 0}
                cur_ref = self._conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'refunded', updated_at = ?
                    WHERE mission_id = ? AND owner_generation < ? AND status = 'reserved'
                    """,
                    (now, mission_id, int(active_generation)),
                )
                cur_set = self._conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'settled', updated_at = ?
                    WHERE mission_id = ? AND owner_generation < ? AND status = 'dispatched'
                    """,
                    (now, mission_id, int(active_generation)),
                )
                self._conn.execute("COMMIT")
                return {
                    "refunded_count": int(cur_ref.rowcount),
                    "settled_dispatched_count": int(cur_set.rowcount),
                }
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def summarize_mission_budget(self, mission_id: str) -> dict[str, Any]:
        """Read-only summary of transactional budget reservations for a mission."""
        rows = self.list_budget_reservations(mission_id)
        counts = {"reserved": 0, "dispatched": 0, "settled": 0, "refunded": 0}
        by_provider: dict[str, dict[str, int]] = {}
        for r in rows:
            st = r.status if r.status in counts else "settled"
            counts[st] += 1
            prov = r.provider or "unknown"
            bucket = by_provider.setdefault(
                prov,
                {"reserved": 0, "dispatched": 0, "settled": 0, "refunded": 0, "effective_used": 0},
            )
            bucket[st] += 1
            if st in ("reserved", "dispatched", "settled"):
                bucket["effective_used"] += 1
        effective_used = counts["reserved"] + counts["dispatched"] + counts["settled"]
        return {
            "mission_id": mission_id,
            "reserved_calls": counts["reserved"],
            "dispatched_calls": counts["dispatched"],
            "settled_calls": counts["settled"],
            "refunded_calls": counts["refunded"],
            "effective_used_calls": effective_used,
            "by_provider": by_provider,
        }

    @staticmethod
    def _row_to_budget_reservation(r: sqlite3.Row) -> BudgetReservationRecord:
        return BudgetReservationRecord(
            reservation_id=r["reservation_id"],
            mission_id=r["mission_id"],
            owner_generation=int(r["owner_generation"]),
            scope_kind=r["scope_kind"],
            scope_key=r["scope_key"],
            node_id=str(r["node_id"] or ""),
            candidate_id=str(r["candidate_id"] or ""),
            attempt_no=int(r["attempt_no"]),
            provider=str(r["provider"] or ""),
            native_model=str(r["native_model"] or ""),
            status=str(r["status"] or "reserved"),
            estimated_tokens=int(r["estimated_tokens"]) if r["estimated_tokens"] is not None else None,
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    @staticmethod
    def _row_to_node_telemetry(r: sqlite3.Row) -> NodeTelemetryRecord:
        return NodeTelemetryRecord(
            id=r["id"],
            mission_id=r["mission_id"],
            owner_generation=int(r["owner_generation"]),
            scope_kind=r["scope_kind"],
            node_id=str(r["node_id"] or ""),
            candidate_id=str(r["candidate_id"] or ""),
            attempt_no=int(r["attempt_no"]),
            provider=str(r["provider"] or ""),
            native_model=str(r["native_model"] or ""),
            reasoning_level=str(r["reasoning_level"] or ""),
            native_session_id=str(r["native_session_id"] or ""),
            native_turn_id=str(r["native_turn_id"] or ""),
            duration_s=float(r["duration_s"] or 0.0),
            usage_observation=str(r["usage_observation"] or ObservationKind.UNKNOWN.value),
            input_tokens=int(r["input_tokens"]) if r["input_tokens"] is not None else None,
            cached_input_tokens=int(r["cached_input_tokens"]) if r["cached_input_tokens"] is not None else None,
            cache_write_tokens=int(r["cache_write_tokens"]) if r["cache_write_tokens"] is not None else None,
            output_tokens=int(r["output_tokens"]) if r["output_tokens"] is not None else None,
            reasoning_tokens=int(r["reasoning_tokens"]) if r["reasoning_tokens"] is not None else None,
            total_tokens=int(r["total_tokens"]) if r["total_tokens"] is not None else None,
            context_window=int(r["context_window"]) if r["context_window"] is not None else None,
            estimation_basis=str(r["estimation_basis"] or ""),
            rate_limited=bool(r["rate_limited"]),
            error_category=str(r["error_category"] or ""),
            human_intervention_reason=str(r["human_intervention_reason"] or ""),
            created_at=r["created_at"],
        )

    @staticmethod
    def _row_to_provider_quota_snapshot(r: sqlite3.Row) -> ProviderQuotaSnapshotRecord:
        raw_allowed = r["ordinary_usage_allowed"]
        allowed: bool | None = None if raw_allowed is None else bool(int(raw_allowed))
        return ProviderQuotaSnapshotRecord(
            id=r["id"],
            provider=r["provider"],
            account_id=str(r["account_id"] or ""),
            limit_id=str(r["limit_id"] or ""),
            plan_type=str(r["plan_type"] or ""),
            primary_used_percent=int(r["primary_used_percent"]) if r["primary_used_percent"] is not None else None,
            primary_window_mins=int(r["primary_window_mins"]) if r["primary_window_mins"] is not None else None,
            primary_resets_at=int(r["primary_resets_at"]) if r["primary_resets_at"] is not None else None,
            secondary_used_percent=int(r["secondary_used_percent"]) if r["secondary_used_percent"] is not None else None,
            secondary_window_mins=int(r["secondary_window_mins"]) if r["secondary_window_mins"] is not None else None,
            secondary_resets_at=int(r["secondary_resets_at"]) if r["secondary_resets_at"] is not None else None,
            ordinary_usage_allowed=allowed,
            rate_limit_reached_type=str(r["rate_limit_reached_type"] or ""),
            cooldown_until_epoch_s=float(r["cooldown_until_epoch_s"]) if r["cooldown_until_epoch_s"] is not None else None,
            observation=str(r["observation"] or ObservationKind.UNKNOWN.value),
            raw_sanitized_json=str(r["raw_sanitized_json"] or "{}"),
            observed_at=r["observed_at"],
        )

    # ---- Phase 4E Project Pre-Authorization Policies (Schema v12) ----

    def _verify_project_policy_in_txn(
        self,
        *,
        policy_id: str | None,
        policy_version_sha256: str | None,
        now_iso: str,
        expected_repo_common_dir_sha256: str | None = None,
        expected_target_branch: str | None = None,
        expected_gate_commands_sha256: str | None = None,
        require_auto_merge_local: bool = False,
    ) -> bool:
        """Atomically verify live `project_policies` row inside an already-open `BEGIN IMMEDIATE` txn."""
        if not policy_id or not policy_version_sha256:
            return False
        row = self._conn.execute(
            "SELECT * FROM project_policies WHERE policy_id = ?",
            (policy_id,),
        ).fetchone()
        if row is None:
            return False
        rec = self._row_to_project_policy(row)
        from nice.core.project_policy import is_policy_currently_valid

        ok, _ = is_policy_currently_valid(
            rec,
            now_iso=now_iso,
            expected_repo_common_dir_sha256=expected_repo_common_dir_sha256,
            expected_policy_version_sha256=policy_version_sha256,
            expected_target_branch=expected_target_branch,
            expected_gate_commands_sha256=expected_gate_commands_sha256,
            require_auto_merge_local=require_auto_merge_local,
        )
        return bool(ok)

    def _revoke_project_policy_effects_in_txn(self, policy_id: str, reason: str, now: str) -> None:
        self._conn.execute(
            """
            UPDATE approvals SET status = ?, dispatch_state = 'revoked', revoked_reason = ?
            WHERE dispatch_state = 'approved_decided'
              AND (json_extract(request_json, '$._dispatch_policy_id') = ? OR decided_by = ?)
            """,
            (ApprovalStatus.CANCELLED.value, reason, policy_id, f"project_policy:{policy_id}"),
        )
        self._conn.execute(
            """
            UPDATE workflow_merge_authorizations
            SET status = 'revoked', revoked_reason = ?, updated_at = ?
            WHERE policy_id = ? AND status = 'authorized'
            """,
            (reason, now, policy_id),
        )

    def create_project_policy(self, record: ProjectPolicyRecord) -> ProjectPolicyRecord:
        """Persist a new human-signed project policy, superseding prior active policies for the same repo."""
        if not record.signed_by_human:
            raise ValueError("ProjectPolicyRecord must be human-signed.")
        if record.allow_network:
            raise ValueError("ProjectPolicyRecord.allow_network must be False in Phase 4E.")
        with self._lock:
            self._begin_immediate()
            try:
                now = utc_now_iso()
                superseded = self._conn.execute(
                    "SELECT policy_id FROM project_policies WHERE repo_common_dir_sha256 = ? AND revoked_at IS NULL",
                    (record.repo_common_dir_sha256,),
                ).fetchall()
                self._conn.execute(
                    """
                    UPDATE project_policies
                    SET revoked_at = ?, revoke_reason = 'SUPERSEDED_BY_NEW_POLICY'
                    WHERE repo_common_dir_sha256 = ? AND revoked_at IS NULL
                    """,
                    (now, record.repo_common_dir_sha256),
                )
                for old in superseded:
                    self._revoke_project_policy_effects_in_txn(old["policy_id"], "SUPERSEDED_BY_NEW_POLICY", now)
                self._conn.execute(
                    """
                    INSERT INTO project_policies (
                        policy_id, repo_common_dir_sha256, policy_version_sha256, target_branch,
                        allowed_write_globs_json, allowed_command_prefixes_json,
                        frozen_gate_commands_json, frozen_gate_commands_sha256,
                        max_calls_per_mission, max_concurrency, allow_network,
                        auto_merge_local, signed_by_human, signed_at, expires_at,
                        revoked_at, revoke_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.policy_id,
                        record.repo_common_dir_sha256,
                        record.policy_version_sha256,
                        record.target_branch,
                        record.allowed_write_globs_json,
                        record.allowed_command_prefixes_json,
                        record.frozen_gate_commands_json,
                        record.frozen_gate_commands_sha256,
                        int(record.max_calls_per_mission),
                        int(record.max_concurrency),
                        0,
                        int(bool(record.auto_merge_local)),
                        1,
                        record.signed_at,
                        record.expires_at,
                        record.revoked_at,
                        record.revoke_reason,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return record

    def get_project_policy(self, policy_id: str) -> ProjectPolicyRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM project_policies WHERE policy_id = ?",
                (policy_id,),
            ).fetchone()
            return self._row_to_project_policy(row) if row is not None else None

    def list_project_policies(
        self,
        repo_common_dir_sha256: str | None = None,
        *,
        limit: int = 50,
    ) -> list[ProjectPolicyRecord]:
        eff_limit = max(1, min(int(limit), 200))
        with self._lock:
            if repo_common_dir_sha256 is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM project_policies
                    WHERE repo_common_dir_sha256 = ?
                    ORDER BY signed_at DESC
                    LIMIT ?
                    """,
                    (repo_common_dir_sha256, eff_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM project_policies
                    ORDER BY signed_at DESC
                    LIMIT ?
                    """,
                    (eff_limit,),
                ).fetchall()
            return [self._row_to_project_policy(r) for r in rows]

    def get_active_project_policy(
        self,
        repo_common_dir_sha256: str,
        *,
        now_iso: str | None = None,
    ) -> ProjectPolicyRecord | None:
        """Return the latest currently-valid (unrevoked, unexpired, tamper-free) policy for this repo."""
        from nice.core.project_policy import is_policy_currently_valid

        eff_now = now_iso or utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM project_policies
                WHERE repo_common_dir_sha256 = ?
                  AND revoked_at IS NULL
                  AND signed_by_human = 1
                  AND allow_network = 0
                ORDER BY signed_at DESC
                LIMIT 10
                """,
                (repo_common_dir_sha256,),
            ).fetchall()
        for r in rows:
            rec = self._row_to_project_policy(r)
            ok, _ = is_policy_currently_valid(
                rec,
                now_iso=eff_now,
                expected_repo_common_dir_sha256=repo_common_dir_sha256,
            )
            if ok:
                return rec
        return None

    def revoke_project_policy(
        self,
        policy_id: str,
        *,
        reason: str = "HUMAN_REVOKED",
        now_iso: str | None = None,
    ) -> bool:
        """Revoke policy effects which have not crossed their dispatch/execution cut-off."""
        safe_reason = str(reason or "HUMAN_REVOKED")[:500]
        with self._lock:
            self._begin_immediate()
            try:
                now = now_iso or utc_now_iso()
                cur = self._conn.execute(
                    """
                    UPDATE project_policies
                    SET revoked_at = ?, revoke_reason = ?
                    WHERE policy_id = ? AND revoked_at IS NULL
                    """,
                    (now, safe_reason, policy_id),
                )
                self._revoke_project_policy_effects_in_txn(policy_id, f"POLICY_REVOKED:{safe_reason}"[:500], now)
                self._conn.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_project_policy(r: sqlite3.Row) -> ProjectPolicyRecord:
        return ProjectPolicyRecord(
            policy_id=r["policy_id"],
            repo_common_dir_sha256=r["repo_common_dir_sha256"],
            policy_version_sha256=r["policy_version_sha256"],
            target_branch=r["target_branch"],
            allowed_write_globs_json=str(r["allowed_write_globs_json"] or "[]"),
            allowed_command_prefixes_json=str(r["allowed_command_prefixes_json"] or "[]"),
            frozen_gate_commands_json=str(r["frozen_gate_commands_json"] or "[]"),
            frozen_gate_commands_sha256=str(r["frozen_gate_commands_sha256"] or ""),
            max_calls_per_mission=int(r["max_calls_per_mission"]),
            max_concurrency=int(r["max_concurrency"]),
            allow_network=bool(int(r["allow_network"])),
            auto_merge_local=bool(int(r["auto_merge_local"])),
            signed_by_human=bool(int(r["signed_by_human"])),
            signed_at=r["signed_at"],
            expires_at=r["expires_at"],
            revoked_at=r["revoked_at"],
            revoke_reason=str(r["revoke_reason"] or ""),
        )
