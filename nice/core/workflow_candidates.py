"""Phase 3C isolated worktree candidate lifecycle, diffs, L2 gates, L3 reviews, and integration."""

from __future__ import annotations

import asyncio
from copy import copy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable, Sequence
import uuid

from nice.adapters.registry import ACTIVE_PROVIDERS, create_adapter, get_provider_spec
from nice.adapters.base import (
    AdapterApprovalDecision,
    AdapterApprovalRequest,
    AdapterEvent,
    MergePreconditionError,
    MissionError,
    NiceError,
    RpcError,
    TurnResult,
    classify_provider_error,
)
from nice.config import (
    DEFAULT_PROTECTED_PATH_PATTERNS,
    DEFAULT_TURN_TIMEOUT_S,
    PermissionMode,
    Provider,
)
from nice.core.approval import _matches_protected_pattern, _strip_dot_slash
from nice.core.budget import PAUSE_REASON_QUOTA_EXHAUSTED, BudgetManager, make_budget_scope_key
from nice.core.rework import review_instructions
from nice.core.acceptance import review_checklist_instructions
from nice.core.candidate_acceptance import enforce_checklist, load_checklist, review_record
from nice.core.iteration_base import frozen_iteration_source, require_iteration_baseline
from nice.core.workflow_changes import exhausted_quota
from nice.core.web_preview import WebPreviews, needs_check, web_evidence
from nice.core.workflow_policy import (
    _classify_mission_risk_and_protected,
    _find_undeclared_protected_touches,
    _is_exact_full_git_diff_command,
    _parse_final_review_json,
    _profile_for_provider_and_model,
    _verify_fixed_sha_full_diff_read,
    extract_single_json_object,
)
from nice.core.models import (
    MissionRecord,
    NodeTelemetryRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    QualityGateResult,
    ReviewReceipt,
    StagePolicySpec,
    TaskStatus,
    WorkflowCandidateGateRecord,
    WorkflowCandidateRecord,
    WorkflowCandidateReviewRecord,
    WorkflowNodeRunRecord,
    WorkflowRunRecord,
    utc_now_iso,
)
from nice.core.quality_gate import QualityGateRunner, normalize_gate_commands
from nice.core.scrubbing import StreamScrubber, scrub_secret_text
from nice.core.store import NiceStore
from nice.core.workflow_graph import WorkflowNodeSpec
from nice.core.workspace import (
    CommitDiffBundle,
    LockContext,
    WorkspaceManager,
    _run_git_raw,
    capture_git_snapshot,
    compute_commit_diff,
    get_branch_head_sha,
    is_commit_ancestor_of_commit,
    list_commit_diff_changes_nul,
    verify_safe_git_context,
)


SUPPORTED_WORKFLOW_PROVIDERS = tuple(p.value for p in ACTIVE_PROVIDERS)


@dataclass(frozen=True)
class CandidateDiffAnalysis:
    diff_bundle: CommitDiffBundle
    files_changed: tuple[str, ...]
    all_protected_touched: tuple[str, ...]
    undeclared_protected: tuple[dict[str, Any], ...]
    is_high_risk: bool
    has_code_changes: bool


@dataclass(frozen=True)
class CandidateIntegrationResult:
    ok: bool
    worktree_path: Path | None = None
    branch_name: str | None = None
    target_base_commit_sha: str = ""
    worktree_start_commit_sha: str = ""
    parent_candidate_ids: tuple[str, ...] = ()
    contributing_providers: tuple[str, ...] = ()
    conflicted_files: tuple[str, ...] = ()
    conflict_details: dict[str, Any] | None = None


def parse_gate_commands_from_run(wf_run: WorkflowRunRecord) -> list[dict[str, Any]]:
    try:
        raw = json.loads(wf_run.gate_commands_json or "[]")
    except Exception:
        return []
    return list(raw) if isinstance(raw, list) else []


def workflow_gate_source(wf_run: WorkflowRunRecord) -> str:
    """Return frozen gate command source (`auto` or `manual`; historical runs default to `manual`)."""
    try:
        snap = json.loads(wf_run.snapshot_json or "{}")
    except Exception:
        return "manual"
    if isinstance(snap, dict) and str(snap.get("gate_source") or "").strip() == "auto":
        return "auto"
    return "manual"


def is_workflow_run_high_risk(wf_run: WorkflowRunRecord) -> bool:
    """Return True if the frozen workflow snapshot carries high-risk classification, declared protected paths, or high-risk node instructions."""
    try:
        snap = json.loads(wf_run.snapshot_json or "{}")
    except Exception:
        return False
    if not isinstance(snap, dict):
        return False
    if str(snap.get("planning_risk_level") or "").strip().lower() == "high":
        return True
    declared = snap.get("declared_protected_paths")
    if isinstance(declared, list) and any(str(p or "").strip() for p in declared):
        return True
    wf_obj = snap.get("workflow")
    if isinstance(wf_obj, dict):
        for n in wf_obj.get("nodes") or ():
            if isinstance(n, dict):
                instr = str(n.get("instructions") or "").strip()
                if instr and _classify_mission_risk_and_protected(instr, "")[0]:
                    return True
    return False


def is_workflow_run_policy_deliverable(wf_run: WorkflowRunRecord) -> bool:
    """Single shared Rule 5 delivery gate used identically by DAG review, panel review, and merge precheck.

    - Requires non-empty configured L2 gate commands.
    - For auto-routed / generated / strictly-enforced runs, frozen `policy_deliverable=False` or
      `policy_has_terminal_l3=False` unconditionally blocks `ready_to_merge` and merge authorization.
    - For manual runs that define in-graph `review(candidate_diff)` nodes, missing terminal L3
      (`policy_has_terminal_l3=False`) unconditionally blocks promoting intermediate candidates to
      `ready_to_merge` or merge authorization.
    - Pure manual Phase 3C workflows with zero in-graph `review(candidate_diff)` nodes complete L2+L3
      explicitly via the candidate panel once gates & formal review pass.
    """
    try:
        snap = json.loads(wf_run.snapshot_json or "{}")
    except Exception:
        snap = {}
    if not isinstance(snap, dict):
        snap = {}
    if snap.get("workflow", {}).get("delivery_mode") == "candidate":
        return False
    if not parse_gate_commands_from_run(wf_run):
        return False

    wf_source = str(snap.get("workflow_source") or "manual")
    strict_policy = bool(
        snap.get("enforce_generated_policy") or wf_source in ("auto_route", "generated")
    )
    if strict_policy:
        if snap.get("policy_has_terminal_l3") is False:
            return False
        if snap.get("policy_deliverable") is False and str(snap.get("gate_source") or "manual") != "auto":
            return False
        return True

    has_in_graph_diff_review = False
    wf_obj = snap.get("workflow")
    if isinstance(wf_obj, dict):
        for n in wf_obj.get("nodes") or ():
            if isinstance(n, dict) and n.get("kind") == "review" and n.get("review_target") == "candidate_diff":
                has_in_graph_diff_review = True
                break

    if has_in_graph_diff_review and snap.get("policy_has_terminal_l3") is False:
        return False
    return True


