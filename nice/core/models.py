"""Core domain models and Phase 2 contract stubs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from nice.config import ModelProfileName, PermissionMode, Provider


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class TaskStatus(StrEnum):
    PENDING = "pending"
    ROUTED = "routed"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    AWAITING_SOL_REVIEW = "awaiting_sol_review"
    ESCALATION_REQUIRED = "escalation_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ApprovalType(StrEnum):
    COMMAND_EXEC = "command_execution"
    FILE_CHANGE = "file_change"
    PERMISSIONS = "permissions"
    USER_INPUT = "user_input"
    MERGE = "merge"
    MODEL_ESCALATION = "model_escalation"
    OTHER = "other"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    TIMEOUT = "timeout"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass
class ApprovalRecord:
    id: str
    task_id: str
    run_id: str | None
    approval_type: ApprovalType
    risk_level: str
    summary: str
    request_payload: dict[str, Any]
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str | None = None
    comment: str = ""
    mission_id: str | None = None
    mission_generation: int | None = None
    operation_summary_sha256: str | None = None
    deadline_at: str | None = None
    dispatch_state: str | None = None
    revoked_reason: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    decided_at: str | None = None


# ---- Phase 2 Collaboration, Quality Gate, and Dual-SHA Merge Contracts ----


@dataclass(frozen=True)
class GitSnapshot:
    """Deterministic Git state snapshot capturing BOTH HEAD commit SHA and working-tree status."""

    head_sha: str | None
    branch: str | None
    porcelain_lines: tuple[str, ...]
    is_clean: bool


@dataclass(frozen=True)
class ManagedWorktreeRecord:
    """Persisted metadata for a Nice-managed isolated Git worktree."""

    id: str
    task_id: str
    repo_root: str
    worktree_root: str
    worktree_path: str
    branch_name: str
    target_branch: str
    base_commit_sha: str
    status: str = "active"  # active, merged, archived, removed
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class CommitDiffBundle:
    """Verified commit-to-commit diff payload with integrity hash and explicit truncation flags (P0-3)."""

    base_sha: str
    head_sha: str
    changed_files: tuple[str, ...]
    diff_stat: str
    unified_diff: str
    diff_complete: bool
    diff_truncated: bool
    diff_total_chars: int
    diff_sha256: str


@dataclass(frozen=True)
class QualityGateResult:
    """Phase 2 contract: independent sandboxed test/verification gate result bound to an exact commit SHA."""

    gate_name: str
    commit_sha: str
    passed: bool
    command: str
    exit_code: int
    summary: str
    gate_id: str = ""
    task_id: str = ""
    sandbox_backend: str = ""
    sandbox_enforced: bool = False
    network_policy: str = "unverified"
    network_isolated: bool = False
    head_sha_before: str = ""
    head_sha_after: str = ""
    worktree_clean_after: bool = False
    duration_s: float = 0.0
    output_tail: str = ""
    warnings: tuple[str, ...] = ()
    gate_index: int = 0
    argv_json: str = ""
    argv_sha256: str = ""
    created_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class ReviewReceipt:
    """Persisted formal Sol review receipt binding review run, handoff, dual SHAs, diff integrity, gates, and verdict (P0-4)."""

    receipt_id: str
    task_id: str
    review_run_id: str
    handoff_id: str
    base_commit_sha: str
    candidate_head_sha: str
    target_base_commit_sha: str
    diff_sha256: str
    diff_complete: bool
    diff_truncated: bool
    full_diff_reviewed: bool
    reviewer_profile: ModelProfileName
    verdict: str  # REVIEW_PASS, REVIEW_FAIL, REVIEW_BLOCK, INVALID
    verdict_raw: str = ""
    gate_ids: tuple[str, ...] = ()
    status: str = "valid"  # valid, rejected, invalidated
    invalidation_reason: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


# ---- Nice Mission Studio Models & Immutable Execution Bindings ----


@dataclass(frozen=True)
class StagePolicySpec:
    """Frozen per-stage execution policy persisted at Mission start."""

    stage: int
    provider: Provider
    native_model: str
    reasoning_level: str
    required_permission_mode: PermissionMode
    target_branch: str
    base_commit_sha: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": int(self.stage),
            "provider": self.provider.value,
            "native_model": self.native_model,
            "reasoning_level": self.reasoning_level,
            "required_permission_mode": self.required_permission_mode.value,
            "target_branch": self.target_branch,
            "base_commit_sha": self.base_commit_sha,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StagePolicySpec":
        return cls(
            stage=int(raw["stage"]),
            provider=Provider(str(raw["provider"])),
            native_model=str(raw["native_model"]),
            reasoning_level=str(raw["reasoning_level"]),
            required_permission_mode=PermissionMode(str(raw["required_permission_mode"])),
            target_branch=str(raw["target_branch"]),
            base_commit_sha=str(raw["base_commit_sha"]),
        )


@dataclass(frozen=True)
class ActiveExecutionBinding:
    """Verified session binding issued ONLY after live provider catalog + session handshake match."""

    stage_policy: StagePolicySpec
    bound_repo_common_dir: str
    bound_workspace_path: str
    bound_branch: str | None
    native_session_id: str
    effective_model: str
    effective_reasoning: str
    effective_sandbox_or_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_policy": self.stage_policy.to_dict(),
            "bound_repo_common_dir": self.bound_repo_common_dir,
            "bound_workspace_path": self.bound_workspace_path,
            "bound_branch": self.bound_branch,
            "native_session_id": self.native_session_id,
            "effective_model": self.effective_model,
            "effective_reasoning": self.effective_reasoning,
            "effective_sandbox_or_mode": self.effective_sandbox_or_mode,
        }


@dataclass(frozen=True)
class MissionRecord:
    mission_id: str
    title: str
    goal: str
    repo_root: str
    repo_common_dir: str
    target_branch: str
    base_commit_sha: str
    status: str  # running, paused_for_human, awaiting_merge, completed, failed, cancelled
    pause_reason: str = ""
    current_stage: int = 1
    stage_models: dict[str, dict[str, Any]] = field(default_factory=dict)
    high_risk_confirmed: bool = False
    plan_rounds: int = 0
    impl_rounds: int = 0
    approved_plan_artifact_id: str | None = None
    canonical_plan_sha256: str | None = None
    worktree_path: str | None = None
    candidate_branch: str | None = None
    candidate_head_sha: str | None = None
    gate_commands: list[dict[str, Any]] = field(default_factory=list)
    gate_commands_sha256: str = ""
    latest_receipt_id: str | None = None
    owner_generation: int = 1
    supervisor_pid: int | None = None
    supervisor_create_time_ns: int | None = None
    worker_pid: int | None = None
    worker_create_time_ns: int | None = None
    job_tree_cleaned: bool = False
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass
class MissionEventRecord:
    seq: int | None
    mission_id: str
    step_id: str | None
    run_id: str | None
    stage: int | None
    kind: str
    summary: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    ts: str = field(default_factory=utc_now_iso)


# ---- Phase 3B / 3C: Modular DAG Workflow Execution Models ----

WORKFLOW_RUN_STATUSES: frozenset[str] = frozenset(
    {"running", "completed", "failed", "cancelled", "paused_for_human"}
)
WORKFLOW_NODE_STATUSES: frozenset[str] = frozenset(
    {
        "pending",
        "ready",
        "running",
        "awaiting_approval",
        "awaiting_human",
        "paused_conflict",
        "paused_unknown",
        "completed",
        "failed",
        "blocked",
        "cancelled",
    }
)
WORKFLOW_REVIEW_VERDICTS: frozenset[str] = frozenset({"approved", "changes_requested", "needs_human"})


@dataclass(frozen=True)
class WorkflowRunRecord:
    """Frozen DAG workflow run snapshot metadata bound to a mission_id."""

    mission_id: str
    snapshot_json: str
    snapshot_sha256: str
    workflow_format_version: int = 2
    max_concurrency: int = 2
    status: str = "running"  # running, completed, failed, cancelled, paused_for_human
    target_branch: str = ""
    base_commit_sha: str = ""
    gate_commands_json: str = "[]"
    gate_commands_sha256: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class WorkflowNodeRunRecord:
    """Per-node execution state, upstream input provenance, worktree/candidate binding, and result persisted in SQLite."""

    id: str
    mission_id: str
    node_id: str
    kind: str
    title: str
    attempt_no: int = 1
    status: str = "pending"
    review_verdict: str | None = None  # None, approved, changes_requested, needs_human
    provider: str = ""
    native_model: str = ""
    reasoning_level: str = ""
    input_sources_json: str = "[]"
    output_text: str = ""
    output_json: str = "{}"
    error_code: str | None = None
    error_message: str | None = None
    worktree_path: str | None = None
    candidate_branch: str | None = None
    target_base_commit_sha: str | None = None
    worktree_start_commit_sha: str | None = None
    candidate_id: str | None = None
    candidate_head_sha: str | None = None
    parent_candidate_ids_json: str = "[]"
    conflict_info_json: str = "{}"
    started_at: str | None = None
    ended_at: str | None = None


@dataclass(frozen=True)
class WorkflowCandidateRecord:
    """Immutable code-change candidate version produced by an isolated `execute(modify_code)` node."""

    candidate_id: str
    mission_id: str
    node_id: str
    branch_name: str
    worktree_path: str
    target_base_commit_sha: str
    worktree_start_commit_sha: str
    candidate_head_sha: str
    diff_sha256: str
    attempt_no: int = 1
    version_no: int = 1
    supersedes_candidate_id: str | None = None
    has_code_changes: bool = False
    files_changed_json: str = "[]"
    protected_paths_touched_json: str = "[]"
    is_high_risk: bool = False
    contributing_providers_json: str = "[]"
    parent_candidate_ids_json: str = "[]"
    plan_output_sha256: str = ""
    gate_commands_json: str = "[]"
    gate_commands_sha256: str = ""
    protected_auth_sha256: str = ""
    status: str = "active"  # active, ready_to_merge, merged, superseded, cleaned
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class WorkflowCandidateGateRecord:
    """L2 sandboxed quality gate receipt bound to a specific candidate version and gate set."""

    gate_evidence_id: str
    mission_id: str
    candidate_id: str
    gate_id: str
    gate_index: int
    argv_json: str
    argv_sha256: str
    gate_commands_sha256: str
    candidate_head_sha: str
    passed: bool
    exit_code: int
    sandbox_backend: str
    sandbox_enforced: bool
    network_policy: str
    network_isolated: bool
    worktree_clean_after: bool
    status: str = "valid"  # valid, invalidated
    invalidation_reason: str = ""
    created_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class WorkflowCandidateReviewRecord:
    """L3 code review receipt bound to target_base..candidate_head diff and gate receipt hash."""

    evidence_id: str
    mission_id: str
    candidate_id: str
    receipt_id: str
    task_id: str
    binding_snapshot_sha256: str
    target_base_commit_sha: str
    candidate_head_sha: str
    target_branch: str
    target_head_sha_at_review: str
    diff_sha256: str
    gate_commands_sha256: str
    gate_receipt_ids_sha256: str
    reviewer_provider: str
    reviewer_model: str
    reviewer_spec_json: str
    verdict: str  # approved, changes_requested, needs_human
    full_diff_reviewed: bool = True
    status: str = "valid"  # valid, invalidated
    invalidation_reason: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class WorkflowMergeAuthorizationRecord:
    """Dual-SHA CAS atomic merge authorization record for a modular DAG candidate."""

    approval_id: str
    mission_id: str
    candidate_id: str
    owner_generation: int
    receipt_id: str
    binding_snapshot_sha256: str
    target_base_commit_sha: str
    candidate_ref: str
    reviewed_candidate_sha: str
    target_ref: str
    old_target_sha: str
    diff_sha256: str
    gate_receipt_ids_sha256: str
    expected_merge_commit_oid: str = ""
    status: str = "authorized"  # authorized, executing_git, ref_landed, merged, revoked
    cas_failed_explicitly: bool = False
    worktree_sync_status: str = "pending"  # pending, synced, needs_human_sync, skipped_target_advanced
    merged_commit_sha: str | None = None
    revoked_reason: str = ""
    policy_id: str | None = None
    policy_version_sha256: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


# ---- Phase 4B Telemetry, Quota Snapshots, and Budget Reservations ----


class ObservationKind(StrEnum):
    """Three-state honesty-first resource observation classification."""

    OBSERVED = "observed"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NormalizedUsage:
    """Provider-normalized single-turn token & context window observation."""

    observation: ObservationKind = ObservationKind.UNKNOWN
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    context_used_tokens: int | None = None
    context_window: int | None = None
    estimation_basis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation": self.observation.value,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "context_used_tokens": self.context_used_tokens,
            "context_window": self.context_window,
            "estimation_basis": self.estimation_basis,
        }


@dataclass(frozen=True)
class NodeTelemetryRecord:
    """Persisted per-call telemetry for DAG nodes and standalone candidate reviews (Schema v11)."""

    id: str
    mission_id: str
    owner_generation: int
    scope_kind: str  # dag_node, candidate_review
    node_id: str = ""
    candidate_id: str = ""
    attempt_no: int = 1
    provider: str = ""
    native_model: str = ""
    reasoning_level: str = ""
    native_session_id: str = ""
    native_turn_id: str = ""
    duration_s: float = 0.0
    usage_observation: str = ObservationKind.UNKNOWN.value
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    context_window: int | None = None
    estimation_basis: str = ""
    rate_limited: bool = False
    error_category: str = ""
    human_intervention_reason: str = ""
    created_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class BudgetReservationRecord:
    """Persistent reservation row for Phase 4B.2 budget state machine (Schema v11)."""

    reservation_id: str
    mission_id: str
    owner_generation: int
    scope_kind: str  # dag_node, candidate_review
    scope_key: str  # deterministic non-null key: "dag:<node_id>" or "rev:<candidate_id>"
    node_id: str = ""
    candidate_id: str = ""
    attempt_no: int = 1
    provider: str = ""
    native_model: str = ""
    status: str = "reserved"  # reserved, dispatched, settled, refunded
    estimated_tokens: int | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class ProviderQuotaSnapshotRecord:
    """Persisted provider rate-limit / quota observation snapshot (Schema v11)."""

    id: str
    provider: str
    account_id: str = ""
    limit_id: str = ""
    plan_type: str = ""
    primary_used_percent: int | None = None
    primary_window_mins: int | None = None
    primary_resets_at: int | None = None
    secondary_used_percent: int | None = None
    secondary_window_mins: int | None = None
    secondary_resets_at: int | None = None
    ordinary_usage_allowed: bool | None = None
    rate_limit_reached_type: str = ""
    cooldown_until_epoch_s: float | None = None
    observation: str = ObservationKind.UNKNOWN.value
    raw_sanitized_json: str = "{}"
    observed_at: str = field(default_factory=utc_now_iso)


# ---- Phase 4E Project Pre-Authorization Policy (Schema v12) ----


@dataclass(frozen=True)
class ProjectPolicyRecord:
    """Human-signed project-level pre-authorization policy for bounded unattended execution (Schema v12)."""

    policy_id: str
    repo_common_dir_sha256: str
    policy_version_sha256: str
    target_branch: str
    allowed_write_globs_json: str = "[]"
    allowed_command_prefixes_json: str = "[]"
    frozen_gate_commands_json: str = "[]"
    frozen_gate_commands_sha256: str = ""
    max_calls_per_mission: int = 16
    max_concurrency: int = 2
    allow_network: bool = False
    auto_merge_local: bool = False
    signed_by_human: bool = True
    signed_at: str = field(default_factory=utc_now_iso)
    expires_at: str = ""
    revoked_at: str | None = None
    revoke_reason: str = ""