def compute_protected_auth_sha256(
    *,
    mission_id: str,
    candidate_id: str,
    candidate_head_sha: str,
    target_base_commit_sha: str,
    protected_paths: Sequence[str],
) -> str:
    payload = json.dumps(
        {
            "mission_id": mission_id,
            "candidate_id": candidate_id,
            "candidate_head_sha": candidate_head_sha,
            "target_base_commit_sha": target_base_commit_sha,
            "protected_paths": sorted({_strip_dot_slash(str(p)) for p in protected_paths if str(p).strip()}),
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_candidate_binding_snapshot_sha256(
    *,
    mission_id: str,
    candidate_id: str,
    candidate_head_sha: str,
    target_base_commit_sha: str,
    workflow_snapshot_sha256: str = "",
    plan_output_sha256: str = "",
    gate_commands_sha256: str,
    gate_receipt_ids_sha256: str,
) -> str:
    payload = json.dumps(
        {
            "mission_id": mission_id,
            "candidate_id": candidate_id,
            "candidate_head_sha": candidate_head_sha,
            "target_base_commit_sha": target_base_commit_sha,
            "workflow_snapshot_sha256": workflow_snapshot_sha256,
            "plan_output_sha256": plan_output_sha256,
            "gate_commands_sha256": gate_commands_sha256,
            "gate_receipt_ids_sha256": gate_receipt_ids_sha256,
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def frozen_manual_review_provider(wf_run: WorkflowRunRecord) -> str | None:
    """Only a single-provider route explicitly frozen by the worker gets this fallback."""
    try:
        snapshot = json.loads(wf_run.snapshot_json or "{}")
    except (TypeError, ValueError):
        return None
    provider = snapshot.get("manual_review_provider") if isinstance(snapshot, dict) else None
    return provider if provider in SUPPORTED_WORKFLOW_PROVIDERS else None


def candidate_review_contributors(cand: WorkflowCandidateRecord) -> tuple[str, ...]:
    """Unknown contributor provenance must never count as independent review."""
    try:
        names = json.loads(cand.contributing_providers_json)
    except (TypeError, ValueError):
        return ()
    if not isinstance(names, list) or any(name not in SUPPORTED_WORKFLOW_PROVIDERS for name in names):
        return ()
    return tuple(names)


def candidate_review_warnings(
    cand: WorkflowCandidateRecord, review: WorkflowCandidateReviewRecord, receipt: ReviewReceipt | None,
) -> dict[str, bool]:
    """Derive warnings from the bound reviewer, contributors and actual review coverage."""
    return {
        "same_provider_review": review.reviewer_provider in candidate_review_contributors(cand),
        "diff_truncated": bool(receipt and receipt.diff_truncated and not (
            receipt.full_diff_reviewed and review.full_diff_reviewed
            and ((receipt.review_run_id.startswith("wfrev_full_") and review.reviewer_provider == Provider.CODEX.value)
                 or receipt.review_run_id.startswith("wfrev_parts_"))
        )),
    }


def compute_eligible_reviewer_providers(
    contributing_providers: Sequence[str],
    *,
    is_high_risk: bool,
    manual_review_provider: str | None = None,
) -> tuple[str, ...]:
    if manual_review_provider in SUPPORTED_WORKFLOW_PROVIDERS:
        return (manual_review_provider,)
    if not is_high_risk:
        return SUPPORTED_WORKFLOW_PROVIDERS
    contributors = {str(p).strip() for p in contributing_providers if str(p).strip()}
    return tuple(p for p in SUPPORTED_WORKFLOW_PROVIDERS if p not in contributors)


def inspect_candidate_range(
    repo_root: Path | str,
    target_base_sha: str,
    candidate_head_sha: str,
    *,
    mission_goal: str = "",
    declared_protected_paths: Sequence[str] = (),
    plan_output_json: str | None = None,
) -> CandidateDiffAnalysis:
    """Run `-z` commit-to-commit protected path check + canonical diff bundle across `target_base..head`."""
    repo = Path(repo_root).resolve()
    nul_changes = list_commit_diff_changes_nul(repo, target_base_sha, candidate_head_sha)
    diff_bundle = compute_commit_diff(repo, target_base_sha, candidate_head_sha)

    all_protected: list[str] = []
    for _, paths in nul_changes:
        for raw_p in paths:
            norm = _strip_dot_slash(raw_p)
            if _matches_protected_pattern(norm, DEFAULT_PROTECTED_PATH_PATTERNS) is not None:
                if norm not in all_protected:
                    all_protected.append(norm)

    undeclared = _find_undeclared_protected_touches(
        nul_changes,
        declared_protected_paths=declared_protected_paths,
    )
    goal_high_risk, _, _ = _classify_mission_risk_and_protected(mission_goal, plan_output_json)
    is_high_risk = bool(goal_high_risk or all_protected or undeclared)

    return CandidateDiffAnalysis(
        diff_bundle=diff_bundle,
        files_changed=tuple(diff_bundle.changed_files),
        all_protected_touched=tuple(sorted(all_protected)),
        undeclared_protected=tuple(undeclared),
        is_high_risk=is_high_risk,
        has_code_changes=(candidate_head_sha != target_base_sha) or bool(diff_bundle.changed_files),
    )


def _is_verified_integration_start(
    repo: Path, store: NiceStore, mission_id: str, base: str, start: str, parent_ids: Sequence[str],
) -> bool:
    """Verify the ordered merge chain produced before the executor ran, not an agent's claim."""
    if len(parent_ids) < 2 or len(set(parent_ids)) != len(parent_ids):
        return False
    heads: list[str] = []
    for cid in parent_ids:
        parent = store.get_workflow_candidate(cid)
        if parent is None or parent.mission_id != mission_id or parent.target_base_commit_sha != base:
            return False
        heads.append(parent.candidate_head_sha)
    if len(set(heads)) != len(heads) or start in heads:
        return False
    # A genuine integration delivers something beyond *every* individual parent.
    if any(not list_commit_diff_changes_nul(repo, h, start) for h in heads):
        return False
    cursor = start
    for h in reversed(heads[1:]):
        rc, out, _ = _run_git_raw(repo, "rev-list", "--parents", "-1", cursor)
        parents = out.strip().split()
        if rc != 0 or not parents or parents[0] != cursor:
            return False
        if len(parents) == 3 and parents[2] == h:
            cursor = parents[1]
        elif not is_commit_ancestor_of_commit(repo, h, cursor):
            return False  # Already-contained inputs need not have made another merge commit.
    return cursor == heads[0]


def require_workflow_candidate_file_changes(
    repo_root: Path,
    *,
    store: NiceStore,
    mission_id: str,
    parent_candidate_ids: Sequence[str],
    target_base_commit_sha: str,
    worktree_start_commit_sha: str,
    candidate_head_sha: str,
    files_changed: Sequence[str],
) -> None:
    """Require both a deliverable diff and a file change made by this node."""
    if not files_changed or (
        worktree_start_commit_sha != target_base_commit_sha
        and not list_commit_diff_changes_nul(repo_root, worktree_start_commit_sha, candidate_head_sha)
        and not (
            candidate_head_sha == worktree_start_commit_sha
            and _is_verified_integration_start(
                repo_root, store, mission_id, target_base_commit_sha, worktree_start_commit_sha, parent_candidate_ids,
            )
        )
    ):
        raise MissionError(
            "WRITE_NODE_NO_FILE_CHANGES",
            "实现节点没有产出文件改动。请查看该节点的过程流，排查失败原因后重新运行任务。",
        )


def register_committed_candidate(
    store: NiceStore,
    mission: MissionRecord,
    wf_run: WorkflowRunRecord,
    *,
    node: WorkflowNodeSpec,
    attempt_no: int,
    worktree_path: Path | str,
    candidate_branch: str,
    target_base_commit_sha: str,
    worktree_start_commit_sha: str,
    candidate_head_sha: str,
    parent_candidate_ids: Sequence[str] = (),
    contributing_providers: Sequence[str] = (),
    plan_output_sha256: str = "",
    plan_outputs: Sequence[str] = (),
    declared_protected_paths: Sequence[str] = (),
    version_no: int = 1,
    supersedes_candidate_id: str | None = None,
) -> tuple[WorkflowCandidateRecord, CandidateDiffAnalysis]:
    """Inspect full `target_base..candidate_head` diff and persist an immutable candidate version."""
    repo_root = Path(mission.repo_root).resolve()
    iteration_source = frozen_iteration_source(wf_run)
    if iteration_source is not None and (
        target_base_commit_sha != mission.base_commit_sha
        or not is_commit_ancestor_of_commit(repo_root, iteration_source["candidate_head_sha"], worktree_start_commit_sha)
        or not is_commit_ancestor_of_commit(repo_root, worktree_start_commit_sha, candidate_head_sha)
    ):
        raise MissionError("ITERATION_SOURCE_HISTORY_LOST", "写入未保留选中的版本历史，请从该版本重新继续。")
    analysis = inspect_candidate_range(
        repo_root,
        target_base_commit_sha,
        candidate_head_sha,
        mission_goal=mission.goal,
        declared_protected_paths=declared_protected_paths,
    )
    require_workflow_candidate_file_changes(
        repo_root,
        store=store, mission_id=mission.mission_id, parent_candidate_ids=parent_candidate_ids,
        target_base_commit_sha=target_base_commit_sha,
        worktree_start_commit_sha=worktree_start_commit_sha,
        candidate_head_sha=candidate_head_sha,
        files_changed=analysis.files_changed,
    )
    inherited_risk = any(
        parent is not None and parent.is_high_risk
        for parent in (store.get_workflow_candidate(cid) for cid in parent_candidate_ids)
    )
    node_instr_risk = bool(
        (node.instructions or "").strip()
        and _classify_mission_risk_and_protected(node.instructions, "")[0]
    )
    high_risk = (
        analysis.is_high_risk
        or inherited_risk
        or bool(iteration_source and iteration_source["is_high_risk"])
        or node_instr_risk
        or is_workflow_run_high_risk(wf_run)
        or any(_classify_mission_risk_and_protected("", plan)[0] for plan in plan_outputs)
    )
    providers: list[str] = []
    source_providers = iteration_source["contributing_providers"] if iteration_source is not None else ()
    for p in [*source_providers, *contributing_providers, node.model.provider]:
        sp = str(p or "").strip()
        if sp and sp not in providers:
            providers.append(sp)

    gate_cmds_json = wf_run.gate_commands_json or "[]"
    gate_cmds_sha = wf_run.gate_commands_sha256 or normalize_gate_commands(())[1]

    cand_id = f"cand_{uuid.uuid4().hex[:12]}"
    rec = WorkflowCandidateRecord(
        candidate_id=cand_id,
        mission_id=mission.mission_id,
        node_id=node.node_id,
        attempt_no=attempt_no,
        version_no=version_no,
        supersedes_candidate_id=supersedes_candidate_id,
        branch_name=candidate_branch,
        worktree_path=str(Path(worktree_path).resolve()),
        target_base_commit_sha=target_base_commit_sha,
        worktree_start_commit_sha=worktree_start_commit_sha,
        candidate_head_sha=candidate_head_sha,
        diff_sha256=analysis.diff_bundle.diff_sha256,
        has_code_changes=analysis.has_code_changes,
        files_changed_json=json.dumps(list(analysis.files_changed), ensure_ascii=False),
        protected_paths_touched_json=json.dumps(list(analysis.all_protected_touched), ensure_ascii=False),
        is_high_risk=high_risk,
        contributing_providers_json=json.dumps(providers, ensure_ascii=False),
        parent_candidate_ids_json=json.dumps(list(parent_candidate_ids), ensure_ascii=False),
        plan_output_sha256=plan_output_sha256,
        gate_commands_json=gate_cmds_json,
        gate_commands_sha256=gate_cmds_sha,
        protected_auth_sha256="",
        status="active",
    )
    if supersedes_candidate_id:
        rec = store.create_superseding_workflow_candidate(supersedes_candidate_id, rec)
    else:
        rec = store.create_workflow_candidate(rec)
    return rec, analysis


def is_candidate_protected_paths_authorized(candidate: WorkflowCandidateRecord) -> bool:
    try:
        touched = json.loads(candidate.protected_paths_touched_json or "[]")
    except Exception:
        touched = []
    if not touched:
        return True
    expected = compute_protected_auth_sha256(
        mission_id=candidate.mission_id,
        candidate_id=candidate.candidate_id,
        candidate_head_sha=candidate.candidate_head_sha,
        target_base_commit_sha=candidate.target_base_commit_sha,
        protected_paths=touched,
    )
    return bool(candidate.protected_auth_sha256) and candidate.protected_auth_sha256 == expected


def authorize_candidate_protected_paths(
    store: NiceStore,
    mission_id: str,
    candidate_id: str,
    *,
    approved: bool,
    expected_candidate_head_sha: str | None = None,
    expected_target_base_sha: str | None = None,
    comment: str = "",
) -> dict[str, Any]:
    """Explicitly authorize or deny a plan-less (or undeclared) candidate touching protected paths."""
    cand = store.get_workflow_candidate(candidate_id)
    if cand is None or cand.mission_id != mission_id:
        raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found in mission `{mission_id}`.")
    if expected_candidate_head_sha and cand.candidate_head_sha != expected_candidate_head_sha:
        raise MissionError(
            "CANDIDATE_SHA_MISMATCH",
            f"Candidate HEAD `{cand.candidate_head_sha}` does not match confirmed `{expected_candidate_head_sha}`.",
        )
    if expected_target_base_sha and cand.target_base_commit_sha != expected_target_base_sha:
        raise MissionError(
            "CANDIDATE_BASE_MISMATCH",
            f"Candidate base `{cand.target_base_commit_sha}` does not match confirmed `{expected_target_base_sha}`.",
        )

    try:
        touched = json.loads(cand.protected_paths_touched_json or "[]")
    except Exception:
        touched = []

    latest_nodes = {n.node_id: n for n in store.list_latest_workflow_node_runs(mission_id)}
    owner_node = latest_nodes.get(cand.node_id)

    if approved:
        auth_sha = compute_protected_auth_sha256(
            mission_id=mission_id,
            candidate_id=candidate_id,
            candidate_head_sha=cand.candidate_head_sha,
            target_base_commit_sha=cand.target_base_commit_sha,
            protected_paths=touched,
        )
        store.update_workflow_candidate(candidate_id, protected_auth_sha256=auth_sha)
        if owner_node is not None and owner_node.candidate_id == candidate_id and owner_node.status == "awaiting_approval":
            store.update_workflow_node_run(
                mission_id,
                owner_node.node_id,
                attempt_no=owner_node.attempt_no,
                only_if_statuses=("awaiting_approval",),
                status="ready",
                error_code=None,
                error_message=None,
                ended_at=owner_node.ended_at or utc_now_iso(),
            )
        return {
            "approved": True,
            "candidate_id": candidate_id,
            "protected_auth_sha256": auth_sha,
            "protected_paths": touched,
            "comment": comment,
        }

    # Denied -> fail owner node if waiting and revoke/mark candidate cleaned-denied
    store.update_workflow_candidate(candidate_id, status="cleaned", protected_auth_sha256="")
    if owner_node is not None and owner_node.candidate_id == candidate_id and owner_node.status == "awaiting_approval":
        store.update_workflow_node_run(
            mission_id,
            owner_node.node_id,
            attempt_no=owner_node.attempt_no,
            only_if_statuses=("awaiting_approval",),
            status="failed",
            error_code="PROTECTED_PATH_DENIED",
            error_message=f"受保护路径修改未获确认：{comment or ', '.join(touched)}",
            ended_at=utc_now_iso(),
        )
    return {
        "approved": False,
        "candidate_id": candidate_id,
        "protected_paths": touched,
        "comment": comment,
    }


def get_candidate_diff_paginated(
    repo_root: Path | str,
    store: NiceStore,
    candidate_id: str,
    *,
    offset_chars: int = 0,
    limit_chars: int = 60_000,
) -> dict[str, Any]:
    """Return a < 1 MiB paginated slice of the complete `target_base..candidate_head` commit diff."""
    cand = store.get_workflow_candidate(candidate_id)
    if cand is None:
        raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")
    repo = Path(repo_root).resolve()
    safe_offset = max(0, int(offset_chars))
    safe_limit = min(200_000, max(1, int(limit_chars)))

    rc_stat, stat_out, err_stat = _run_git_raw(
        repo,
        "diff",
        "--stat",
        "--no-ext-diff",
        "--no-textconv",
        cand.target_base_commit_sha,
        cand.candidate_head_sha,
    )
    if rc_stat != 0:
        raise MergePreconditionError(f"git diff --stat failed: {err_stat.strip()}")

    rc_diff, diff_out, err_diff = _run_git_raw(
        repo,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        cand.target_base_commit_sha,
        cand.candidate_head_sha,
    )
    if rc_diff != 0:
        raise MergePreconditionError(f"git diff failed: {err_diff.strip()}")

    norm_diff = diff_out.replace("\r\n", "\n")
    diff_sha256 = hashlib.sha256(norm_diff.encode("utf-8")).hexdigest()
    total_chars = len(norm_diff)
    slice_text = norm_diff[safe_offset : safe_offset + safe_limit]
    next_offset = min(total_chars, safe_offset + len(slice_text))
    has_more = next_offset < total_chars

    return {
        "candidate_id": cand.candidate_id,
        "target_base_commit_sha": cand.target_base_commit_sha,
        "candidate_head_sha": cand.candidate_head_sha,
        "diff_sha256": diff_sha256,
        "diff_stat": stat_out.strip(),
        "files_changed": json.loads(cand.files_changed_json or "[]"),
        "protected_paths_touched": json.loads(cand.protected_paths_touched_json or "[]"),
        "offset_chars": safe_offset,
        "limit_chars": safe_limit,
        "total_chars": total_chars,
        "has_more": has_more,
        "next_offset": next_offset if has_more else None,
        "diff_chunk": slice_text,
    }


def collect_effective_candidate_ids_for_node(
    node_id: str,
    *,
    parents_by_id: dict[str, list[str]],
    node_spec_by_id: dict[str, WorkflowNodeSpec],
    latest_nodes_by_id: dict[str, WorkflowNodeRunRecord],
    _visited: set[str] | None = None,
) -> list[str]:
    """Transitively gather effective candidate IDs feeding into `node_id` across read-only intermediate nodes."""
    visited = _visited if _visited is not None else set()
    if node_id in visited:
        return []
    visited.add(node_id)

    rec = latest_nodes_by_id.get(node_id)
    spec = node_spec_by_id.get(node_id)
    if spec is not None and spec.kind == "execute" and spec.execution_mode == "modify_code":
        if rec is not None and rec.candidate_id:
            return [rec.candidate_id]
        return []

    if rec is not None and rec.candidate_id:
        return [rec.candidate_id]

    out: list[str] = []
    for pid in parents_by_id.get(node_id, ()):
        for cid in collect_effective_candidate_ids_for_node(
            pid,
            parents_by_id=parents_by_id,
            node_spec_by_id=node_spec_by_id,
            latest_nodes_by_id=latest_nodes_by_id,
            _visited=visited,
        ):
            if cid not in out:
                out.append(cid)
    return out


def resolve_upstream_candidates_for_write_node(
    store: NiceStore,
    mission_id: str,
    node: WorkflowNodeSpec,
    *,
    parents_by_id: dict[str, list[str]],
    node_spec_by_id: dict[str, WorkflowNodeSpec],
    latest_nodes_by_id: dict[str, WorkflowNodeRunRecord],
) -> list[WorkflowCandidateRecord]:
    """Resolve upstream candidates for an `execute(modify_code)` node per its `candidate_source_policy`."""
    policy = node.candidate_source_policy or "auto"
    if policy == "base":
        return []

    if policy == "explicit":
        source_node_ids = list(node.selected_source_node_ids)
    else:
        source_node_ids = list(parents_by_id.get(node.node_id, ()))

    raw_cids: list[str] = []
    for pid in source_node_ids:
        for cid in collect_effective_candidate_ids_for_node(
            pid,
            parents_by_id=parents_by_id,
            node_spec_by_id=node_spec_by_id,
            latest_nodes_by_id=latest_nodes_by_id,
        ):
            if cid not in raw_cids:
                raw_cids.append(cid)

    candidates: list[WorkflowCandidateRecord] = []
    seen_head_shas: set[str] = set()
    for cid in raw_cids:
        cand = store.get_workflow_candidate(cid)
        if cand is None or cand.mission_id != mission_id:
            continue
        # Deduplicate identical commits (e.g., diamond graphs forwarding A through two review nodes)
        if cand.candidate_head_sha in seen_head_shas:
            continue
        seen_head_shas.add(cand.candidate_head_sha)
        candidates.append(cand)
    return candidates


def provision_write_node_worktree(
    store: NiceStore,
    workspace_manager: WorkspaceManager,
    mission: MissionRecord,
    *,
    node: WorkflowNodeSpec,
    attempt_no: int,
    upstream_candidates: Sequence[WorkflowCandidateRecord],
    worktree_root: Path | None = None,
    lock_context: LockContext | None = None,
) -> CandidateIntegrationResult:
    """Provision an isolated linked worktree for a write node (fresh base, single relay, or multi-parent 3-way merge)."""
    repo = Path(mission.repo_root).resolve()
    ctx = lock_context or LockContext()
    eff_wt_root = worktree_root or (repo / ".nice" / "worktrees")
    unique_tag = uuid.uuid4().hex[:6]
    task_id = f"wf-{mission.mission_id[-8:]}-{node.node_id}-a{attempt_no}-{unique_tag}"
    iteration_source = frozen_iteration_source(store.get_workflow_run(mission.mission_id))
    start_point = mission.base_commit_sha
    if iteration_source is not None:
        start_point = require_iteration_baseline(repo, mission, iteration_source)
        if any(
            parent.target_base_commit_sha != mission.base_commit_sha
            or not is_commit_ancestor_of_commit(repo, start_point, parent.candidate_head_sha)
            for parent in upstream_candidates
        ):
            raise MissionError("ITERATION_SOURCE_HISTORY_LOST", "上游候选与选定版本不一致，请重新选择起点。")

    if not upstream_candidates:
        wt_rec = workspace_manager.provision_worktree(
            repo,
            task_id=task_id,
            worktree_root=eff_wt_root,
            base_branch=mission.target_branch,
            start_point=start_point,
            lock_context=ctx,
        )
        store.register_managed_worktree(wt_rec)
        return CandidateIntegrationResult(
            ok=True,
            worktree_path=Path(wt_rec.worktree_path).resolve(),
            branch_name=wt_rec.branch_name,
            target_base_commit_sha=mission.base_commit_sha,
            worktree_start_commit_sha=start_point,
            parent_candidate_ids=(),
            contributing_providers=(),
        )

    if len(upstream_candidates) == 1:
        parent = upstream_candidates[0]
        try:
            prior_provs = tuple(json.loads(parent.contributing_providers_json or "[]"))
        except Exception:
            prior_provs = ()
        wt_rec = workspace_manager.provision_worktree(
            repo,
            task_id=task_id,
            worktree_root=eff_wt_root,
            base_branch=mission.target_branch,
            start_point=parent.candidate_head_sha,
            lock_context=ctx,
        )
        store.register_managed_worktree(wt_rec)
        return CandidateIntegrationResult(
            ok=True,
            worktree_path=Path(wt_rec.worktree_path).resolve(),
            branch_name=wt_rec.branch_name,
            target_base_commit_sha=parent.target_base_commit_sha,
            worktree_start_commit_sha=parent.candidate_head_sha,
            parent_candidate_ids=(parent.candidate_id,),
            contributing_providers=prior_provs,
        )

    # Parallel multi-parent integration (C3): preserve original candidates if ANY merge conflicts!
    bases = {c.target_base_commit_sha for c in upstream_candidates}
    if len(bases) > 1:
        raise MergePreconditionError(
            f"并行汇合的候选基于不同基线提交：{sorted(bases)}，请先分别 Rebase 或指定单一上游来源。"
        )
    common_target_base = upstream_candidates[0].target_base_commit_sha
    contributing: list[str] = []
    for c in upstream_candidates:
        try:
            provs = json.loads(c.contributing_providers_json or "[]")
        except Exception:
            provs = []
        for p in provs:
            if p and p not in contributing:
                contributing.append(str(p))

    primary = upstream_candidates[0]
    wt_rec = workspace_manager.provision_worktree(
        repo,
        task_id=task_id,
        worktree_root=eff_wt_root,
        base_branch=mission.target_branch,
        start_point=primary.candidate_head_sha,
        lock_context=ctx,
    )
    wt_path = Path(wt_rec.worktree_path).resolve()

    with ctx.worktree_lock(wt_path, timeout=15.0):
        trees_to_scan = tuple(c.candidate_head_sha for c in upstream_candidates)
        frozen_args = verify_safe_git_context(wt_path, trees_to_scan=trees_to_scan, lock_context=ctx)
        merge_env = {
            "GIT_AUTHOR_NAME": "Nice DAG Integrator",
            "GIT_AUTHOR_EMAIL": "nice@local.nice",
            "GIT_COMMITTER_NAME": "Nice DAG Integrator",
            "GIT_COMMITTER_EMAIL": "nice@local.nice",
        }
        for secondary in upstream_candidates[1:]:
            rc_m, _, err_m = _run_git_raw(
                wt_path,
                "-c",
                "commit.gpgsign=false",
                "merge",
                "--no-ff",
                "-m",
                f"Integrate candidate {secondary.candidate_id} ({secondary.candidate_head_sha[:12]})",
                secondary.candidate_head_sha,
                extra_env=merge_env,
                safe_prefix_extra=frozen_args,
            )
            if rc_m != 0:
                _, cf_out, _ = _run_git_raw(wt_path, "diff", "--name-only", "--diff-filter=U")
                conflicted_files = tuple(sorted({ln.strip() for ln in cf_out.splitlines() if ln.strip()}))
                _run_git_raw(wt_path, "merge", "--abort", safe_prefix_extra=frozen_args)
                try:
                    workspace_manager.safe_remove_worktree(
                        repo,
                        wt_path,
                        task_status=TaskStatus.CANCELLED,
                        force=True,
                        lock_context=ctx,
                    )
                except Exception:
                    pass
                return CandidateIntegrationResult(
                    ok=False,
                    target_base_commit_sha=common_target_base,
                    parent_candidate_ids=tuple(c.candidate_id for c in upstream_candidates),
                    contributing_providers=tuple(contributing),
                    conflicted_files=conflicted_files,
                    conflict_details={
                        "error_code": "CANDIDATE_MERGE_CONFLICT",
                        "conflicted_files": list(conflicted_files),
                        "merge_error": err_m.strip()[:1000],
                        "candidates": [
                            {
                                "candidate_id": c.candidate_id,
                                "node_id": c.node_id,
                                "branch_name": c.branch_name,
                                "candidate_head_sha": c.candidate_head_sha,
                                "target_base_commit_sha": c.target_base_commit_sha,
                                "files_changed": json.loads(c.files_changed_json or "[]"),
                            }
                            for c in upstream_candidates
                        ],
                        "available_actions": ["pick_candidate", "abort_node"],
                    },
                )

        integrated_snap = capture_git_snapshot(wt_path)
        if not integrated_snap.head_sha or not integrated_snap.is_clean:
            raise MergePreconditionError(f"Worktree `{wt_path}` is not cleanly committed after multi-parent integration.")

    store.register_managed_worktree(wt_rec)
    return CandidateIntegrationResult(
        ok=True,
        worktree_path=wt_path,
        branch_name=wt_rec.branch_name,
        target_base_commit_sha=common_target_base,
        worktree_start_commit_sha=integrated_snap.head_sha,
        parent_candidate_ids=tuple(c.candidate_id for c in upstream_candidates),
        contributing_providers=tuple(contributing),
    )


def resolve_workflow_gate_mode(wf_run: WorkflowRunRecord, *, override_mode: str | None = None) -> str:
    """Resolve the frozen execution contract (historical manual runs default to local)."""
    try:
        snap = json.loads(wf_run.snapshot_json)
        mode = snap.get("gate_mode", "local")
        if mode not in ("local", "strict_offline") or override_mode not in (None, "local", "strict_offline"):
            raise ValueError("invalid gate mode")
        if snap.get("project_policy_auto_merge_local") or mode == "strict_offline":
            if override_mode == "local":
                raise ValueError("cannot downgrade a strict mission")
            return "strict_offline"
        return override_mode or mode
    except (TypeError, AttributeError, ValueError) as exc:
        raise MissionError("INVALID_GATE_MODE", "Invalid frozen L2 mode; refusing to execute or accept gates.") from exc


def _receipt_meets_gate_mode(row: Any, mode: str, *, allow_test: bool) -> bool:
    identity = (row.sandbox_backend, bool(row.sandbox_enforced), row.network_policy, bool(row.network_isolated))
    if identity == ("codex_windows_elevated_ro", True, "disabled", True):
        return True
    if mode == "strict_offline":
        return False
    return identity == ("worktree_local", False, "host_local", False) or (
        allow_test and identity == ("unsandboxed_test_only", False, "unsandboxed_test_only", False)
    )


async def run_candidate_gates(
    store: NiceStore,
    wf_run: WorkflowRunRecord,
    candidate: WorkflowCandidateRecord,
    *,
    gate_runner: QualityGateRunner,
    web_previews: WebPreviews | None = None,
    require_sandboxed_gates: bool = True,
    expected_repo_root: Path | str | None = None,
    managed_worktree_root: Path | str | None = None,
) -> tuple[bool, list[WorkflowCandidateGateRecord], str]:
    """Execute ordered L2 quality gates strictly in the candidate's verified isolated worktree."""
    gate_specs = parse_gate_commands_from_run(wf_run)
    if not gate_specs:
        raise MissionError(
            "GATES_NOT_CONFIGURED",
            "未配置门禁命令（gate_commands 为空）；候选已保留，但需补充门禁命令并通过后才可审阅与合并。",
        )
    # Read current approval/status: callers can hold the candidate captured before a
    # human approved its protected paths, or before that version was superseded.
    current = store.get_workflow_candidate(candidate.candidate_id)
    if (current is None or current.mission_id != wf_run.mission_id
            or current.candidate_head_sha != candidate.candidate_head_sha):
        raise MissionError("STALE_CANDIDATE", "候选已变化，请重新核对候选版本。")
    candidate = current
    if candidate.status not in ("active", "ready_to_merge"):
        raise MissionError(
            "INVALID_CANDIDATE_STATUS",
            f"Candidate `{candidate.candidate_id}` status is `{candidate.status}`.",
        )

    mode = resolve_workflow_gate_mode(wf_run)
    if mode == "local" and not is_candidate_protected_paths_authorized(candidate):
        raise MissionError("PROTECTED_PATH_APPROVAL_REQUIRED", "请先确认候选涉及的受保护路径，再运行本地门禁。")
    allow_test = not require_sandboxed_gates and gate_runner.sandbox_mode == "unsandboxed_test_only"
    desired = "codex_windows_elevated" if mode == "strict_offline" else (
        "unsandboxed_test_only" if allow_test else "worktree_local"
    )
    # The scheduler is shared across concurrent missions; never mutate its runner.
    if gate_runner.sandbox_mode != desired or (mode == "strict_offline" and not gate_runner.require_network_isolation):
        gate_runner = copy(gate_runner)
        gate_runner.sandbox_mode = desired
        gate_runner.require_network_isolation = mode == "strict_offline"
    existing_valid = [
        g
        for g in store.list_workflow_candidate_gates(candidate.candidate_id)
        if g.status == "valid"
        and g.candidate_head_sha == candidate.candidate_head_sha
        and g.gate_commands_sha256 == wf_run.gate_commands_sha256
    ]
    by_idx = {g.gate_index: g for g in existing_valid}
    wt_path = Path(candidate.worktree_path).resolve()
    task_id = f"wfc_{candidate.candidate_id}"
    recorded: list[WorkflowCandidateGateRecord] = []
    all_passed = True

    for spec in gate_specs:
        idx = int(spec["gate_index"])
        gname = str(spec.get("gate_name") or f"gate-{idx}")
        argv = list(spec["argv"])
        argv_json = str(spec["argv_json"])
        argv_sha256 = str(spec["argv_sha256"])

        cached = by_idx.get(idx)
        if cached is not None:
            q_cached = store.get_quality_gate(cached.gate_id)
            if (
                q_cached is not None
                and cached.passed
                and cached.exit_code == 0
                and cached.argv_json == argv_json
                and cached.argv_sha256 == argv_sha256
                and cached.worktree_clean_after
                and q_cached.passed
                and q_cached.exit_code == 0
                and q_cached.commit_sha == candidate.candidate_head_sha
                and q_cached.worktree_clean_after
                and q_cached.argv_json == argv_json and q_cached.argv_sha256 == argv_sha256
                and _receipt_meets_gate_mode(cached, mode, allow_test=allow_test)
                and _receipt_meets_gate_mode(q_cached, mode, allow_test=allow_test)
                and cached.sandbox_backend == q_cached.sandbox_backend
            ):
                recorded.append(cached)
                continue

        try:
            res: QualityGateResult = await gate_runner.run_gate(
                task_id=task_id,
                gate_name=gname,
                worktree_path=wt_path,
                expected_commit_sha=candidate.candidate_head_sha,
                command=argv,
                gate_index=idx,
                expected_repo_root=Path(expected_repo_root).resolve() if expected_repo_root else None,
                managed_worktree_root=Path(managed_worktree_root).resolve() if managed_worktree_root else None,
            )
        except (NiceError, OSError, RuntimeError) as exc:
            # Failure to verify a worktree, locate an executable, or launch the managed
            # process is a recoverable environment failure, never a passing test.
            message = scrub_secret_text(f"{type(exc).__name__}: {exc}", max_len=700)
            res = QualityGateResult(
                gate_id=f"qgt_{uuid.uuid4().hex[:12]}", task_id=task_id, gate_name=gname,
                commit_sha=candidate.candidate_head_sha, passed=False, command=argv_json,
                exit_code=-2, summary="GATE_ENVIRONMENT_ERROR: " + message, output_tail=message,
                sandbox_backend=desired, network_policy="unverified", gate_index=idx,
                argv_json=argv_json, argv_sha256=argv_sha256,
            )
        store.record_quality_gate(res)
        ev = WorkflowCandidateGateRecord(
            gate_evidence_id=f"wge_{uuid.uuid4().hex[:12]}",
            mission_id=candidate.mission_id,
            candidate_id=candidate.candidate_id,
            gate_id=res.gate_id,
            gate_index=idx,
            argv_json=res.argv_json,
            argv_sha256=res.argv_sha256,
            gate_commands_sha256=wf_run.gate_commands_sha256,
            candidate_head_sha=candidate.candidate_head_sha,
            passed=res.passed,
            exit_code=res.exit_code,
            sandbox_backend=res.sandbox_backend,
            sandbox_enforced=res.sandbox_enforced,
            network_policy=res.network_policy,
            network_isolated=res.network_isolated,
            worktree_clean_after=res.worktree_clean_after,
            status="valid",
        )
        store.add_workflow_candidate_gate(ev)
        recorded.append(ev)
        if not res.passed:
            all_passed = False

    gate_ids_sha = hashlib.sha256(
        json.dumps([g.gate_evidence_id for g in recorded], separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if all_passed and needs_check(wf_run, candidate):
        report = store.web_check(candidate, gate_ids_sha)
        if report.get("status") not in ("passed", "skip"):
            try:
                if not web_previews or not expected_repo_root:
                    raise MissionError("WEB_CHECK_UNAVAILABLE", "当前环境无法运行网页验收。")
                report = await web_previews.check(store, candidate, Path(expected_repo_root))
            except (TimeoutError, OSError, MissionError, ValueError) as exc:
                report = {"status": "unknown", "errors": [scrub_secret_text(str(exc) or "网页验收超时", max_len=300)]}
            store.record_web_check(candidate, gate_ids_sha, report)
        all_passed = report["status"] in ("passed", "skip")
    return all_passed, recorded, gate_ids_sha


_INFRA_GATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "sandbox_or_firewall",
        re.compile(
            r"(\bsandbox(?:ed)?\s+(?:fail|error|denied|unavailable|blocked|start|launch|probe)|"
            r"firewall\s+(?:probe|fail|error|block|denied)|"
            r"appcontainer\s+(?:fail|error|denied|unavailable|firewall)|"
            r"network isolation unverified|unverified_firewall_disabled|network_isolated\s*=\s*false|isolation\s+fail|probe\s+fail)",
            re.I,
        ),
    ),
    ("permission_denied", re.compile(r"(permission\s+denied|access\s+is\s+denied|winerror\s+5|operation\s+not\s+permitted|eacces|eperm)", re.I)),
    ("missing_command_or_binary", re.compile(r"(command\s+not\s+found|not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command|no\s+such\s+file\s+or\s+directory|filenotfounderror|enoent|winerror\s+2)", re.I)),
    ("missing_dependency", re.compile(r"(modulenotfounderror|no\s+module\s+named|cannot\s+find\s+module|err_module_not_found|importerror:\s+cannot\s+open\s+shared\s+object)", re.I)),
    ("timeout_or_killed", re.compile(r"(timed\s+out|timeout\s+expired|deadline\s+exceeded|killed\s+by\s+signal|oom|out\s+of\s+memory)", re.I)),
    ("rate_limit_or_network", re.compile(r"(429|rate[\s_-]?limit|too\s+many\s+requests|connection\s+refused|getaddrinfo|temporary\s+failure\s+in\s+name\s+resolution|no\s+space\s+left\s+on\s+device)", re.I)),
)

_CODE_TEST_GATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("assertion_or_test_fail", re.compile(r"(AssertionError|^FAILED\s+\S+::|FAIL:\s+\S+|Assertion\s+failed|expected\s+.*\bgot\b|\b[1-9]\d*\s+failed\b)", re.I)),
    ("python_or_js_runtime_error", re.compile(r"(Traceback\s+\(most\s+recent\s+call\s+last\)|SyntaxError|IndentationError|TypeError|ValueError|NameError|AttributeError|KeyError|IndexError|ZeroDivisionError|ReferenceError)", re.I)),
    ("typecheck_or_lint_error", re.compile(r"(error\s+TS\d+|mypy|ruff|flake8|eslint|pylint|compile\s+error|type\s+error|lint\s+error)", re.I)),
)


def classify_gate_failure(gate_result: QualityGateResult | dict[str, Any]) -> tuple[str, str]:
    """Deterministically attribute an L2 quality gate failure (`code_test_failure` vs `environment_or_infra_failure`).

    Fail-closed: any unrecognized, dirty-worktree, sandbox, firewall, missing-binary/dependency,
    timeout, or rate-limit failure classifies as `environment_or_infra_failure` (never blindly self-healed).
    """
    if isinstance(gate_result, dict):
        passed = bool(gate_result.get("passed", False))
        exit_code = int(gate_result.get("exit_code", 1))
        summary = str(gate_result.get("summary") or "")
        output_tail = str(gate_result.get("output_tail") or "")
        warnings = gate_result.get("warnings") or ()
        worktree_clean_after = bool(gate_result.get("worktree_clean_after", True))
        network_policy = str(gate_result.get("network_policy") or "")
    else:
        passed = bool(gate_result.passed)
        exit_code = int(gate_result.exit_code)
        summary = str(gate_result.summary or "")
        output_tail = str(gate_result.output_tail or "")
        warnings = gate_result.warnings or ()
        worktree_clean_after = bool(gate_result.worktree_clean_after)
        network_policy = str(gate_result.network_policy or "")

    if passed:
        return "none", "gate_passed"

    if summary.startswith("ZERO TESTS EXECUTED:"):
        return "code_test_failure", "zero_tests_executed"

    if exit_code == -2:
        if network_policy == "unverified_firewall_disabled":
            return "environment_or_infra_failure", "unverified_firewall_disabled"
        return "environment_or_infra_failure", "gate_environment_not_ready"
    if not worktree_clean_after:
        return "environment_or_infra_failure", "worktree_dirty_after_gate"

    if exit_code in (-9, -15, 124, 126, 127, 137):
        return "environment_or_infra_failure", f"infra_or_missing_command_exit_code:{exit_code}"

    combined = "\n".join([summary, output_tail, " ".join(str(w) for w in warnings)])
    for label, pat in _INFRA_GATE_PATTERNS:
        if pat.search(combined):
            return "environment_or_infra_failure", f"infra_signal:{label}"

    for label, pat in _CODE_TEST_GATE_PATTERNS:
        if pat.search(output_tail):
            return "code_test_failure", f"code_signal:{label}"

    return "environment_or_infra_failure", "unclassified_failure_fail_closed"


def build_sanitized_gate_failure_summary(
    store: NiceStore,
    gate_evs: Sequence[WorkflowCandidateGateRecord],
    *,
    max_chars: int = 2000,
) -> tuple[str, str, str]:
    """Classify all failed L2 gates and return `(category, reason, scrubbed_truncated_summary)`."""
    failed_evs = [g for g in gate_evs if not g.passed]
    if not failed_evs:
        return "none", "all_passed", ""

    sections: list[str] = []
    first_infra_reason: str | None = None
    first_code_reason: str = "code_test_failure"

    for ev in failed_evs:
        q_res = store.get_quality_gate(ev.gate_id)
        if q_res is None:
            first_infra_reason = first_infra_reason or f"missing_quality_gate_record:{ev.gate_id}"
            sections.append(f"[gate#{ev.gate_index}] exit={ev.exit_code}: missing quality gate record `{ev.gate_id}`")
            continue
        cat, reason = classify_gate_failure(q_res)
        if cat != "code_test_failure" and first_infra_reason is None:
            first_infra_reason = reason
        elif cat == "code_test_failure":
            first_code_reason = reason
        tail = scrub_secret_text(q_res.output_tail or q_res.summary or "", max_len=700)
        sections.append(
            f"[gate#{ev.gate_index} {q_res.gate_name}] exit={q_res.exit_code} category={cat} ({reason})\n{tail}"
        )

    full_summary = scrub_secret_text("\n---\n".join(sections), max_len=max_chars)
    if first_infra_reason is not None:
        return "environment_or_infra_failure", first_infra_reason, full_summary
    return "code_test_failure", first_code_reason, full_summary


def verify_candidate_l2_evidence(
    store: NiceStore,
    wf_run: WorkflowRunRecord,
    candidate: WorkflowCandidateRecord,
    *,
    require_sandboxed_gates: bool = True,
    force_strict: bool = False,
) -> tuple[list[WorkflowCandidateGateRecord], str]:
    """Fail-closed check ensuring every frozen gate has passing valid L2 evidence for this candidate."""
    if any(r["node_id"] == candidate.node_id and r["attempt_no"] > candidate.attempt_no
           for r in store.workflow_requirements(wf_run.mission_id)):
        raise MissionError("REQUIREMENT_PENDING", "该版本尚未包含用户追加要求，请等待新版本。")
    mode = "strict_offline" if force_strict else resolve_workflow_gate_mode(wf_run)
    expected_gates = parse_gate_commands_from_run(wf_run)
    if not expected_gates:
        raise MissionError(
            "GATES_NOT_CONFIGURED",
            "未配置门禁命令（gate_commands 为空）；候选已保留，需补充门禁并运行通过后才能申请正式审阅与合并。",
        )
    valid_gates = [
        g
        for g in store.list_workflow_candidate_gates(candidate.candidate_id)
        if g.status == "valid" and g.candidate_head_sha == candidate.candidate_head_sha
    ]
    by_idx = {g.gate_index: g for g in valid_gates}
    if set(by_idx.keys()) != {int(spec["gate_index"]) for spec in expected_gates}:
        raise MissionError(
            "L2_GATE_EVIDENCE_INVALID",
            f"Candidate `{candidate.candidate_id}` lacks passing L2 gate evidence for all configured gates.",
        )

    ordered: list[WorkflowCandidateGateRecord] = []
    for spec in expected_gates:
        idx = int(spec["gate_index"])
        ev = by_idx.get(idx)
        if (
            ev is None
            or not ev.passed
            or ev.exit_code != 0
            or ev.argv_json != str(spec["argv_json"])
            or ev.argv_sha256 != str(spec["argv_sha256"])
            or ev.gate_commands_sha256 != wf_run.gate_commands_sha256
            or ev.candidate_head_sha != candidate.candidate_head_sha
            or not ev.worktree_clean_after
            or not _receipt_meets_gate_mode(ev, mode, allow_test=not require_sandboxed_gates)
        ):
            raise MissionError(
                "L2_GATE_EVIDENCE_INVALID",
                f"Gate #{idx} (`{spec.get('gate_name')}`) evidence is invalid or failed.",
            )
        q_gate = store.get_quality_gate(ev.gate_id)
        if (
            q_gate is None
            or not q_gate.passed
            or q_gate.exit_code != 0
            or q_gate.commit_sha != candidate.candidate_head_sha
            or q_gate.argv_json != str(spec["argv_json"])
            or q_gate.argv_sha256 != str(spec["argv_sha256"])
            or not q_gate.worktree_clean_after
            or not _receipt_meets_gate_mode(q_gate, mode, allow_test=not require_sandboxed_gates)
            or q_gate.sandbox_backend != ev.sandbox_backend
        ):
            raise MissionError(
                "L2_GATE_EVIDENCE_INVALID",
                f"Underlying `quality_gates` row `{ev.gate_id}` is invalid.",
            )
        ordered.append(ev)

    gate_receipt_ids_sha256 = hashlib.sha256(
        json.dumps([g.gate_evidence_id for g in ordered], separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if needs_check(wf_run, candidate):
        web = store.web_check(candidate, gate_receipt_ids_sha256)
        if web.get("status") not in ("passed", "skip"):
            raise MissionError("L2_GATE_EVIDENCE_INVALID", "当前候选尚未通过网页验收。")
    return ordered, gate_receipt_ids_sha256


CandidateReviewExecutor = Callable[
    [MissionRecord, WorkflowCandidateRecord, CommitDiffBundle, str, str, str],
    Awaitable[dict[str, Any]],
]


def _split_review_diff(text: str, limit: int = 160_000) -> list[str]:
    """Keep file boundaries where possible. Concatenation reproduces the exact committed diff."""
    parts = []
    start = 0
    while len(text) - start > limit:
        end = start + limit
        cut = text.rfind("\ndiff --git ", start + limit // 2, end)
        if cut < 0:
            cut = text.rfind("\n", start + limit // 2, end)
        stop = cut + 1 if cut >= 0 else end
        parts.append(text[start:stop])
        start = stop
    parts.append(text[start:])
    return parts


def review_timeout_s(reasoning: str, diff_chars: int, *, retry: bool = False,
                     base: float = DEFAULT_TURN_TIMEOUT_S) -> float:
    """Allow more time for deeper reasoning and larger diffs, capped at 15 minutes by default."""
    extra = 180 if reasoning in ("high", "xhigh") else 0
    extra += min(240, (diff_chars // 20_000) * 60)
    return base + extra + (180 if retry else 0)


async def run_candidate_review(
    store: NiceStore,
    mission: MissionRecord,
    wf_run: WorkflowRunRecord,
    candidate_id: str,
    *,
    reviewer_provider: str,
    reviewer_model: str,
    reasoning_level: str = "medium",
    require_sandboxed_gates: bool = True,
    lock_context: LockContext | None = None,
    agy_custom_argv: Sequence[str] | None = None,
    codex_custom_argv: Sequence[str] | None = None,
    custom_argv_by_provider: dict[str, Sequence[str]] | None = None,
    review_executor: CandidateReviewExecutor | None = None,
    approval_handler: Callable[[AdapterApprovalRequest], Awaitable[AdapterApprovalDecision]] | None = None,
    budget_manager: BudgetManager | None = None,
    timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    timeout_retry: bool = False,
    evidence_retry_context: str = "",
    on_dispatch: Callable[[], None] | None = None,
) -> WorkflowCandidateReviewRecord:
    """Review a fixed SHA range read-only; persist independently verifiable coverage and reviewer identity."""
    cand = store.get_workflow_candidate(candidate_id)
    if cand is None or cand.mission_id != mission.mission_id:
        raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")
    if cand.status not in ("active", "ready_to_merge"):
        raise MissionError("INVALID_CANDIDATE_STATUS", f"Candidate `{candidate_id}` is `{cand.status}`.")

    if not is_candidate_protected_paths_authorized(cand):
        raise MissionError(
            "PROTECTED_PATH_APPROVAL_REQUIRED",
            "该候选修改了受保护路径，尚未经过人工确认授权，无法完成正式代码审阅。",
        )

    ordered_gates, gate_ids_sha = verify_candidate_l2_evidence(
        store,
        wf_run,
        cand,
        require_sandboxed_gates=require_sandboxed_gates,
    )

    contributing = candidate_review_contributors(cand)
    if not contributing:
        raise MissionError("MISSING_CANDIDATE_PROVENANCE", "Cannot establish contributing provider(s).")
    effective_high_risk = bool(cand.is_high_risk or is_workflow_run_high_risk(wf_run))
    manual_provider = frozen_manual_review_provider(wf_run)
    eligible = compute_eligible_reviewer_providers(
        contributing, is_high_risk=effective_high_risk, manual_review_provider=manual_provider,
    )
    if reviewer_provider not in eligible:
        raise MissionError(
            "INDEPENDENT_REVIEWER_UNAVAILABLE",
            f"高风险/受保护变更要求独立审阅者且不能与贡献代码节点同源（contributing={contributing}，eligible={list(eligible)}）。候选已保留，可等待补充独立审阅条件。",
            details={"contributing_providers": contributing, "eligible_providers": list(eligible)},
        )

    repo_root = Path(mission.repo_root).resolve()
    ctx = lock_context or LockContext()
    with ctx.repo_lock(repo_root):
        target_sha_at_review = get_branch_head_sha(repo_root, mission.target_branch)

    if target_sha_at_review != cand.target_base_commit_sha:
        raise MissionError(
            "TARGET_BRANCH_MOVED_REQUIRES_REBASE",
            f"目标分支 `{mission.target_branch}` HEAD ({target_sha_at_review[:12]}) 已偏离候选基线 ({cand.target_base_commit_sha[:12]})；请先显式 Rebase 生成新候选并重跑门禁，再执行审阅。",
            details={
                "candidate_id": cand.candidate_id,
                "target_base_commit_sha": cand.target_base_commit_sha,
                "live_target_sha": target_sha_at_review,
            },
        )

    diff_bundle = await asyncio.to_thread(
        compute_commit_diff, repo_root, cand.target_base_commit_sha, cand.candidate_head_sha
    )
    allow_partial = diff_bundle.diff_truncated and reviewer_provider == manual_provider
    segmented = diff_bundle.diff_truncated and reviewer_provider != Provider.CODEX.value and not allow_partial
    parts = [diff_bundle.unified_diff]
    if segmented:
        if review_executor is not None or not diff_bundle.diff_complete:
            raise MissionError("FORMAL_REVIEW_REQUIRED", "需要支持逐段审阅的只读适配器。")
        complete = await asyncio.to_thread(
            compute_commit_diff, repo_root, cand.target_base_commit_sha, cand.candidate_head_sha,
            max_diff_chars=diff_bundle.diff_total_chars,
        )
        text = complete.unified_diff
        if (complete.diff_truncated or not complete.diff_complete or len(text) != diff_bundle.diff_total_chars
                or diff_bundle.diff_sha256 != cand.diff_sha256
                or hashlib.sha256(text.encode("utf-8")).hexdigest() != diff_bundle.diff_sha256):
            raise MissionError("FORMAL_REVIEW_REQUIRED", "完整差异与候选摘要不一致。")
        parts = _split_review_diff(text)

    binding_sha = compute_candidate_binding_snapshot_sha256(
        mission_id=mission.mission_id,
        candidate_id=cand.candidate_id,
        candidate_head_sha=cand.candidate_head_sha,
        target_base_commit_sha=cand.target_base_commit_sha,
        workflow_snapshot_sha256=wf_run.snapshot_sha256,
        plan_output_sha256=cand.plan_output_sha256,
        gate_commands_sha256=wf_run.gate_commands_sha256,
        gate_receipt_ids_sha256=gate_ids_sha,
    )

    prov_enum = Provider(reviewer_provider)
    capabilities = get_provider_spec(prov_enum).capabilities
    argv = (custom_argv_by_provider or {}).get(reviewer_provider)
    if argv is None:
        argv = {Provider.CODEX: codex_custom_argv, Provider.ANTIGRAVITY: agy_custom_argv}.get(prov_enum)
    profile = _profile_for_provider_and_model(prov_enum, reviewer_model)
    policy = StagePolicySpec(
        stage=4,
        provider=prov_enum,
        native_model=reviewer_model,
        reasoning_level=reasoning_level,
        required_permission_mode=PermissionMode.READ_ONLY,
        target_branch=mission.target_branch,
        base_commit_sha=cand.target_base_commit_sha,
    )

    first_attempt = len(store.list_workflow_candidate_reviews(cand.candidate_id)) + 1

    mode = json.loads(wf_run.snapshot_json).get("workflow", {}).get("review_mode", "standard")
    previous = []
    for prior in reversed(store.list_mission_workflow_candidate_reviews(mission.mission_id)):
        owner = store.get_workflow_candidate(prior.candidate_id)
        if not owner or owner.node_id != cand.node_id:
            continue
        receipt = store.get_review_receipt(prior.receipt_id)
        if receipt:
            try:
                previous = extract_single_json_object(receipt.verdict_raw).get("blocking_issues", [])
            except MissionError:
                pass
            break
    criteria = review_instructions(mode, previous) + web_evidence(store, cand)
    checklist = load_checklist(store, wf_run, cand)
    criteria += "\n" + review_checklist_instructions(checklist.items, optional=checklist.optional)
    if evidence_retry_context:
        criteria += "\n" + evidence_retry_context
    if segmented:
        criteria += "\n本次分段审阅只填写在本段可以判断的条目，关联证据在其他段的条目暂时省略。最终汇总后逐项核对。"

    async def review_turn(part_no: int, part: str, part_sha: str) -> tuple[str, dict[str, Any], list[AdapterEvent]]:
        turn_events: list[AdapterEvent] = []
        reservation = None
        reservation_dispatched = False
        rev_generation = int(mission.owner_generation)

        def _mark_review_dispatched() -> None:
            nonlocal reservation_dispatched
            if reservation_dispatched:
                return
            if "project_policy_id" in json.loads(wf_run.snapshot_json):
                ok, reason = store.consume_project_dispatch(
                    mission.mission_id, rev_generation, reservation.reservation_id if reservation else None,
                )
                if not ok:
                    raise MissionError(reason, f"Project policy rejected review dispatch: {reason}")
                reservation_dispatched = True
                if on_dispatch is not None:
                    on_dispatch()
                return
            if budget_manager is None or reservation is None:
                if on_dispatch is not None:
                    on_dispatch()
                reservation_dispatched = True
                return
            ok_disp, disp_reason = budget_manager.mark_dispatched(
                reservation.reservation_id, rev_generation
            )
            if not ok_disp:
                raise MissionError(
                    "STALE_MISSION_GENERATION" if disp_reason == "STALE_MISSION_GENERATION" else "BUDGET_DISPATCH_REJECTED",
                    f"Cannot dispatch candidate review reservation `{reservation.reservation_id}`: {disp_reason}",
                )
            reservation_dispatched = True
            if on_dispatch is not None:
                on_dispatch()

        if budget_manager is not None:
            existing_reviews_count = len(store.list_workflow_candidate_reviews(cand.candidate_id))
            rev_scope_key = make_budget_scope_key("candidate_review", candidate_id=cand.candidate_id)
            existing_res_attempts = [
                r.attempt_no
                for r in store.list_budget_reservations(mission.mission_id)
                if r.scope_key == rev_scope_key and r.owner_generation == rev_generation
            ]
            res_attempt_no = max(
                existing_reviews_count + 1,
                (max(existing_res_attempts) + 1) if existing_res_attempts else 1,
            )
            budget_decision = budget_manager.try_reserve(
                mission_id=mission.mission_id,
                owner_generation=rev_generation,
                scope_kind="candidate_review",
                node_id=cand.node_id,
                candidate_id=cand.candidate_id,
                attempt_no=res_attempt_no,
                provider=reviewer_provider,
                native_model=reviewer_model,
                is_final_review=True,
                eligible_review_providers=eligible,
                diff_truncated_requires_codex=diff_bundle.diff_truncated and not (allow_partial or segmented),
            )
            # P1-2: Formal candidate review shares the same controlled refresh path when Codex quota/cooldown elapsed
            if (
                not budget_decision.allowed
                and budget_decision.requires_quota_refresh
                and capabilities.supports_quota_probe
                and review_executor is None
            ):
                refresh_started_at = utc_now_iso()
                covered_cd_ids, max_covered_cd_until = store.list_active_provider_cooldown_ids(
                    reviewer_provider,
                    account_id=(budget_decision.snapshot.account_id if budget_decision.snapshot is not None else None) or None,
                    limit_id=(budget_decision.snapshot.limit_id if budget_decision.snapshot is not None else None) or None,
                )
                ref_adapter = create_adapter(prov_enum, cwd=Path(cand.worktree_path).resolve(), custom_argv=argv)
                try:
                    ref_snaps = await ref_adapter.read_rate_limits(timeout_s=5.0)
                    for s in ref_snaps:
                        store.record_provider_quota_snapshot(s)
                except Exception:
                    ref_snaps = []
                finally:
                    try:
                        await ref_adapter.close(grace_s=0.3)
                    except Exception:
                        pass
                ok_ref, _, matched_snap = budget_manager.verify_quota_refresh(
                    budget_decision.snapshot,
                    ref_snaps,
                    is_final_review=True,
                )
                if ok_ref and matched_snap is not None:
                    if covered_cd_ids:
                        store.clear_provider_cooldown(
                            reviewer_provider,
                            snapshot_ids=covered_cd_ids,
                            observed_at_or_before=refresh_started_at,
                            max_cooldown_until=max_covered_cd_until,
                            account_id=matched_snap.account_id or None,
                            limit_id=matched_snap.limit_id or None,
                        )
                    budget_decision = budget_manager.try_reserve(
                        mission_id=mission.mission_id,
                        owner_generation=rev_generation,
                        scope_kind="candidate_review",
                        node_id=cand.node_id,
                        candidate_id=cand.candidate_id,
                        attempt_no=res_attempt_no,
                        provider=reviewer_provider,
                        native_model=reviewer_model,
                        is_final_review=True,
                        eligible_review_providers=eligible,
                        diff_truncated_requires_codex=diff_bundle.diff_truncated and not (allow_partial or segmented),
                    )
            if not budget_decision.allowed:
                err_code = (
                    "STALE_MISSION_GENERATION"
                    if budget_decision.reason_code == "STALE_MISSION_GENERATION"
                    else (budget_decision.pause_reason or PAUSE_REASON_QUOTA_EXHAUSTED)
                )
                raise MissionError(
                    err_code,
                    budget_decision.message or f"Candidate review blocked by budget policy ({budget_decision.reason_code}).",
                    details=budget_decision.to_dict(),
                )
            reservation = budget_decision.reservation

        try:
            if review_executor is not None:
                _mark_review_dispatched()
                raw_out = await review_executor(
                    mission,
                    cand,
                    diff_bundle,
                    target_sha_at_review,
                    reviewer_provider,
                    reviewer_model,
                )
                raw_text = str(raw_out.get("output_text") or json.dumps(raw_out, ensure_ascii=False))
                parsed = _parse_final_review_json(
                    raw_text,
                    expected_base_sha=cand.target_base_commit_sha,
                    expected_head_sha=cand.candidate_head_sha,
                    scope_candidate_findings=True,
                )
            else:
                def _record_review_quota_snapshots(snapshots: list[ProviderQuotaSnapshotRecord]) -> None:
                    for snap in snapshots:
                        try:
                            store.record_provider_quota_snapshot(snap)
                        except Exception:
                            pass

                def _persist_review_telemetry(
                    *,
                    native_session_id: str,
                    turn_res: TurnResult | None = None,
                    rpc_error: RpcError | None = None,
                ) -> None:
                    try:
                        norm = (turn_res.normalized_usage if turn_res is not None else None) or {}
                        if turn_res is not None:
                            obs = str(norm.get("observation") or ObservationKind.UNKNOWN.value)
                            rate_limited = bool(turn_res.rate_limited)
                            err_cat = str(turn_res.error_code or "")
                            if not err_cat and turn_res.error:
                                rl_flag, cat, _ = classify_provider_error(message=turn_res.error)
                                rate_limited = rate_limited or rl_flag
                                err_cat = cat
                            dur = float(turn_res.duration_s)
                            native_turn_id = str(turn_res.native_turn_id or "")
                        elif rpc_error is not None:
                            obs = ObservationKind.UNKNOWN.value
                            rate_limited, err_cat, _ = classify_provider_error(
                                message=rpc_error.rpc_message,
                                rpc_code=rpc_error.code,
                                data=rpc_error.data,
                            )
                            dur = 0.0
                            native_turn_id = ""
                        else:
                            return
                        rev_attempt_no = reservation.attempt_no if reservation else first_attempt + part_no - 1
                        store.upsert_node_telemetry(
                            NodeTelemetryRecord(
                                id=f"tel_{uuid.uuid4().hex[:16]}",
                                mission_id=mission.mission_id,
                                owner_generation=int(mission.owner_generation),
                                scope_kind="candidate_review",
                                node_id=cand.node_id,
                                candidate_id=cand.candidate_id,
                                attempt_no=rev_attempt_no,
                                provider=reviewer_provider,
                                native_model=reviewer_model,
                                reasoning_level=reasoning_level,
                                native_session_id=native_session_id,
                                native_turn_id=native_turn_id,
                                duration_s=round(dur, 3),
                                usage_observation=obs,
                                input_tokens=norm.get("input_tokens"),
                                cached_input_tokens=norm.get("cached_input_tokens"),
                                cache_write_tokens=norm.get("cache_write_tokens"),
                                output_tokens=norm.get("output_tokens"),
                                reasoning_tokens=norm.get("reasoning_tokens"),
                                total_tokens=norm.get("total_tokens"),
                                context_window=norm.get("context_window"),
                                estimation_basis=str(norm.get("estimation_basis") or ""),
                                rate_limited=rate_limited,
                                error_category=err_cat,
                            )
                        )
                    except Exception:
                        pass

                wt_path = Path(cand.worktree_path).resolve()
                adapter = create_adapter(
                    prov_enum, cwd=wt_path, custom_argv=argv, on_rate_limits_updated=_record_review_quota_snapshots,
                )
                if segmented:
                    prompt = (
                        f"Read-only code review of candidate {cand.candidate_id}. Goal: {mission.goal}\n"
                        f"Base: {cand.target_base_commit_sha}\nHead: {cand.candidate_head_sha}\n"
                        f"Part {part_no}/{len(parts)}. Part SHA-256: {part_sha}\n"
                        "Review this entire part. For this reply full_diff_reviewed refers only to this part. "
                        "Check related code in the worktree where needed. Respond with JSON only, echo both commits "
                        "and the part digest.\n"
                        '{"verdict":"REVIEW_PASS|REVIEW_FAIL|REVIEW_BLOCK","approved":true,"blocking_issues":[],'
                        '"acceptance_results":[{"requirement":"...","status":"passed|failed|unverified","evidence":"...","verification":"..."}],'
                        '"reviewed_base_sha":"...","reviewed_head_sha":"...","part_sha256":"...","full_diff_reviewed":true}\n'
                        f"Diff part:\n{part}"
                    )
                else:
                    prompt = (
                        f"Perform READ-ONLY code review for workflow candidate {cand.candidate_id}.\n"
                        f"Mission Goal: {mission.goal}\n"
                        f"Base: {cand.target_base_commit_sha}\nHead: {cand.candidate_head_sha}\n"
                        f"Target `{mission.target_branch}` HEAD: {target_sha_at_review}\n"
                        f"Complete diff SHA-256: {diff_bundle.diff_sha256}\n"
                        f"Diff truncated: {diff_bundle.diff_truncated}\n"
                        + (
                            (
                                "Inline diff was truncated. Before returning REVIEW_PASS, you MUST run the exact read-only command:\n"
                                f"`git --no-pager diff --no-color --no-ext-diff --no-textconv {cand.target_base_commit_sha} {cand.candidate_head_sha}`\n"
                                "(do not pipe, filter, or truncate the output) to inspect the complete diff.\n"
                                "Partial inline diff preview:\n"
                            )
                            if (diff_bundle.diff_truncated and reviewer_provider == Provider.CODEX.value)
                            else (
                                "Partial inline diff (human confirmation required unless full fixed-SHA read is proven):\n"
                                if diff_bundle.diff_truncated else "Diff:\n"
                            )
                        ) + diff_bundle.unified_diff + "\n"
                        + ("For a partial-only pass, set full_diff_reviewed to false.\n" if allow_partial else "")
                        + 'Respond ONLY with JSON: {"verdict":"REVIEW_PASS|REVIEW_FAIL|REVIEW_BLOCK","approved":true,"blocking_issues":[],'
                        '"acceptance_results":[{"requirement":"...","status":"passed|failed|unverified","evidence":"...","verification":"..."}],'
                        '"reviewed_base_sha":"...","reviewed_head_sha":"...","full_diff_reviewed":true}'
                    )

                prompt = criteria + "\n" + prompt

                async def _on_ev(ev: AdapterEvent) -> None:
                    turn_events.append(ev)

                async def _on_apr(req: AdapterApprovalRequest) -> AdapterApprovalDecision:
                    if approval_handler is not None:
                        return await approval_handler(req)
                    raw_cmd = req.command or ""
                    if not raw_cmd and isinstance(req.raw_params, dict):
                        pc = req.raw_params.get("command")
                        if isinstance(pc, list):
                            raw_cmd = " ".join(str(x) for x in pc)
                        elif isinstance(pc, str):
                            raw_cmd = pc
                    if (
                        req.category == "command_execution"
                        and raw_cmd
                        and _is_exact_full_git_diff_command(
                            raw_cmd,
                            base_sha=cand.target_base_commit_sha,
                            head_sha=cand.candidate_head_sha,
                        )
                    ):
                        return AdapterApprovalDecision(
                            approved=True,
                            reason="Auto-approved exact read-only fixed-SHA git diff for truncated candidate review.",
                            decided_by="candidate_review_readonly_diff",
                        )
                    return AdapterApprovalDecision(approved=False, reason="Read-only candidate review forbids side-effect approval")

                handle = None
                try:
                    open_kwargs: dict[str, Any] = {
                        "cwd": wt_path,
                        "model_profile": profile,
                        "session_id": None,
                        "reasoning_level": reasoning_level,
                        "permission_mode": PermissionMode.READ_ONLY,
                        "stage_policy": policy,
                        "require_protocol_evidence": prov_enum in (Provider.CODEX, Provider.ANTIGRAVITY),
                    }
                    if prov_enum == Provider.ANTIGRAVITY:
                        open_kwargs["expected_repo_root"] = repo_root
                    if prov_enum == Provider.CODEX and diff_bundle.diff_truncated:
                        open_kwargs["readonly_git_diff_range"] = (
                            cand.target_base_commit_sha,
                            cand.candidate_head_sha,
                        )
                    handle = await adapter.open_session(**open_kwargs)
                    if capabilities.supports_quota_probe:
                        fresh_snaps: list[ProviderQuotaSnapshotRecord] = []
                        try:
                            fresh_snaps = await adapter.read_rate_limits(timeout_s=5.0)
                        except Exception:
                            fresh_snaps = []
                        if budget_manager is not None and fresh_snaps:
                            recheck = budget_manager.check_fresh_quota_admission(
                                reviewer_provider, fresh_snaps, is_final_review=True
                            )
                            if not recheck.allowed:
                                raise MissionError(
                                    recheck.pause_reason or PAUSE_REASON_QUOTA_EXHAUSTED,
                                    recheck.message or f"Codex pre-turn quota check rejected review ({recheck.reason_code}).",
                                    details=recheck.to_dict(),
                                )
                    try:
                        turn_res = await adapter.run_turn(
                            handle,
                            prompt,
                            on_event=_on_ev,
                            on_approval=_on_apr,
                            on_before_rpc_send=_mark_review_dispatched,
                            timeout_s=review_timeout_s(
                                reasoning_level, diff_bundle.diff_total_chars, retry=timeout_retry, base=timeout_s,
                            ),
                        )
                    except RpcError as rpc_exc:
                        _persist_review_telemetry(
                            native_session_id=handle.native_session_id if handle is not None else "",
                            rpc_error=rpc_exc,
                        )
                        if budget_manager is not None:
                            rl_flag, err_cat, retry_after_s = classify_provider_error(
                                message=rpc_exc.rpc_message,
                                rpc_code=rpc_exc.code,
                                data=rpc_exc.data,
                            )
                            if rl_flag:
                                delay_s = budget_manager.compute_backoff_delay_s(
                                    retry_index=0, retry_after_s=retry_after_s
                                )
                                budget_manager.record_rate_limit_cooldown(
                                    reviewer_provider,
                                    cooldown_until_epoch_s=time.time() + delay_s,
                                    error_category=err_cat,
                                    raw_message=rpc_exc.rpc_message,
                                )
                                if exhausted_quota(err_cat, rpc_exc.rpc_message):
                                    raise MissionError(PAUSE_REASON_QUOTA_EXHAUSTED, "审阅模型额度不足。") from rpc_exc
                        raise
                    _persist_review_telemetry(
                        native_session_id=handle.native_session_id,
                        turn_res=turn_res,
                    )
                    if turn_res.rate_limited and budget_manager is not None:
                        _, err_cat, retry_after_s = classify_provider_error(
                            error_code=turn_res.error_code,
                            message=turn_res.error,
                        )
                        delay_s = budget_manager.compute_backoff_delay_s(
                            retry_index=0, retry_after_s=retry_after_s
                        )
                        budget_manager.record_rate_limit_cooldown(
                            reviewer_provider,
                            cooldown_until_epoch_s=time.time() + delay_s,
                            error_category=turn_res.error_code or err_cat,
                            raw_message=turn_res.error or "",
                        )
                    if turn_res.rate_limited and exhausted_quota(turn_res.error_code, turn_res.error):
                        raise MissionError(PAUSE_REASON_QUOTA_EXHAUSTED, "审阅模型额度不足。")
                    if turn_res.status != "completed" or turn_res.output_incomplete or turn_res.error:
                        raise MissionError(
                            "INCOMPLETE_REVIEW_TURN",
                            f"Candidate review turn incomplete: {turn_res.error or turn_res.status}",
                        )
                    raw_text = turn_res.text
                    parsed = _parse_final_review_json(
                        raw_text,
                        expected_base_sha=cand.target_base_commit_sha,
                        expected_head_sha=cand.candidate_head_sha,
                        scope_candidate_findings=True,
                    )
                finally:
                    try:
                        await adapter.close(grace_s=0.3)
                    except Exception:
                        pass
        finally:
            if budget_manager is not None and reservation is not None:
                try:
                    if reservation_dispatched:
                        budget_manager.settle(reservation.reservation_id, rev_generation)
                    else:
                        budget_manager.refund_if_undispatched(reservation.reservation_id, rev_generation)
                except Exception:
                    pass

        return raw_text, parsed, turn_events

    part_digests = []
    collected = {key: [] for key in ("blocking_issues", "suggestions", "unverified", "acceptance_criteria",
                                     "resolved_ids", "acceptance_results")}
    failures = []
    for index, part in enumerate(parts, 1):
        digest = hashlib.sha256(part.encode("utf-8")).hexdigest()
        raw_text, parsed, turn_events = await review_turn(index, part, digest)
        if segmented:
            for key in collected:
                collected[key].extend(parsed.get(key, []))
            if not parsed["approved"]:
                failures.append(parsed)
                if parsed["verdict"] == "REVIEW_BLOCK":
                    break
            if not parsed["full_diff_reviewed"] or extract_single_json_object(raw_text).get("part_sha256") != digest:
                raise MissionError("FORMAL_REVIEW_REQUIRED", f"第 {index} 段审阅未确认完整内容或摘要不匹配。")
            part_digests.append(digest)

    if segmented:
        parsed = {**(failures[-1] if failures else parsed), **collected}
    parsed = enforce_checklist(parsed, checklist)
    if segmented:
        raw_text = json.dumps(parsed, ensure_ascii=False)
    full_reviewed = bool(parsed["approved"] and parsed["full_diff_reviewed"])
    if parsed["approved"] and diff_bundle.diff_truncated:
        proven = segmented and len(part_digests) == len(parts)
        if reviewer_provider == Provider.CODEX.value and review_executor is None:
            proven, proof_reason = _verify_fixed_sha_full_diff_read(turn_events, diff_bundle=diff_bundle)
            if not proven and not allow_partial:
                parsed.update(verdict="REVIEW_BLOCK", approved=False,
                              blocking_issues=[f"Full diff proof missing: {proof_reason}"])
        full_reviewed = full_reviewed and proven
    if parsed["approved"] and (not diff_bundle.diff_complete or not (full_reviewed or allow_partial)):
        raise MissionError("FORMAL_REVIEW_REQUIRED", "A complete fixed-SHA diff review is required.")
    verdict_norm = "approved" if parsed["approved"] else (
        "needs_human" if parsed["verdict"] == "REVIEW_BLOCK" else "changes_requested"
    )
    review_prefix = ("wfrev_full_" if full_reviewed else "wfrev_partial_") if diff_bundle.diff_truncated else "wfrev_"
    if segmented and full_reviewed:
        review_prefix = "wfrev_parts_"
    receipt_id = f"rcpt_{uuid.uuid4().hex[:12]}"
    task_id = f"wfc_{cand.candidate_id}"

    receipt = ReviewReceipt(
        receipt_id=receipt_id,
        task_id=task_id,
        review_run_id=f"{review_prefix}{uuid.uuid4().hex[:8]}",
        handoff_id=f"wfh_{cand.candidate_id}",
        base_commit_sha=cand.target_base_commit_sha,
        candidate_head_sha=cand.candidate_head_sha,
        target_base_commit_sha=target_sha_at_review,
        diff_sha256=diff_bundle.diff_sha256,
        diff_complete=diff_bundle.diff_complete,
        diff_truncated=diff_bundle.diff_truncated,
        full_diff_reviewed=full_reviewed,
        reviewer_profile=profile,
        verdict=parsed["verdict"],
        verdict_raw=review_record(raw_text, parsed),
        gate_ids=tuple(g.gate_id for g in ordered_gates),
        status="valid" if parsed["approved"] else "rejected",
    )
    store.create_review_receipt(receipt)

    ev = WorkflowCandidateReviewRecord(
        evidence_id=f"wcr_{uuid.uuid4().hex[:12]}",
        mission_id=mission.mission_id,
        candidate_id=cand.candidate_id,
        receipt_id=receipt_id,
        task_id=task_id,
        binding_snapshot_sha256=binding_sha,
        target_base_commit_sha=cand.target_base_commit_sha,
        candidate_head_sha=cand.candidate_head_sha,
        target_branch=mission.target_branch,
        target_head_sha_at_review=target_sha_at_review,
        diff_sha256=diff_bundle.diff_sha256,
        gate_commands_sha256=wf_run.gate_commands_sha256,
        gate_receipt_ids_sha256=gate_ids_sha,
        reviewer_provider=reviewer_provider,
        reviewer_model=reviewer_model,
        reviewer_spec_json=json.dumps({
            **policy.to_dict(), "same_provider_review": reviewer_provider in contributing,
            "diff_truncated": diff_bundle.diff_truncated and not full_reviewed,
            **({"part_sha256": part_digests, "part_count": len(parts)} if segmented else {}),
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        verdict=verdict_norm,
        full_diff_reviewed=full_reviewed,
        status="valid",
    )
    store.add_workflow_candidate_review(ev)
    if verdict_norm == "approved" and is_workflow_run_policy_deliverable(wf_run):
        store.update_workflow_candidate(cand.candidate_id, status="ready_to_merge")
    return ev


def rebase_workflow_candidate(
    store: NiceStore,
    workspace_manager: WorkspaceManager,
    mission: MissionRecord,
    wf_run: WorkflowRunRecord,
    candidate_id: str,
    *,
    managed_worktree_root: Path | None = None,
    lock_context: LockContext | None = None,
) -> WorkflowCandidateRecord:
    """Explicitly rebase an active/ready candidate onto current `target_branch` creating a NEW candidate version."""
    old = store.get_workflow_candidate(candidate_id)
    if old is None or old.mission_id != mission.mission_id:
        raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")
    if old.status not in ("active", "ready_to_merge"):
        raise MissionError("INVALID_CANDIDATE_STATUS", f"Candidate `{candidate_id}` status is `{old.status}`.")

    repo = Path(mission.repo_root).resolve()
    wt = Path(old.worktree_path).resolve()
    ctx = lock_context or LockContext()
    new_target_sha, new_head_sha = workspace_manager.rebase_candidate(
        repo,
        wt,
        target_branch=mission.target_branch,
        expected_repo_root=repo,
        managed_worktree_root=managed_worktree_root or (repo / ".nice" / "worktrees"),
        lock_context=ctx,
    )

    analysis = inspect_candidate_range(
        repo,
        new_target_sha,
        new_head_sha,
        mission_goal=mission.goal,
    )
    new_id = f"cand_{uuid.uuid4().hex[:12]}"
    new_rec = WorkflowCandidateRecord(
        candidate_id=new_id,
        mission_id=old.mission_id,
        node_id=old.node_id,
        attempt_no=old.attempt_no,
        version_no=old.version_no + 1,
        supersedes_candidate_id=old.candidate_id,
        branch_name=old.branch_name,
        worktree_path=old.worktree_path,
        target_base_commit_sha=new_target_sha,
        worktree_start_commit_sha=new_target_sha,
        candidate_head_sha=new_head_sha,
        diff_sha256=analysis.diff_bundle.diff_sha256,
        has_code_changes=analysis.has_code_changes,
        files_changed_json=json.dumps(list(analysis.files_changed), ensure_ascii=False),
        protected_paths_touched_json=json.dumps(list(analysis.all_protected_touched), ensure_ascii=False),
        is_high_risk=old.is_high_risk or analysis.is_high_risk,
        contributing_providers_json=old.contributing_providers_json,
        parent_candidate_ids_json=old.parent_candidate_ids_json,
        plan_output_sha256=old.plan_output_sha256,
        gate_commands_json=wf_run.gate_commands_json,
        gate_commands_sha256=wf_run.gate_commands_sha256,
        protected_auth_sha256="",
        status="active",
    )
    return store.create_superseding_workflow_candidate(
        old.candidate_id,
        new_rec,
        invalidation_reason=f"候选已 Rebase 到目标分支 `{mission.target_branch}` ({new_target_sha[:12]})",
    )
