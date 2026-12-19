"""Pure-stdlib NDJSON Mission Studio Workflow Worker (`python -s -E nice/desktop_workflow_worker.py`).

Security & concurrency architecture:
- No environment-variable DB path override; custom test DB path is ONLY allowed via `--unsafe-test-db <path>`.
- Authoritative DB path derives deterministically from canonical `<git-common-dir>`:
  `<state_root>/<sha256(canonical_common_dir)>/nice.db`.
- Separated control queue vs bounded display event queue so stdout backpressure or flooding never
  stalls `resolve_approval`, `execute_merge_decision`, `cancel_mission`, or `shutdown_graceful`.
- Deterministic `mock_mode` driver runs real Git worktrees, real commits, real `-z` diff checks,
  real L1–L4 SQLite evidence, and real dual-ref atomic merges for Electron E2E smoke testing.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any, Awaitable, Callable, Sequence
import uuid

# Support `python -s -E .../nice/desktop_workflow_worker.py` without PYTHONPATH
_THIS_FILE = Path(__file__).resolve()
_REPO_PARENT = str(_THIS_FILE.parent.parent)
if _REPO_PARENT not in sys.path:
    sys.path.insert(0, _REPO_PARENT)

from nice.adapters.base import (
    DatabaseProbeError,
    LockContendedError,
    MergeOutcomeUnknownError,
    MergePreconditionError,
    MissionError,
    NiceError,
    UnsupportedSchemaVersionError,
)
from nice.adapters.registry import ACTIVE_PROVIDERS, create_adapter, get_provider_spec
from nice.config import PermissionMode, Provider
from nice.core.approval import ApprovalBroker
from nice.core.acceptance import build_acceptance
from nice.core.candidate_acceptance import candidate_checklist, enforce_checklist, load_checklist, mock_results
from nice.core.rework import ledger, limits
from nice.core.web_preview import WebPreviews, screenshot_path
from nice.core.project_context import input_context, input_summary, project_notes
from nice.core.workflow_changes import continuation, request_text, with_requirements
from nice.core.iteration import iteration_summary, prepare_iteration
from nice.core.version_compare import version_file_changes
from nice.core.discovery import discover_provider_capabilities
from nice.core.models import (
    ApprovalRecord,
    ApprovalStatus,
    ApprovalType,
    MissionRecord,
    RiskLevel,
    StagePolicySpec,
    WorkflowCandidateGateRecord,
    WorkflowCandidateReviewRecord,
    WorkflowMergeAuthorizationRecord,
)
from nice.core.project_policy import (
    build_signed_project_policy,
    is_policy_currently_valid,
    compute_repo_common_dir_sha256,
    serialize_project_policy,
)
from nice.core.quality_gate import QualityGateRunner, normalize_gate_commands, probe_gate_environment
from nice.core.scrubbing import scrub_secret_text
from nice.core.store import NiceStore
from nice.core.workflow_candidates import (
    authorize_candidate_protected_paths,
    compute_candidate_binding_snapshot_sha256,
    build_sanitized_gate_failure_summary,
    candidate_review_warnings,
    frozen_manual_review_provider,
    compute_eligible_reviewer_providers,
    get_candidate_diff_paginated,
    is_candidate_protected_paths_authorized,
    parse_gate_commands_from_run,
    rebase_workflow_candidate,
    run_candidate_gates,
    run_candidate_review,
    verify_candidate_l2_evidence,
    workflow_gate_source,
)
from nice.core.workflow_graph import (
    apply_pause_after_plan_to_graph,
    build_default_four_stage_workflow,
    pick_adaptive_stage_models,
    has_conflicting_stage_models,
    parse_and_validate_workflow_graph,
)
from nice.core.workflow_policy import _matches_same_live_owner, _profile_for_provider_and_model
from nice.core.workflow_planner import (
    MAX_PLANNER_GENERATION_CALLS,
    OnDemandDagGenerationResult,
    PlannerCancelledCleanupError,
    choose_planner_model,
    generate_workflow_dag_on_demand,
    is_auto_route_enabled,
    route_workflow_template,
    validate_pause_after_plan_requirement,
)
from nice.core.workflow_scheduler import WorkflowDagScheduler
from nice.core.workspace import (
    LockContext,
    WorkspaceManager,
    capture_git_snapshot,
    get_branch_head_sha,
    list_commit_diff_changes_nul,
    resolve_git_common_dir,
    verify_safe_git_context,
)
from nice.runtime.process import get_process_create_time_ns, probe_process_identity

MAX_FRAME_BYTES = 1024 * 1024
_MODEL_DISCOVERY_TIMEOUT_S = 25.0
_MODEL_DISCOVERY_CLEANUP_GRACE_S = 2.0


def _read_legacy_mission_steps(db_path: Path, mission_id: str) -> list[dict[str, Any]]:
    """Read-only fallback for pre-0.3.0 databases that still contain a `mission_steps` table."""
    if not db_path.exists():
        return []
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mission_steps'"
        ).fetchone()
        if not has_tbl:
            return []
        rows = conn.execute(
            """
            SELECT step_id, stage, round_no, provider, native_model, reasoning_level,
                   status, started_at, ended_at
            FROM mission_steps
            WHERE mission_id = ?
            ORDER BY rowid ASC
            """,
            (mission_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for sr in rows:
            out.append(
                {
                    "step_id": str(sr["step_id"]),
                    "stage": int(sr["stage"] or 0),
                    "round_no": int(sr["round_no"] or 1),
                    "provider": scrub_secret_text(str(sr["provider"] or ""))[:40],
                    "native_model": scrub_secret_text(str(sr["native_model"] or ""))[:80],
                    "reasoning_level": scrub_secret_text(str(sr["reasoning_level"] or ""))[:32],
                    "status": scrub_secret_text(str(sr["status"] or ""))[:32],
                    "started_at": str(sr["started_at"] or ""),
                    "ended_at": str(sr["ended_at"] or ""),
                }
            )
        return out
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()
_CONTROL_QUEUE_MAX = 512
_DISPLAY_QUEUE_MAX = 256
_DEFAULT_STDOUT_WRITE_STALL_TIMEOUT_S = 15.0


def _confirm_project_policy_native(repo_root: Path, policy: Any) -> bool:
    """Consent comes from the OS interaction, never from caller-controlled RPC fields."""
    if os.name != "nt":
        return False
    import ctypes
    terms = {
        "workspace": str(repo_root), "branch": policy.target_branch,
        "write_globs": json.loads(policy.allowed_write_globs_json),
        "gate_argv": [g["argv"] for g in json.loads(policy.frozen_gate_commands_json)],
        "shell_auto_approval": False, "inactive_command_prefixes": json.loads(policy.allowed_command_prefixes_json),
        "network": False,
        "local_auto_merge": policy.auto_merge_local, "calls": policy.max_calls_per_mission,
        "concurrency": policy.max_concurrency, "expires_utc": policy.expires_at,
    }
    # Quote each value unambiguously; do not truncate long or layout-confusing terms.
    import unicodedata
    terms_text = json.dumps(terms, ensure_ascii=False, indent=2)
    if len(terms_text) > 3800 or any(unicodedata.category(c) in {"Cf", "Zl", "Zp"} for c in terms_text):
        return False
    return ctypes.windll.user32.MessageBoxW(
        None, "只对以下仓库和条款启用预授权？只有列出的文件写入可自动批准；命令仍须人工确认。\n\n" + terms_text,
        "Nice：签署项目预授权", 0x00000004 | 0x00000030 | 0x00000100,
    ) == 6


class WorkerProtocolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _default_state_root() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return (base / "Nice" / "missions").resolve()
    return (Path.home() / ".local" / "share" / "nice" / "missions").resolve()


def derive_authoritative_db_path(repo_root: Path | str, *, state_root: Path | str | None = None) -> tuple[Path, Path, str]:
    """Return `(common_dir, db_path, repo_id)` deterministically from canonical `<git-common-dir>`."""
    common_dir = resolve_git_common_dir(repo_root)
    repo_hash = hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()
    root = Path(state_root).resolve() if state_root else _default_state_root()
    db_path = (root / repo_hash[:24] / "nice.db").resolve()
    return common_dir, db_path, repo_hash[:16]


_INT_TO_STAGE_ID: dict[int, str] = {
    1: "plan",
    2: "plan_review",
    3: "implement",
    4: "code_review",
}

_STAGE_ID_TO_INT: dict[str, int] = {
    "plan": 1,
    "1": 1,
    "plan_review": 2,
    "2": 2,
    "implement": 3,
    "3": 3,
    "code_review": 4,
    "final_review": 4,
    "4": 4,
}


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _build_electron_summary(
    mission: MissionRecord,
    *,
    has_pending_approval: bool,
    workflow_is_dag: bool,
    workspace_handle: str = "",
) -> dict[str, Any]:
    cur_stage_num = int(mission.current_stage or 1)
    cur_stage_id = _INT_TO_STAGE_ID.get(cur_stage_num, "plan")
    ui_status = mission.status
    if has_pending_approval and ui_status not in ("cancelled", "failed", "completed"):
        ui_status = "awaiting_approval"

    return {
        "mission_handle": mission.mission_id,
        "mission_id": mission.mission_id,
        "workspace_handle": workspace_handle,
        "goal": mission.goal,
        "status": ui_status,
        "current_stage": cur_stage_id,
        "owner_generation": int(mission.owner_generation),
        "pause_reason": mission.pause_reason or None,
        "target_branch": mission.target_branch,
        "base_commit_sha": mission.base_commit_sha,
        "canonical_plan_sha256": mission.canonical_plan_sha256 or None,
        "plan_summary": None,
        "created_at": mission.created_at,
        "updated_at": mission.updated_at,
        "workflow_is_dag": workflow_is_dag,
    }


def _compact_input_sources_for_dto(
    raw_sources: Any,
    *,
    drop_source_output_text: bool,
) -> list[dict[str, Any]]:
    if not isinstance(raw_sources, list):
        return []
    out: list[dict[str, Any]] = []
    for src in raw_sources:
        if not isinstance(src, dict):
            continue
        item = dict(src)
        item.pop("planned_requirements", None)
        orig_text = str(item.get("output_text") or "")
        if "output_char_count" not in item:
            item["output_char_count"] = len(orig_text)
        if drop_source_output_text:
            item.pop("output_text", None)
            if orig_text:
                item["output_truncated"] = True
        out.append(item)
    return out


def _serialize_workflow_node_run_dto(
    nr: Any,
    *,
    output_char_cap: int | None,
    drop_source_output_text: bool,
    compact_output_json: bool,
) -> dict[str, Any]:
    full_output = str(nr.output_text or "")
    total_chars = len(full_output)
    truncated = False
    preview_text = full_output
    if output_char_cap is not None and total_chars > output_char_cap:
        preview_text = full_output[:output_char_cap]
        truncated = True

    parsed_sources = _safe_json_loads(nr.input_sources_json, [])
    parsed_output_json = _safe_json_loads(nr.output_json, {})
    if compact_output_json and isinstance(parsed_output_json, dict):
        dumped_oj = json.dumps(parsed_output_json, separators=(",", ":"), ensure_ascii=False)
        if len(dumped_oj) > 2048:
            parsed_output_json = {
                **({"acceptance_criteria": parsed_output_json["acceptance_criteria"]}
                   if nr.kind == "plan" and "acceptance_criteria" in parsed_output_json else {}),
                "summary": scrub_secret_text(str(parsed_output_json.get("summary") or ""), max_len=512),
                "truncated": True,
            }

    return {
        "id": nr.id,
        "mission_id": nr.mission_id,
        "node_id": nr.node_id,
        "kind": nr.kind,
        "title": nr.title,
        "attempt_no": int(nr.attempt_no),
        "status": nr.status,
        "review_verdict": nr.review_verdict,
        "provider": nr.provider,
        "native_model": nr.native_model,
        "reasoning_level": nr.reasoning_level,
        "input_sources": _compact_input_sources_for_dto(
            parsed_sources,
            drop_source_output_text=drop_source_output_text,
        ),
        "output_text": preview_text,
        "output_char_count": total_chars,
        "output_truncated": truncated,
        "output_json": parsed_output_json,
        "error_code": nr.error_code,
        "error_message": nr.error_message,
        "worktree_path": nr.worktree_path,
        "candidate_branch": nr.candidate_branch,
        "target_base_commit_sha": nr.target_base_commit_sha,
        "worktree_start_commit_sha": nr.worktree_start_commit_sha,
        "candidate_id": nr.candidate_id,
        "candidate_head_sha": nr.candidate_head_sha,
        "parent_candidate_ids": _safe_json_loads(nr.parent_candidate_ids_json, []),
        "conflict_info": _safe_json_loads(nr.conflict_info_json, {}),
        "started_at": nr.started_at,
        "ended_at": nr.ended_at,
    }


def _group_by_candidate_id[
    T: WorkflowCandidateGateRecord | WorkflowCandidateReviewRecord | WorkflowMergeAuthorizationRecord
](rows: Sequence[T]) -> dict[str, list[T]]:
    """Index display receipts without changing the store's order within a candidate."""
    groups: dict[str, list[T]] = {}
    for row in rows:
        groups.setdefault(row.candidate_id, []).append(row)
    return groups


def _serialize_workflow_candidates_dto(
    store: NiceStore,
    mission: MissionRecord,
    wf_run: Any,
    *,
    node_runs: Sequence[Any] = (),
) -> list[dict[str, Any]]:
    cands = store.list_workflow_candidates(mission.mission_id)
    node_runs_by_cand: dict[str, Any] = {}
    for nr in node_runs:
        cid = getattr(nr, "candidate_id", None)
        if cid:
            prev = node_runs_by_cand.get(cid)
            if prev is None or int(getattr(nr, "attempt_no", 0)) >= int(getattr(prev, "attempt_no", 0)):
                node_runs_by_cand[cid] = nr
    gates_by_candidate = _group_by_candidate_id(store.list_mission_workflow_candidate_gates(mission.mission_id))
    reviews_by_candidate = _group_by_candidate_id(
        store.list_mission_workflow_candidate_reviews(mission.mission_id)
    )
    all_auths = store.list_workflow_merge_authorizations(mission.mission_id)
    auths_by_candidate = _group_by_candidate_id(all_auths)
    mission_has_inflight_merge = any(a.status in ("executing_git", "ref_landed") for a in all_auths)
    gate_cmds = parse_gate_commands_from_run(wf_run)
    snapshot = _safe_json_loads(wf_run.snapshot_json, {})
    delivery_mode = snapshot.get("workflow", {}).get("delivery_mode")
    web_checks = store.mission_web_checks(mission.mission_id) if snapshot.get("web_acceptance") else {}
    if snapshot.get("require_acceptance") and not node_runs:
        node_runs = store.list_workflow_node_runs(mission.mission_id)
    writers = {(row.node_id, row.attempt_no): row for row in node_runs if row.kind == "execute"}
    requests = store.workflow_requirements(mission.mission_id) if snapshot.get("change_targets") else []

    out: list[dict[str, Any]] = []
    for c in cands:
        files_changed = _safe_json_loads(c.files_changed_json, [])
        protected_touched = _safe_json_loads(c.protected_paths_touched_json, [])
        contributing = _safe_json_loads(c.contributing_providers_json, [])
        parent_ids = _safe_json_loads(c.parent_candidate_ids_json, [])
        protected_authorized = is_candidate_protected_paths_authorized(c)
        eligible_reviewers = list(
            compute_eligible_reviewer_providers(contributing, is_high_risk=c.is_high_risk, manual_review_provider=frozen_manual_review_provider(wf_run))
        )

        c_gates = gates_by_candidate.get(c.candidate_id, [])
        c_revs = reviews_by_candidate.get(c.candidate_id, [])
        c_auths = auths_by_candidate.get(c.candidate_id, [])

        current_evidence = {
            g.gate_index: g for g in c_gates if g.status == "valid"
            and g.candidate_head_sha == c.candidate_head_sha and g.gate_commands_sha256 == wf_run.gate_commands_sha256
        }
        gate_failure = _gate_failure_projection(store, list(current_evidence.values()))
        cand_nr = node_runs_by_cand.get(c.candidate_id)
        cand_nr_out = _safe_json_loads(cand_nr.output_json, {}) if cand_nr is not None else {}
        auto_gate_det = cand_nr_out.get("auto_gate_detection") if isinstance(cand_nr_out, dict) else None
        if not isinstance(auto_gate_det, dict):
            auto_gate_det = None
        if gate_failure is None and cand_nr is not None and not current_evidence:
            if cand_nr.error_code in ("AUTO_GATE_ENV_UNSUPPORTED", "AUTO_GATE_NO_TESTS_FOUND"):
                gate_failure = {
                    "error_code": cand_nr.error_code,
                    "category": str(cand_nr_out.get("l2_failure_category") or "environment_or_infra_failure"),
                    "reason": str(cand_nr_out.get("l2_failure_reason") or cand_nr.error_code.lower()),
                    "summary": str(cand_nr_out.get("l2_failure_summary") or cand_nr.error_message or ""),
                }
        web = {}
        if web_checks and current_evidence:
            gate_keys = [current_evidence[idx].gate_evidence_id for idx in sorted(current_evidence)]
            current_sha = hashlib.sha256(json.dumps(gate_keys, separators=(",", ":")).encode()).hexdigest()
            web = web_checks.get((c.candidate_id, c.candidate_head_sha, current_sha), {})
        if web.get("status") in ("failed", "unknown") and not gate_failure:
            gate_failure = _web_failure_projection(web)
        gates_configured = bool(gate_cmds)
        gates_passed = False
        gate_ids_sha = ""
        try:
            _, gate_ids_sha = verify_candidate_l2_evidence(
                store,
                wf_run,
                c,
                require_sandboxed_gates=not bool(_safe_json_loads(wf_run.snapshot_json, {}).get("mock_mode")),
            )
            gates_passed = True
        except MissionError:
            gates_passed = False

        valid_rev = None
        newest_bound = None
        bound_details = {}
        b_sha = ""
        if gates_passed:
            b_sha = compute_candidate_binding_snapshot_sha256(
                mission_id=mission.mission_id,
                candidate_id=c.candidate_id,
                candidate_head_sha=c.candidate_head_sha,
                target_base_commit_sha=c.target_base_commit_sha,
                workflow_snapshot_sha256=wf_run.snapshot_sha256,
                plan_output_sha256=c.plan_output_sha256,
                gate_commands_sha256=wf_run.gate_commands_sha256,
                gate_receipt_ids_sha256=gate_ids_sha,
            )
            newest_bound = next((r for r in reversed(c_revs) if (
                r.status == "valid" and not r.invalidation_reason and r.binding_snapshot_sha256 == b_sha
                and r.candidate_head_sha == c.candidate_head_sha
                and r.target_base_commit_sha == c.target_base_commit_sha
                and r.target_head_sha_at_review == c.target_base_commit_sha
                and r.diff_sha256 == c.diff_sha256 and r.gate_commands_sha256 == wf_run.gate_commands_sha256
                and r.gate_receipt_ids_sha256 == gate_ids_sha)), None)
            if newest_bound and newest_bound.verdict == "approved" and newest_bound.reviewer_provider in eligible_reviewers:
                valid_rev = newest_bound

        has_inflight_auth = any(a.status in ("executing_git", "ref_landed") for a in c_auths)
        ready_to_merge = bool(
            delivery_mode != "candidate"
            and (delivery_mode != "competition" or wf_run.status == "completed")
            and not mission_has_inflight_merge
            and not has_inflight_auth
            and c.status in ("active", "ready_to_merge")
            and c.has_code_changes
            and protected_authorized
            and gates_configured
            and gates_passed
            and valid_rev is not None
        )
        def review_meta(r: WorkflowCandidateReviewRecord) -> dict[str, Any]:
            receipt = store.get_review_receipt(r.receipt_id)
            meta: dict[str, Any] = dict(candidate_review_warnings(c, r, receipt))
            raw_verdict = getattr(receipt, "verdict_raw", None) if receipt is not None else None
            if isinstance(raw_verdict, str) and raw_verdict.strip():
                issues: list[str] = []
                try:
                    from nice.core.workflow_policy import extract_single_json_object

                    parsed_rv = extract_single_json_object(raw_verdict)
                    if r is newest_bound:
                        bound_details.update(parsed_rv)
                    for field in ("suggestions", "unverified", "resolved_ids"):
                        if isinstance(parsed_rv.get(field), list):
                            meta[field] = [scrub_secret_text(str(v), max_len=400) for v in parsed_rv[field][:20]]
                    raw_issues = parsed_rv.get("blocking_issues") or parsed_rv.get("findings")
                    if isinstance(raw_issues, list):
                        for item in raw_issues[:10]:
                            if isinstance(item, str) and item.strip():
                                issues.append(scrub_secret_text(item.strip(), max_len=400))
                            elif isinstance(item, dict):
                                txt = str(item.get("issue") or item.get("detail") or item.get("title") or item.get("message") or "").strip()
                                if txt and item.get("id"):
                                    txt = f"{item['id']} · {txt}"
                                if txt and item.get("recommended_fix"):
                                    txt += f" 建议：{item['recommended_fix']}"
                                if txt:
                                    issues.append(scrub_secret_text(txt, max_len=400))
                except Exception:
                    pass
                if issues:
                    meta["blocking_issues"] = issues
                elif r is newest_bound and bound_details.get("acceptance_results"):
                    meta["verdict_summary"] = scrub_secret_text(bound_details.get("summary", ""), max_len=600)
                else:
                    meta["verdict_summary"] = scrub_secret_text(raw_verdict.strip(), max_len=600)
            return meta

        meta_by_receipt = {r.receipt_id: review_meta(r) for r in c_revs}
        checklist = candidate_checklist(snapshot, mission.goal, c, writers.get((c.node_id, c.attempt_no)), requests)
        acceptance = build_acceptance(goals=checklist.goals, criteria=checklist.criteria, review=bound_details,
                                      web=web, historical=checklist.historical)
        if ready_to_merge and checklist.historical:
            ready_to_merge = enforce_checklist({**bound_details, "approved": True}, checklist)["approved"]
        active_flags = (
            {
                "same_provider_review": bool(meta_by_receipt[valid_rev.receipt_id].get("same_provider_review")),
                "diff_truncated": bool(meta_by_receipt[valid_rev.receipt_id].get("diff_truncated")),
            }
            if valid_rev
            else {}
        )
        pending_merge_dto: dict[str, Any] | None = None
        if ready_to_merge and valid_rev is not None:
            pending_merge_dto = {
                **active_flags,
                "mission_id": mission.mission_id,
                "candidate_id": c.candidate_id,
                "owner_generation": int(mission.owner_generation),
                "receipt_id": valid_rev.receipt_id,
                "binding_snapshot_sha256": b_sha,
                "workflow_snapshot_sha256": wf_run.snapshot_sha256,
                "plan_output_sha256": c.plan_output_sha256,
                "target_base_commit_sha": c.target_base_commit_sha,
                "candidate_ref": f"refs/heads/{c.branch_name}",
                "reviewed_candidate_sha": c.candidate_head_sha,
                "target_ref": f"refs/heads/{mission.target_branch}",
                "old_target_sha": valid_rev.target_head_sha_at_review,
                "diff_sha256": valid_rev.diff_sha256,
                "gate_receipt_ids_sha256": valid_rev.gate_receipt_ids_sha256,
                "protected_paths_touched": protected_touched,
            }

        out.append(
            {
                "candidate_id": c.candidate_id,
                "mission_id": c.mission_id,
                "node_id": c.node_id,
                "attempt_no": int(c.attempt_no),
                "version_no": int(c.version_no),
                "supersedes_candidate_id": c.supersedes_candidate_id,
                "branch_name": c.branch_name,
                "worktree_path": c.worktree_path,
                "target_base_commit_sha": c.target_base_commit_sha,
                "worktree_start_commit_sha": c.worktree_start_commit_sha,
                "candidate_head_sha": c.candidate_head_sha,
                "diff_sha256": c.diff_sha256,
                "plan_output_sha256": c.plan_output_sha256,
                "has_code_changes": bool(c.has_code_changes),
                "files_changed": files_changed,
                "acceptance": acceptance,
                **({"web": web} if web and web["status"] != "skip" else {}),
                "protected_paths_touched": protected_touched,
                "protected_authorized": protected_authorized,
                "is_high_risk": bool(c.is_high_risk),
                "contributing_providers": contributing,
                **active_flags,
                "eligible_reviewer_providers": eligible_reviewers,
                "parent_candidate_ids": parent_ids,
                "gates_configured": gates_configured,
                "gates_passed": gates_passed,
                "gate_failure": gate_failure,
                **({"auto_gate_detection": auto_gate_det} if auto_gate_det is not None else {}),
                "gates": [
                    {
                        **asdict(g),
                        "argv": _safe_json_loads(g.argv_json, []),
                    }
                    for g in c_gates
                ],
                "reviews": [{**asdict(r), **meta_by_receipt[r.receipt_id]} for r in c_revs],
                "merge_authorizations": [asdict(a) for a in c_auths],
                "has_inflight_merge": has_inflight_auth,
                "ready_to_merge": ready_to_merge,
                "pending_merge_confirmation": pending_merge_dto,
                "status": c.status,
                "created_at": c.created_at,
                "updated_at": c.updated_at,
            }
        )
    return out


def _fit_bundle_to_frame_budget(bundle: dict[str, Any], *, max_bytes: int = MAX_FRAME_BYTES - 65_536) -> dict[str, Any]:
    """Keep the current approval and status ahead of optional history and output previews."""
    encoded_len = len(json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    if encoded_len <= max_bytes:
        return bundle

    if bundle.get("approvals"):
        bundle["approvals"] = []
        bundle["approvals_truncated"] = True
        if len(json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= max_bytes:
            return bundle

    wf = bundle.get("workflow_run")
    if isinstance(wf, dict) and isinstance(wf.get("nodes"), list):
        nodes = wf["nodes"]
        for cap in (2000, 512, 128, 0):
            for nr in nodes:
                if not isinstance(nr, dict):
                    continue
                txt = str(nr.get("output_text") or "")
                nr["output_char_count"] = int(nr.get("output_char_count") or len(txt))
                if len(txt) > cap:
                    nr["output_text"] = txt[:cap]
                    nr["output_truncated"] = True
                if isinstance(nr.get("input_sources"), list):
                    for src in nr["input_sources"]:
                        if isinstance(src, dict) and "output_text" in src:
                            src.pop("output_text", None)
                            src["output_truncated"] = True
                if cap <= 512 and isinstance(nr.get("output_json"), dict):
                    summary = str(nr["output_json"].get("summary") or "")[:240]
                    planned = nr["output_json"].get("acceptance_criteria") if nr.get("kind") == "plan" else None
                    nr["output_json"] = {"summary": summary, "truncated": True} if summary else {}
                    if planned and cap:
                        nr["output_json"]["acceptance_criteria"] = planned
            encoded_len = len(json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if encoded_len <= max_bytes:
                return bundle

    if bundle.get("events"):
        bundle["events"] = bundle["events"][-30:]
        if len(json.dumps(bundle, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > max_bytes:
            for event in bundle["events"]:
                event["payload"] = {}
    return bundle


def _web_failure_projection(report: dict) -> dict[str, str]:
    failed = report.get("status") == "failed"
    return {
        "error_code": "QUALITY_GATE_CODE_FAILURE" if failed else "QUALITY_GATE_INFRA_FAILURE",
        "category": "code_test_failure" if failed else "environment_or_infra_failure",
        "reason": "web_acceptance", "summary": "、".join(report["errors"]),
    }


def _gate_failure_projection(store: NiceStore, rows: list[Any]) -> dict[str, str] | None:
    if not any(not row.passed for row in rows):
        return None
    category, reason, summary = build_sanitized_gate_failure_summary(store, rows)
    return {"error_code": "QUALITY_GATE_CODE_FAILURE" if category == "code_test_failure" else "QUALITY_GATE_INFRA_FAILURE",
            "category": category, "reason": reason, "summary": summary}


def _serialize_mission_bundle(
    store: NiceStore,
    mission_id: str,
    *,
    since_seq: int = 0,
    events_limit: int = 200,
    workspace_handle: str = "",
    compact_workflow_outputs: bool = False,
    include_approval_history: bool = False,
) -> dict[str, Any]:
    with store.read_snapshot():
        bundle = _read_mission_bundle(
            store, mission_id, since_seq, events_limit, workspace_handle, compact_workflow_outputs,
            include_approval_history,
        )
    return _fit_bundle_to_frame_budget(bundle)


def _read_mission_bundle(
    store: NiceStore, mission_id: str, since_seq: int, events_limit: int,
    workspace_handle: str, compact_workflow_outputs: bool, include_approval_history: bool,
) -> dict[str, Any]:
    mission = store.get_mission(mission_id)
    if mission is None:
        raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
    raw_aprs = store.list_mission_approvals(mission_id) if include_approval_history else []
    events = store.list_mission_events(mission_id, since_seq=since_seq, limit=events_limit)

    policies = mission.stage_models or {}
    # Older workers could leave an unanswered request pending after its deadline.
    # Project it as expired without rewriting (or inventing a decision in) its audit history.
    now_utc = datetime.now(timezone.utc).isoformat()

    def is_elapsed(apr: Any) -> bool:
        return bool(apr.deadline_at and now_utc > apr.deadline_at)

    current_aprs = (
        [a for a in raw_aprs if a.mission_generation == mission.owner_generation]
        if include_approval_history else store.list_mission_prompt_records(mission_id, mission.owner_generation)
    )
    pending_apr_rec = next((a for a in reversed(current_aprs) if a.status == ApprovalStatus.PENDING
                            and not is_elapsed(a) and mission.status not in ("completed", "failed", "cancelled")), None)
    approval_notice = None
    for apr in current_aprs:  # newest first
        if apr.status in (ApprovalStatus.TIMEOUT, ApprovalStatus.EXPIRED):
            state = apr.status.value
        elif apr.status == ApprovalStatus.PENDING and is_elapsed(apr):
            state = "expired"
        elif apr.status == ApprovalStatus.CANCELLED and apr.decided_by == "cancellation_guard":
            state = "cancelled"
        else:
            continue
        approval_notice = {"status": state, "summary": scrub_secret_text(apr.summary)[:200]}
        break
    pending_approval_dto: dict[str, Any] | None = None
    if pending_apr_rec is not None:
        rp = pending_apr_rec.request_payload or {}
        dag_node_id = str(rp.get("node_id") or "")
        dag_node_title = str(rp.get("node_title") or "")
        dag_node_kind = str(rp.get("node_kind") or "")
        dag_provider = str(rp.get("provider") or "")
        dag_model = str(rp.get("native_model") or "")
        if not dag_node_id:
            task_prefix = f"wf_{mission.mission_id}_"
            if (pending_apr_rec.task_id or "").startswith(task_prefix):
                dag_node_id = (pending_apr_rec.task_id or "")[len(task_prefix) :]
        if dag_node_id and (not dag_model or not dag_node_title or not dag_node_kind or not dag_provider):
            nr_match = store.get_workflow_node_run(mission_id, dag_node_id)
            if nr_match is not None:
                dag_node_title = dag_node_title or nr_match.title
                dag_node_kind = dag_node_kind or nr_match.kind
                dag_provider = dag_provider or nr_match.provider
                dag_model = dag_model or nr_match.native_model

        raw_paths = [str(p) for p in (rp.get("target_paths") or []) if str(p).strip()]
        if not raw_paths:
            for gp in rp.get("granted_scope") or []:
                if isinstance(gp, str) and gp.strip() and not gp.startswith(("special:", "glob:", "network:")):
                    if gp.strip() not in raw_paths:
                        raw_paths.append(gp.strip())

        pending_approval_dto = {
            "approval_handle": pending_apr_rec.id,
            "approval_id": pending_apr_rec.id,
            "mission_handle": mission.mission_id,
            "mission_id": mission.mission_id,
            "owner_generation": int(mission.owner_generation),
            "stage_id": dag_node_kind or "execute",
            "node_id": dag_node_id or None,
            "node_title": dag_node_title or None,
            "node_kind": dag_node_kind or None,
            "provider": dag_provider or "codex",
            "native_model": dag_model or "",
            "operation_kind": pending_apr_rec.approval_type.value,
            "operation_summary": scrub_secret_text(pending_apr_rec.summary),
            "operation_summary_sha256": pending_apr_rec.operation_summary_sha256 or "",
            "command_preview": scrub_secret_text(str(rp["command"])) if rp.get("command") else None,
            "target_paths": raw_paths,
            "risk_level": pending_apr_rec.risk_level,
            "created_at": pending_apr_rec.created_at,
        }

    ui_events: list[dict[str, Any]] = []
    for ev in events:
        st_num = int(ev.stage or mission.current_stage or 1)
        pol = policies.get(str(st_num)) or {}
        ev_summary = ev.summary
        if ev.payload:
            ev_summary = f"{ev.kind}: {json.dumps(ev.payload, ensure_ascii=False)[:180]}"
        ui_events.append(
            {
                "seq": str(ev.seq) if ev.seq is not None else "0",
                "mission_id": ev.mission_id,
                "mission_handle": ev.mission_id,
                "stage_id": _INT_TO_STAGE_ID.get(st_num, "plan"),
                "provider": str(pol.get("provider") or "system"),
                "native_model": str(pol.get("native_model") or "scheduler"),
                "kind": ev.kind,
                "event_kind": ev.kind,
                "summary": scrub_secret_text(ev_summary),
                "payload": ev.payload,
                "ts": ev.ts,
                "created_at": ev.ts,
            }
        )

    wf_run = store.get_workflow_run(mission_id)
    workflow_run_dto: dict[str, Any] | None = None
    legacy_steps: list[dict[str, Any]] = []
    if wf_run is not None:
        node_runs = store.list_workflow_node_runs(mission_id)
        snap_obj = _safe_json_loads(wf_run.snapshot_json, {})
        total_node_chars = sum(
            len(nr.output_text or "") + len(nr.input_sources_json or "") + len(nr.output_json or "")
            for nr in node_runs
        )
        need_compact = compact_workflow_outputs or (total_node_chars > 220_000)
        if compact_workflow_outputs:
            output_char_cap = 2000
        elif need_compact:
            output_char_cap = max(512, min(8000, 180_000 // max(1, len(node_runs))))
        else:
            output_char_cap = None

        workflow_run_dto = {
            "mission_id": wf_run.mission_id,
            "format_version": wf_run.workflow_format_version,
            "snapshot": snap_obj.get("workflow") if isinstance(snap_obj, dict) else None,
            "rework": ledger(node_runs, snap_obj.get("rework_limits") or limits()),
            "parent_mission_id": snap_obj.get("parent_mission_id"),
            "iteration": {k: v for k, v in (snap_obj.get("iteration") or {}).items() if k != "template"} or None,
            "dependency": store.dependency(mission_id) if wf_run.status == "queued" else None,
            "inputs": snap_obj.get("inputs"),
            "change_targets": snap_obj.get("change_targets", []),
            "requirements": store.workflow_requirements(mission_id),
            "snapshot_sha256": wf_run.snapshot_sha256,
            "max_concurrency": wf_run.max_concurrency,
            "status": wf_run.status,
            "target_branch": wf_run.target_branch,
            "base_commit_sha": wf_run.base_commit_sha,
            "gate_commands": parse_gate_commands_from_run(wf_run),
            "gate_commands_sha256": wf_run.gate_commands_sha256,
            "gate_source": workflow_gate_source(wf_run),
            "candidates": _serialize_workflow_candidates_dto(store, mission, wf_run, node_runs=node_runs),
            "nodes": [
                _serialize_workflow_node_run_dto(
                    nr,
                    output_char_cap=output_char_cap,
                    drop_source_output_text=need_compact,
                    compact_output_json=need_compact,
                )
                for nr in node_runs
            ],
            "created_at": wf_run.created_at,
            "updated_at": wf_run.updated_at,
        }

        if snap_obj.get("inputs"):
            reader = next((n for n in reversed(node_runs) if n.node_id == snap_obj["inputs"]["reader"]), None)
            if reader and reader.status == "completed":
                workflow_run_dto["inputs"]["summary"] = input_summary(reader)
            elif reader and reader.error_message:
                workflow_run_dto["inputs"]["error"] = reader.error_message

    if wf_run is None:
        legacy_steps = _read_legacy_mission_steps(store.db_path, mission_id)

    summary_dto = _build_electron_summary(
        mission,
        has_pending_approval=pending_approval_dto is not None and wf_run is not None,
        workflow_is_dag=wf_run is not None,
        workspace_handle=workspace_handle,
    )

    if wf_run:
        summary_dto.update(iteration_summary(snap_obj))
    telemetry_summary_dto = store.summarize_mission_telemetry(mission_id)
    if wf_run is not None and wf_run.status in ("completed", "failed", "cancelled"):
        telemetry_summary_dto["gate_timing"] = store.summarize_candidate_gate_timing(mission_id)
    budget_summary_dto = store.summarize_mission_budget(mission_id)
    provider_quotas_dto = [
        {
            "provider": q.provider,
            "limit_id": q.limit_id,
            "plan_type": q.plan_type,
            "primary_used_percent": q.primary_used_percent,
            "primary_window_mins": q.primary_window_mins,
            "primary_resets_at": q.primary_resets_at,
            "secondary_used_percent": q.secondary_used_percent,
            "secondary_window_mins": q.secondary_window_mins,
            "secondary_resets_at": q.secondary_resets_at,
            "ordinary_usage_allowed": q.ordinary_usage_allowed,
            "rate_limit_reached_type": q.rate_limit_reached_type,
            "cooldown_until_epoch_s": q.cooldown_until_epoch_s,
            "observation": q.observation,
            "observed_at": q.observed_at,
        }
        for q in store.list_latest_provider_quota_snapshots()
    ]

    return {
        "summary": summary_dto,
        "events": ui_events,
        "pending_approval": pending_approval_dto if wf_run is not None else None,
        "last_unanswered_approval": approval_notice,
        "workflow_run": workflow_run_dto,
        "telemetry_summary": telemetry_summary_dto,
        "budget_summary": budget_summary_dto,
        "provider_quotas": provider_quotas_dto,
        **({"legacy_steps": legacy_steps} if wf_run is None else {}),
        "mission": asdict(mission),
        "approvals": [
            {
                "id": apr.id,
                "task_id": apr.task_id,
                "run_id": apr.run_id,
                "approval_type": apr.approval_type.value,
                "risk_level": apr.risk_level,
                "summary": apr.summary,
                "request_payload": apr.request_payload,
                "status": apr.status.value,
                "decided_by": apr.decided_by,
                "comment": apr.comment,
                "mission_id": apr.mission_id,
                "mission_generation": apr.mission_generation,
                "operation_summary_sha256": apr.operation_summary_sha256,
                "deadline_at": apr.deadline_at,
                "dispatch_state": apr.dispatch_state,
                "revoked_reason": apr.revoked_reason,
                "created_at": apr.created_at,
                "decided_at": apr.decided_at,
            }
            for apr in raw_aprs
        ],
    }


class _StdoutWriterThread(threading.Thread):
    """Dedicated writer prioritizing control replies strictly ahead of bounded display events."""

    def __init__(
        self,
        *,
        out_stream: Any,
        control_q: queue.Queue[bytes | None],
        display_q: queue.Queue[bytes],
        use_raw_fd: bool = False,
    ) -> None:
        super().__init__(name="nice-worker-stdout", daemon=True)
        self._out = out_stream
        self._out_fd: int | None = None
        if use_raw_fd and hasattr(out_stream, "fileno"):
            try:
                if hasattr(out_stream, "flush"):
                    out_stream.flush()
                self._out_fd = int(out_stream.fileno())
            except Exception:
                self._out_fd = None
        self._control_q = control_q
        self._display_q = display_q
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._writing_since: float | None = None
        self._stop_requested = False
        self.broken = False

    def is_stalled(self, stall_timeout_s: float) -> bool:
        with self._state_lock:
            if self._writing_since is None:
                return False
            return (time.monotonic() - self._writing_since) >= stall_timeout_s

    def notify(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop_requested = True
        try:
            self._control_q.put_nowait(None)
        except Exception:
            pass
        self._wake.set()

    def _write_line(self, data: bytes) -> None:
        if self._out_fd is not None or hasattr(self._out, "write"):
            with self._state_lock:
                self._writing_since = time.monotonic()
            try:
                mv = memoryview(data)
                written = 0
                if self._out_fd is not None:
                    while written < len(mv):
                        n = os.write(self._out_fd, mv[written:])
                        if n <= 0:
                            raise BrokenPipeError("stdout write failed")
                        written += n
                else:
                    while written < len(mv):
                        n = self._out.write(mv[written:])
                        if n is None or n <= 0:
                            raise BrokenPipeError("stdout write failed")
                        written += n
                    self._out.flush()
            finally:
                with self._state_lock:
                    self._writing_since = None

    def run(self) -> None:
        while True:
            self._wake.wait(timeout=0.05)
            self._wake.clear()
            try:
                # 1. Always drain ALL pending control replies FIRST!
                while True:
                    try:
                        item = self._control_q.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        return
                    self._write_line(item)

                # 2. Then drain up to 16 display frames before checking control_q again.
                for _ in range(16):
                    if not self._control_q.empty():
                        break
                    try:
                        ev_item = self._display_q.get_nowait()
                    except queue.Empty:
                        break
                    self._write_line(ev_item)

                if self._stop_requested and self._control_q.empty():
                    return
            except (BrokenPipeError, OSError):
                self.broken = True
                return


class WorkflowWorkerServer:
    """Pure-stdlib NDJSON Mission Studio workflow worker server."""

    def __init__(
        self,
        *,
        unsafe_test_db: Path | None = None,
        state_root: Path | None = None,
        supervisor_pid: int | None = None,
        supervisor_create_time_ns: int | None = None,
        launcher_manifest: Path | None = None,
        in_stream: Any = None,
        out_stream: Any = None,
        default_mock_mode: bool = False,
        enable_live_discovery: bool = True,
        gate_sandbox_mode: str | None = None,
        planner_adapter_factory: Callable[[], Any] | None = None,
        control_put_timeout_s: float = 2.0,
        write_stall_timeout_s: float = _DEFAULT_STDOUT_WRITE_STALL_TIMEOUT_S,
    ) -> None:
        self._unsafe_test_db = Path(unsafe_test_db).resolve() if unsafe_test_db else None
        self._state_root = Path(state_root).resolve() if state_root else None
        self._supervisor_pid = supervisor_pid
        self._supervisor_create_time_ns = supervisor_create_time_ns
        self._launcher_manifest = Path(launcher_manifest).resolve() if launcher_manifest else None
        self._in = in_stream if in_stream is not None else sys.stdin.buffer
        self._out = out_stream if out_stream is not None else sys.stdout.buffer
        self._default_mock_mode = default_mock_mode
        self._enable_live_discovery = bool(enable_live_discovery)
        self._gate_sandbox_mode = gate_sandbox_mode
        self._planner_adapter_factory = planner_adapter_factory
        self._control_put_timeout_s = max(0.05, float(control_put_timeout_s))
        self._write_stall_timeout_s = max(0.05, float(write_stall_timeout_s))

        self.web_previews = WebPreviews(self._emit_control)
        self._control_outbox: queue.Queue[bytes | None] = queue.Queue(maxsize=_CONTROL_QUEUE_MAX)
        self._display_outbox: queue.Queue[bytes] = queue.Queue(maxsize=_DISPLAY_QUEUE_MAX)
        self._writer = _StdoutWriterThread(
            out_stream=self._out,
            control_q=self._control_outbox,
            display_q=self._display_outbox,
            use_raw_fd=(out_stream is None),
        )

        self._io_lock = threading.RLock()
        self._manifest_lock = threading.Lock()
        self._policy_dialog_lock = threading.Lock()
        self._model_request: threading.Thread | None = None
        self._auto_scan: threading.Thread | None = None
        self._last_models_catalog: list[dict[str, Any]] = []
        self._store: NiceStore | None = None
        self._approval_broker: ApprovalBroker | None = None
        self._dag_scheduler: WorkflowDagScheduler | None = None
        self._bound_workspace_handle: str = ""
        self._bound_repo_root: Path | None = None
        self._bound_common_dir: Path | None = None
        self._bound_db_path: Path | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._mission_tasks: dict[str, asyncio.Task[Any]] = {}
        self._mission_generations: dict[str, int] = {}
        self._queue_due = 0.0
        self._last_dependency = None
        self._mission_task_active_runner: set[str] = set()
        self._dag_relaunch_pending: dict[str, tuple[bool, str]] = {}
        self._mission_mock_scenarios: dict[str, str] = {}
        self._candidate_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._shutdown_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self.emergency_abort_reason: str | None = None
        self.dropped_display_events = 0

    _ASYNC_RPC_DEFERRED = object()

    def _record_launcher_manifest_mission(
        self,
        db_path: Path | None,
        mission_id: str,
        owner_generation: int,
    ) -> None:
        if self._launcher_manifest is None or db_path is None or not mission_id:
            return
        with self._manifest_lock:
            self._launcher_manifest.parent.mkdir(parents=True, exist_ok=True)
            entries: list[dict[str, Any]] = []
            if self._launcher_manifest.is_file():
                try:
                    raw = json.loads(self._launcher_manifest.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("missions"), list):
                        entries = [dict(x) for x in raw["missions"] if isinstance(x, dict)]
                except Exception:
                    entries = []
            db_str = str(db_path.resolve())
            filtered = [
                e
                for e in entries
                if not (e.get("db_path") == db_str and e.get("mission_id") == mission_id)
            ]
            filtered.append(
                {
                    "db_path": db_str,
                    "mission_id": mission_id,
                    "owner_generation": int(owner_generation),
                }
            )
            tmp_path = self._launcher_manifest.with_suffix(".tmp")
            tmp_path.write_text(json.dumps({"missions": filtered}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, self._launcher_manifest)

    def _suspend_or_cancel_tasks_on_shutdown(self, reason: str, *, wait_timeout_s: float = 0.0) -> None:
        """Suspend active DAG runs on worker/window close without cancelling write nodes."""
        # The database is shared across worktrees. Only tasks launched here belong to this worker.
        dag_ids = {mid: self._mission_generations[mid] for mid, task in self._mission_tasks.items()
                   if mid in self._mission_generations and not task.done()}

        if self._approval_broker is not None:
            self._approval_broker.cancel_all_pending()

        if self._dag_scheduler is not None:
            with self._dag_scheduler.io_lock:
                for mid in dag_ids:
                    if mid not in self._dag_scheduler._cancelled_missions:
                        self._dag_scheduler._suspended_missions.add(mid)
                        ev = self._dag_scheduler._cancel_events.get(mid)
                        if ev is not None and self._loop is not None:
                            self._loop.call_soon_threadsafe(ev.set)
                        for nt in list(self._dag_scheduler._active_node_tasks.get(mid) or ()):
                            if not nt.done() and self._loop is not None:
                                try:
                                    self._loop.call_soon_threadsafe(nt.cancel)
                                except Exception:
                                    pass

        tasks_to_cancel: list[asyncio.Task[Any]] = []
        for t in list(self._mission_tasks.values()):
            if not t.done():
                tasks_to_cancel.append(t)
        for tset in list(self._candidate_tasks.values()):
            for ct in list(tset):
                if not ct.done():
                    tasks_to_cancel.append(ct)
        if self._loop is not None:
            for t in tasks_to_cancel:
                try:
                    self._loop.call_soon_threadsafe(t.cancel)
                except Exception:
                    pass
            if wait_timeout_s > 0.0 and tasks_to_cancel and self._loop.is_running():
                try:
                    async def _await_cancelled() -> None:
                        await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

                    fut = asyncio.run_coroutine_threadsafe(_await_cancelled(), self._loop)
                    fut.result(timeout=wait_timeout_s)
                except Exception:
                    pass

        if self._dag_scheduler is not None:
            for mid in sorted(dag_ids):
                try:
                    self._dag_scheduler.suspend_for_shutdown(mid, reason=reason, expected_generation=dag_ids[mid])
                except Exception:
                    pass

    def _cleanup_active_workspace_state(self, reason: str) -> None:
        self._suspend_or_cancel_tasks_on_shutdown(reason, wait_timeout_s=0.0 if self.emergency_abort_reason else 2.0)
        if reason == "WORKSPACE_SWITCHED" and (
            any(not t.done() for t in self._mission_tasks.values())
            or any(not t.done() for group in list(self._candidate_tasks.values()) for t in list(group))
        ):
            raise WorkerProtocolError("WORKSPACE_BUSY", "上个项目正在收尾，请稍后再切换。")
        if self._store is not None:
            for mid, generation in self._mission_generations.items():
                self._store.revoke_pending_mission_approvals(mid, reason, expected_generation=generation)
        self._mission_generations.clear()
        self._mission_tasks.clear()
        self._mission_task_active_runner.clear()
        self._dag_relaunch_pending.clear()
        self._mission_mock_scenarios.clear()
        self._candidate_tasks.clear()

    def _trigger_emergency_abort(self, reason: str) -> None:
        if self.emergency_abort_reason is None:
            self.emergency_abort_reason = reason
        self._shutdown_event.set()
        self._writer.broken = True
        with self._io_lock:
            self._cleanup_active_workspace_state(reason)

    def _start_watchdog(self) -> None:
        def _watch() -> None:
            poll_s = min(0.5, max(0.05, self._write_stall_timeout_s / 4.0))
            while not self._shutdown_event.wait(timeout=poll_s):
                if self._writer.is_stalled(self._write_stall_timeout_s):
                    self._trigger_emergency_abort("STDOUT_WRITE_STALLED")
                    return

        self._watchdog_thread = threading.Thread(target=_watch, name="nice-worker-watchdog", daemon=True)
        self._watchdog_thread.start()

    def _start_async_loop(self) -> None:
        ready = threading.Event()

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            ready.set()
            loop.run_forever()
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

        self._loop_thread = threading.Thread(target=_runner, name="nice-worker-asyncio", daemon=True)
        self._loop_thread.start()
        ready.wait(timeout=5.0)

    def _emit_control(self, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        frame = raw
        if len(raw) > MAX_FRAME_BYTES:
            frame = json.dumps(
                {
                    "id": payload.get("id", 0),
                    "ok": False,
                    "error": {"code": "RESPONSE_TOO_LARGE", "message": "Response exceeded 1 MiB NDJSON limit."},
                },
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
        try:
            self._control_outbox.put(frame, timeout=self._control_put_timeout_s)
        except queue.Full:
            self._trigger_emergency_abort("CONTROL_QUEUE_FULL")
            return
        self._writer.notify()

    def _push_mission_snapshot(self, mission_id: str) -> None:
        if self._store is None:
            return
        try:
            bundle = _serialize_mission_bundle(
                self._store,
                mission_id,
                workspace_handle=self._bound_workspace_handle,
                compact_workflow_outputs=True,
            )
        except Exception:
            return
        self._emit_control({"event": "mission_state_changed", "payload": {"detail": bundle}})
        if bundle.get("pending_approval") is not None:
            self._emit_control(
                {"event": "approval_requested", "payload": {"approval": bundle["pending_approval"]}}
            )
        if bundle.get("pending_merge_confirmation") is not None:
            self._emit_control(
                {
                    "event": "merge_confirmation_required",
                    "payload": {"merge": bundle["pending_merge_confirmation"]},
                }
            )

    def _on_runtime_approval_created(self, apr_rec: ApprovalRecord) -> None:
        if apr_rec.mission_id:
            self._push_mission_snapshot(apr_rec.mission_id)

    def _emit_display_event(self, mission_id: str, seq: str, kind: str, payload_json: str) -> None:
        try:
            payload_obj = json.loads(payload_json or "{}")
        except Exception:
            payload_obj = {"raw": scrub_secret_text(str(payload_json))}
        stage_num = int(payload_obj.get("stage") or 1) if isinstance(payload_obj, dict) else 1
        stage_id = _INT_TO_STAGE_ID.get(stage_num, "plan")
        ev_dto = {
            "seq": str(seq),
            "mission_handle": mission_id,
            "stage_id": stage_id,
            "provider": "system",
            "native_model": "orchestrator",
            "kind": kind,
            "summary": scrub_secret_text(
                f"{kind}: {json.dumps(payload_obj, ensure_ascii=False)[:180]}" if payload_obj else kind
            ),
            "ts": payload_obj.get("ts") if isinstance(payload_obj, dict) and payload_obj.get("ts") else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        frame_obj = {
            "event": "mission_event",
            "mission_id": mission_id,
            "seq": str(seq),
            "kind": kind,
            "payload": {"mission_handle": mission_id, "event": ev_dto, **payload_obj},
        }
        raw = (json.dumps(frame_obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) <= MAX_FRAME_BYTES:
            try:
                self._display_outbox.put_nowait(raw)
                self._writer.notify()
            except queue.Full:
                self.dropped_display_events += 1
        if kind in (
            "awaiting_plan_approval",
            "awaiting_merge",
            "orchestration_error",
            "undeclared_protected_path_blocked",
            "quality_gate_failed",
            "final_review_rejected",
            "explicit_rebase",
            "stage_policy_changed",
            "mission_recovered",
        ):
            self._push_mission_snapshot(mission_id)

    def _require_bound(self) -> tuple[NiceStore, WorkflowDagScheduler]:
        if self._store is None or self._dag_scheduler is None:
            raise WorkerProtocolError("WORKSPACE_NOT_BOUND", "Call `bind_workspace` before mission operations.")
        return self._store, self._dag_scheduler

    def _wait_for_retiring_dag_task(
        self,
        mission_id: str,
        dag_sched: WorkflowDagScheduler,
        *,
        timeout_s: float = 2.0,
    ) -> bool:
        """Return True once no active DAG task is running for `mission_id`.

        If the scheduling loop has already exited (`not dag_sched.is_mission_loop_active(mission_id)`)
        and the asyncio Task is only retiring/pushing its final snapshot, wait briefly instead of
        spuriously failing with `MISSION_ALREADY_RUNNING`.
        """
        cur_task = self._mission_tasks.get(mission_id)
        if cur_task is None or cur_task.done():
            return True
        if dag_sched.is_mission_loop_active(mission_id):
            return False
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while time.monotonic() < deadline:
            if cur_task.done():
                return True
            if dag_sched.is_mission_loop_active(mission_id):
                return False
            time.sleep(0.01)
        return cur_task.done()

    @staticmethod
    def _wait_for_terminal_task(task: asyncio.Task[Any], timeout_s: float = 2.0) -> bool:
        """Wait for an already-terminal run's local task, without cancelling it or holding the I/O lock."""
        retired = threading.Event()
        loop = task.get_loop()

        def signal(_task: asyncio.Task[Any]) -> None:
            retired.set()

        try:
            loop.call_soon_threadsafe(task.add_done_callback, signal)
            if not retired.wait(timeout_s):
                loop.call_soon_threadsafe(task.remove_done_callback, signal)
        except RuntimeError:
            pass  # A closed loop is not proof the task retired.
        return task.done()

    def _ensure_dag_task_running_or_relaunch(
        self,
        store: NiceStore,
        dag_sched: WorkflowDagScheduler,
        mission_id: str,
        *,
        woke_active_loop: bool,
    ) -> None:
        """Guarantee resumed/confirmed work runs without racing against an active or retiring DAG task."""
        if woke_active_loop:
            return
        should_spawn_fresh = False
        scen = self._mission_mock_scenarios.get(mission_id, "standard")
        with self._io_lock:
            if mission_id in self._mission_task_active_runner:
                self._dag_relaunch_pending[mission_id] = (self._default_mock_mode, scen)
            else:
                should_spawn_fresh = True
        if should_spawn_fresh:
            self._wait_for_retiring_dag_task(mission_id, dag_sched, timeout_s=2.0)
            self._spawn_dag_mission_task(
                store,
                dag_sched,
                mission_id,
                mock_mode=self._default_mock_mode,
                mock_scenario=scen,
            )

    def _spawn_dag_mission_task(
        self,
        store: NiceStore,
        dag_sched: WorkflowDagScheduler,
        mission_id: str,
        *,
        mock_mode: bool,
        mock_scenario: str,
    ) -> None:
        assert self._loop is not None

        owner = store.get_mission(mission_id)
        if owner is None:
            raise MissionError("MISSION_NOT_FOUND", "待启动的任务不存在。")
        generation = owner.owner_generation

        async def _run() -> None:
            cur_mock = mock_mode
            cur_scen = mock_scenario
            try:
                while True:
                    await dag_sched.run_workflow(
                        mission_id,
                        mock_mode=cur_mock,
                        mock_scenario=cur_scen,
                        expected_generation=generation,
                    )
                    with self._io_lock:
                        pending = self._dag_relaunch_pending.pop(mission_id, None)
                        if pending is not None:
                            cur_mock, cur_scen = pending
                            continue
                        self._mission_task_active_runner.discard(mission_id)
                    break
                self._push_mission_snapshot(mission_id)
            except asyncio.CancelledError:
                with self._io_lock:
                    self._dag_relaunch_pending.pop(mission_id, None)
                    self._mission_task_active_runner.discard(mission_id)
                self._push_mission_snapshot(mission_id)
            except Exception as exc:
                with self._io_lock:
                    self._dag_relaunch_pending.pop(mission_id, None)
                    self._mission_task_active_runner.discard(mission_id)
                cur = store.get_mission(mission_id)
                if cur is not None and store.update_workflow_run_status(
                    mission_id, "failed", pause_reason="ORCHESTRATION_ERROR",
                    only_if_non_terminal=True, expected_generation=generation,
                ):
                    dag_sched._emit_event(
                        mission_id,
                        "orchestration_error",
                        {"error": scrub_secret_text(str(exc))},
                    )
                self._push_mission_snapshot(mission_id)

        async def _spawn() -> asyncio.Task[Any]:
            return asyncio.create_task(_run())

        with self._io_lock:
            self._mission_task_active_runner.add(mission_id)
        try:
            fut = asyncio.run_coroutine_threadsafe(_spawn(), self._loop)
            task_obj = fut.result(timeout=5.0)
        except BaseException:
            with self._io_lock:
                self._mission_task_active_runner.discard(mission_id)
            raise
        with self._io_lock:
            self._mission_tasks[mission_id] = task_obj
            self._mission_generations[mission_id] = generation

    def _build_models_catalog(self, cwd: Path, *, mock_mode: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        catalog: list[dict[str, Any]] = []
        capabilities: dict[str, Any] = {}
        simulated = mock_mode or (not self._enable_live_discovery and self._planner_adapter_factory is not None)
        if not mock_mode and self._enable_live_discovery and self._loop is not None:
            fut = asyncio.run_coroutine_threadsafe(
                discover_provider_capabilities(cwd, timeout_s=_MODEL_DISCOVERY_TIMEOUT_S), self._loop
            )
            try:
                capabilities = fut.result(timeout=_MODEL_DISCOVERY_TIMEOUT_S + _MODEL_DISCOVERY_CLEANUP_GRACE_S)
            except TimeoutError:
                fut.cancel()
            except Exception:
                pass

        statuses = []
        for provider in ACTIVE_PROVIDERS:
            key = provider.value
            spec = get_provider_spec(provider)
            data = capabilities.get(key) or {}
            ok = data.get("ok") is True and bool(data.get("models"))
            status = data.get("status") or ("ready" if ok else "probe_failed")
            auth = data.get("authenticated")
            if not isinstance(auth, bool):
                auth = {"authenticated": True, "auth_required": False, "unauthenticated": False}.get(data.get("auth_status"))
            reason = scrub_secret_text(str(data.get("error") or ""), max_len=300)
            statuses.append({"provider": key, "display_name": spec.display_name, "status": status,
                             "installed": data.get("installed"), "authenticated": auth, "models_available": ok and any(isinstance(m, dict) and m.get("available", True) for m in data.get("models", ())),
                             "ok": ok, "cli_version": data.get("cli_version") or "", "version": data.get("cli_version") or "",
                             "error": reason or None})
            seen = set()
            if ok:
                for m in data["models"]:
                    if not isinstance(m, dict) or not m.get("id") or m["id"] in seen:
                        continue
                    seen.add(m["id"])
                    catalog.append({"provider": key, "native_model": m["id"], "available": m.get("available", True) is True,
                                    "supported_reasoning_levels": list(m.get("supported_reasoning_efforts")
                                       or data.get("reasoning_options") or [spec.default_reasoning]),
                                    "note": str(m.get("display_name") or "")})
            for model, label in spec.fallback_models:
                if model in seen:
                    continue
                simulated_entry = simulated and provider in (Provider.CODEX, Provider.ANTIGRAVITY)
                catalog.append({"provider": key, "native_model": model, "available": simulated_entry,
                                "supported_reasoning_levels": list(spec.default_reasoning_levels),
                                "note": f"{label} ({'模拟' if simulated_entry else '未探测到'})"})
        return catalog, statuses

    def _validate_bound_repo_path(self, params: dict[str, Any]) -> Path:
        raw_repo = params.get("repo_path") or params.get("repo_root")
        if self._bound_repo_root is None:
            raise WorkerProtocolError("WORKSPACE_NOT_BOUND", "No workspace is currently bound.")
        bound_resolved = self._bound_repo_root.resolve()
        if raw_repo is not None and str(raw_repo).strip():
            req_resolved = Path(str(raw_repo)).resolve()
            if req_resolved != bound_resolved:
                raise WorkerProtocolError(
                    "WORKSPACE_MISMATCH",
                    f"Requested workspace `{req_resolved}` does not match currently bound workspace `{bound_resolved}`.",
                )
        return bound_resolved

    @staticmethod
    def _parse_strict_bool(params: dict[str, Any], key: str, default: bool) -> bool:
        if key not in params:
            return default
        val = params[key]
        if not isinstance(val, bool):
            raise WorkerProtocolError("INVALID_PARAMS", f"`{key}` must be a boolean.")
        return val

    @staticmethod
    def _gate_source(params: dict[str, Any], commands: Sequence[Any]) -> str:
        source = params.get("gate_source", "manual")
        if source not in ("manual", "auto"):
            raise WorkerProtocolError("INVALID_PARAMS", "`gate_source` must be manual or auto.")
        return "manual" if commands else source

    @staticmethod
    def _parse_strict_gate_commands(raw_gates: Any) -> list[list[str]]:
        if not isinstance(raw_gates, (list, tuple)) or len(raw_gates) > 20:
            raise WorkerProtocolError("INVALID_PARAMS", "`gate_commands` must be an array (max 20 rows).")
        out: list[list[str]] = []
        for idx, row in enumerate(raw_gates):
            if not isinstance(row, (list, tuple)) or len(row) == 0 or len(row) > 64:
                raise WorkerProtocolError(
                    "INVALID_PARAMS", f"Gate command row {idx} must be a non-empty array (max 64 args)."
                )
            if not all(isinstance(a, str) for a in row) or not row[0].strip():
                raise WorkerProtocolError(
                    "INVALID_PARAMS", f"Gate command row {idx} must contain strings with non-empty argv[0]."
                )
            out.append(list(row))
        return out

    @staticmethod
    def _parse_strict_declared_protected_paths(params: dict[str, Any]) -> list[str]:
        if "declared_protected_paths" not in params:
            return []
        raw = params["declared_protected_paths"]
        if not isinstance(raw, (list, tuple)) or len(raw) > 200:
            raise WorkerProtocolError(
                "INVALID_PARAMS", "`declared_protected_paths` must be an array of up to 200 path strings."
            )
        out: list[str] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip() or len(item) > 512:
                raise WorkerProtocolError(
                    "INVALID_PARAMS", f"`declared_protected_paths[{idx}]` must be a non-empty string."
                )
            p = item.strip()
            if p not in out:
                out.append(p)
        return out

    @staticmethod
    def _derive_planner_scope_id(repo_common_dir: Path, goal: str, allow_write: bool) -> str:
        digest = hashlib.sha256(
            f"{str(repo_common_dir)}|{goal.strip()}|{int(bool(allow_write))}".encode("utf-8")
        ).hexdigest()
        return f"pln_{digest[:16]}"

    def _run_coro_with_cancel_on_timeout(
        self,
        coro: Awaitable[Any],
        *,
        timeout_s: float = 60.0,
        cleanup_wait_s: float | None = None,
    ) -> Any:
        import concurrent.futures

        eff_cleanup_wait = (
            float(cleanup_wait_s)
            if cleanup_wait_s is not None
            else float(getattr(self, "_planner_cleanup_wait_s", 5.0))
        )

        temp_loop: asyncio.AbstractEventLoop | None = None
        temp_thread: threading.Thread | None = None
        if self._loop is not None and self._loop.is_running():
            target_loop = self._loop
        else:
            temp_loop = asyncio.new_event_loop()
            loop_ready = threading.Event()

            def _run_temp_loop() -> None:
                asyncio.set_event_loop(temp_loop)
                loop_ready.set()
                try:
                    temp_loop.run_forever()
                finally:
                    try:
                        temp_loop.close()
                    except Exception:
                        pass

            temp_thread = threading.Thread(
                target=_run_temp_loop,
                name="nice-planner-sync-fallback",
                daemon=True,
            )
            temp_thread.start()
            loop_ready.wait(timeout=2.0)
            target_loop = temp_loop

        done_event = threading.Event()
        task_holder: dict[str, asyncio.Task[Any] | None] = {"task": None}
        cleanup_state: dict[str, Any] = {"cancelled": False, "returned": False, "error": ""}

        async def _runner() -> Any:
            inner_task = asyncio.create_task(coro)
            task_holder["task"] = inner_task
            try:
                res = await inner_task
                cleanup_state["returned"] = True
                return res
            except asyncio.CancelledError:
                cleanup_state["cancelled"] = True
                raise
            except BaseException as inner_exc:
                cleanup_state["error"] = f"{type(inner_exc).__name__}: {inner_exc}"
                raise
            finally:
                done_event.set()

        fut = asyncio.run_coroutine_threadsafe(_runner(), target_loop)
        if temp_loop is not None:
            def _stop_temp_loop_on_done(_f: Any) -> None:
                try:
                    temp_loop.call_soon_threadsafe(temp_loop.stop)
                except RuntimeError:
                    pass

            fut.add_done_callback(_stop_temp_loop_on_done)

        def _cancel_runner() -> None:
            t = task_holder.get("task")
            if t is not None and not t.done():
                t.cancel()
            elif not fut.done():
                fut.cancel()

        def _join_temp_thread_if_done() -> None:
            if temp_thread is not None and done_event.is_set():
                temp_thread.join(timeout=2.0)

        try:
            res = fut.result(timeout=timeout_s)
            _join_temp_thread_if_done()
            return res
        except (concurrent.futures.TimeoutError, TimeoutError) as exc:
            try:
                target_loop.call_soon_threadsafe(_cancel_runner)
            except RuntimeError:
                pass
            cleaned = done_event.wait(timeout=max(0.01, eff_cleanup_wait))
            if not cleaned:
                raise WorkerProtocolError(
                    "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED",
                    (
                        f"按需 DAG 规划超时（{timeout_s:.1f}s），且后台协程清理与关闭在等待上限 "
                        f"({eff_cleanup_wait:.2f}s) 内仍未确认完成，请勿立即重试并检查进程状态。"
                    ),
                ) from exc
            _join_temp_thread_if_done()
            if not cleanup_state["cancelled"]:
                reason = cleanup_state["error"] or "任务吞掉取消并异常返回"
                raise WorkerProtocolError(
                    "PLANNER_TIMEOUT_CLEANUP_UNCONFIRMED",
                    (
                        f"按需 DAG 规划超时（{timeout_s:.1f}s），且取消后的资源清理或记账未确认完成"
                        f"（{reason}）。"
                    ),
                ) from exc
            raise WorkerProtocolError(
                "PLANNER_TIMEOUT",
                f"按需 DAG 规划超时（{timeout_s:.1f}s），已确认取消并完成清理与记账。",
            ) from exc
        except BaseException:
            try:
                target_loop.call_soon_threadsafe(_cancel_runner)
            except RuntimeError:
                pass
            cleaned_abort = done_event.wait(timeout=max(0.01, eff_cleanup_wait))
            if cleaned_abort:
                _join_temp_thread_if_done()
            raise

    def _make_on_demand_planner_callable(
        self,
        *,
        repo_root: Path,
        goal: str,
        allow_write: bool,
        pause_after_plan_approved: bool = False,
        gate_commands: list[list[str]],
        gate_source: str = "manual",
        catalog: list[dict[str, Any]],
        quotas: list[Any],
        budget_policy: Any,
        mock_mode: bool,
    ) -> Callable[..., Awaitable[dict[str, Any] | str]]:
        if mock_mode:
            async def _mock_planner(
                prompt_txt: str,
                attempt: int,
                prev_errs: list[dict[str, Any]],
                on_before_dispatch: Callable[[], None],
            ) -> dict[str, Any]:
                on_before_dispatch()
                base_dec = route_workflow_template(
                    goal,
                    {
                        "gate_commands": gate_commands,
                        "has_gate_commands": bool(gate_commands),
                        "gate_source": gate_source,
                        "pause_after_plan_approved": pause_after_plan_approved,
                    },
                    models_catalog=catalog,
                    budget_policy=budget_policy,
                    provider_quotas=quotas,
                    allow_write=allow_write,
                )
                return {
                    "workflow": base_dec.graph.to_dict(),
                    "declared_protected_paths": list(base_dec.matched_protected_paths),
                    "reasons": [f"mock_on_demand_generated_attempt_{attempt}"],
                }
            return _mock_planner

        async def _live_readonly_planner(
            prompt_txt: str,
            attempt: int,
            prev_errs: list[dict[str, Any]],
            on_before_dispatch: Callable[[], None],
        ) -> str:
            from nice.adapters.base import (
                AdapterApprovalDecision,
                AdapterApprovalRequest,
                AdapterEvent,
            )

            selection = choose_planner_model(catalog)
            if selection is None:
                raise MissionError("PLANNER_PROVIDER_UNAVAILABLE", "没有探测到可用的规划模型。")
            provider = Provider(selection.provider)
            adapter = (
                self._planner_adapter_factory()
                if self._planner_adapter_factory is not None
                else create_adapter(provider, cwd=repo_root)
            )
            cancelled = False
            try:
                await adapter.start()
                opts: dict[str, Any] = {"cwd": repo_root, "model_profile": _profile_for_provider_and_model(provider, selection.native_model),
                                        "reasoning_level": selection.reasoning_level, "permission_mode": PermissionMode.READ_ONLY,
                                        "stage_policy": StagePolicySpec(stage=1, provider=provider, native_model=selection.native_model,
                                            reasoning_level=selection.reasoning_level, required_permission_mode=PermissionMode.READ_ONLY,
                                            target_branch="", base_commit_sha="")}
                if get_provider_spec(provider).capabilities.protocol == "acp":
                    opts["expected_repo_root"] = repo_root
                if provider not in (Provider.CODEX, Provider.ANTIGRAVITY):
                    opts["native_model"] = selection.native_model
                session = await adapter.open_session(**opts)

                async def _on_event(_ev: AdapterEvent) -> None:
                    return None

                async def _on_approval(_req: AdapterApprovalRequest) -> AdapterApprovalDecision:
                    return AdapterApprovalDecision(
                        approved=False,
                        reason="Read-only DAG planner denies all tool approval requests.",
                        decided_by="planner_readonly_guard",
                        cancel_turn=True,
                    )

                turn = await adapter.run_turn(
                    session,
                    prompt_txt,
                    on_event=_on_event,
                    on_approval=_on_approval,
                    on_before_rpc_send=on_before_dispatch,
                    timeout_s=45.0,
                )
                if turn.status != "completed" or turn.output_incomplete or turn.error:
                    raise RuntimeError(
                        f"Planner turn did not complete cleanly: status={turn.status!r}, "
                        f"output_incomplete={bool(turn.output_incomplete)}, error={turn.error!r}"
                    )
                return turn.text or ""
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                try:
                    await adapter.close()
                except Exception as close_exc:
                    if cancelled:
                        raise PlannerCancelledCleanupError(
                            f"adapter.close() failed during cancellation: {close_exc}"
                        ) from close_exc
                    raise

        return _live_readonly_planner

    def _cancel_dag(
        self, store: NiceStore, scheduler: WorkflowDagScheduler, mid: str, generation: int, reason: str,
    ) -> tuple[str, int]:
        with self._io_lock:
            status, changed = store.cancel_workflow_run_if_active(
                mid, pause_reason=reason, expected_generation=generation,
            )
            if status == "stale_generation":
                raise MissionError("STALE_MISSION_GENERATION", "任务已由其他实例接管。")
            if status == "owner_unconfirmed":
                raise MissionError("OWNER_TREE_EXIT_UNPROVEN", "请先确认原任务进程已退出。")
            if changed:
                scheduler.cancel(mid)
                tasks = [self._mission_tasks.get(mid), *self._candidate_tasks.get(mid, ())]
                for task in tasks:
                    if task is not None and not task.done() and self._loop is not None:
                        self._loop.call_soon_threadsafe(task.cancel)
        if changed:
            self._push_mission_snapshot(mid)
        return status, changed

    @staticmethod
    def _named_gates(raw_gates: Sequence[Any]) -> list[Any]:
        if not isinstance(raw_gates, (list, tuple)):
            raise WorkerProtocolError("INVALID_PARAMS", "`gate_commands` must be an array.")
        gate_commands: list[Any] = []
        for idx_g, g in enumerate(raw_gates):
            if isinstance(g, dict):
                gate_commands.append(g)
            elif isinstance(g, (list, tuple)) and len(g) >= 2 and isinstance(g[1], (list, tuple)):
                gate_commands.append((str(g[0]), list(g[1])))
            elif isinstance(g, (list, tuple)) and all(isinstance(x, str) for x in g):
                gate_commands.append((f"gate_{idx_g}", list(g)))
            else:
                raise WorkerProtocolError("INVALID_PARAMS", f"Invalid gate command entry at index {idx_g}.")

        return gate_commands

    def _routing_models(
        self, store: NiceStore, repo_root: Path, mock_mode: bool, supplied: Any = None,
    ) -> tuple[list[dict[str, Any]], list[Any]]:
        cached = supplied if isinstance(supplied, list) and supplied else getattr(self, "_last_models_catalog", None)
        catalog = list(cached) if cached else self._build_models_catalog(repo_root, mock_mode=mock_mode)[0]
        quotas = [q for provider in ACTIVE_PROVIDERS for q in store.list_provider_quota_snapshots(provider=provider, limit=4)]
        return catalog, quotas

    def _generate_dag(
        self, store: NiceStore, scheduler: WorkflowDagScheduler, repo_root: Path, prompt: str,
        context: dict[str, Any], catalog: list[dict[str, Any]], quotas: list[Any], *,
        allow_write: bool, mock_mode: bool, target_branch: str = "main",
    ) -> OnDemandDagGenerationResult:
        """A draft and a direct launch share the same planner call, accounting scope and timeout."""
        common = resolve_git_common_dir(repo_root)
        scope = store.ensure_planner_scope_mission(
            self._derive_planner_scope_id(common, prompt, allow_write),
            repo_root=str(repo_root), repo_common_dir=str(common), goal=prompt, target_branch=target_branch,
        )
        budget = scheduler.budget_manager
        planner = self._make_on_demand_planner_callable(
            repo_root=repo_root, goal=prompt, allow_write=allow_write, mock_mode=mock_mode,
            pause_after_plan_approved=context["pause_after_plan_approved"],
            gate_commands=context["gate_commands"], gate_source=context["gate_source"],
            catalog=catalog, quotas=quotas, budget_policy=budget.policy,
        )
        coro = generate_workflow_dag_on_demand(
            prompt, context, planner_call=planner, models_catalog=catalog, budget_policy=budget.policy,
            provider_quotas=quotas, allow_write=allow_write, gate_commands=context["gate_commands"],
            require_budget_context=True, budget_manager=budget, store=store,
            mission_id=scope.mission_id, owner_generation=scope.owner_generation,
        )
        return self._run_coro_with_cancel_on_timeout(
            coro, timeout_s=float(getattr(self, "_planner_rpc_timeout_s", 60.0))
        )

    def _plan_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        store, scheduler = self._require_bound()
        repo_root = self._validate_bound_repo_path(params)
        prompt = str(params.get("prompt") or params.get("goal") or "").strip()
        if not prompt or len(prompt) > 16_000:
            raise WorkerProtocolError("INVALID_PARAMS", "`prompt` or `goal` must be 1-16000 chars.")
        preview = method == "preview_workflow_route"
        allow_write = self._parse_strict_bool(params, "allow_write", True)
        raw_ctx = params.get("repo_context") if preview else None
        if raw_ctx is not None and not isinstance(raw_ctx, dict):
            raise WorkerProtocolError("INVALID_PARAMS", "`repo_context` must be an object.")
        context = dict(raw_ctx or {})
        if "gate_commands" in params or not preview:
            commands = self._parse_strict_gate_commands(params.get("gate_commands", []))
            context.update(gate_commands=commands, has_gate_commands=bool(commands))
        context["gate_source"] = self._gate_source({**context, **params}, context.get("gate_commands") or [])
        if "pause_after_plan_approved" in params or "pause_after_plan_approved" not in context:
            context["pause_after_plan_approved"] = self._parse_strict_bool(params, "pause_after_plan_approved", False)
        mock = self._default_mock_mode if preview else self._parse_strict_bool(params, "mock_mode", self._default_mock_mode)
        if mock and not self._default_mock_mode:
            raise WorkerProtocolError("MOCK_MODE_DISABLED", "Mock planning requires a --mock-mode worker.")
        catalog, quotas = self._routing_models(store, repo_root, mock, params.get("models_catalog") if preview else None)
        if preview:
            decision = route_workflow_template(
                prompt, context, models_catalog=catalog, budget_policy=scheduler.budget_manager.policy,
                provider_quotas=quotas, allow_write=allow_write,
            )
            return {"auto_route_enabled": is_auto_route_enabled(), "route": decision.to_dict()}
        return self._generate_dag(
            store, scheduler, repo_root, prompt, context, catalog, quotas, allow_write=allow_write, mock_mode=mock,
        ).to_dict()

    def _project_policy_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "get_project_policy":
            store, _ = self._require_bound()
            repo_root = self._validate_bound_repo_path(params)
            repo_sha = compute_repo_common_dir_sha256(repo_root)
            active_pol = store.get_active_project_policy(repo_sha)
            all_pols = store.list_project_policies(repo_sha, limit=20)
            return {
                "policy": serialize_project_policy(active_pol) if active_pol is not None else None,
                "policies": [serialize_project_policy(p) for p in all_pols],
            }

        if method == "sign_project_policy":
            store, _ = self._require_bound()
            repo_root = self._validate_bound_repo_path(params)
            if "allow_network" in params and params.get("allow_network") is not False:
                raise WorkerProtocolError(
                    "POLICY_NETWORK_FORBIDDEN",
                    "Phase 4E strictly forbids `allow_network=True`.",
                )
            repo_sha = compute_repo_common_dir_sha256(repo_root)
            snap_pol = capture_git_snapshot(repo_root)
            target_branch = str(params.get("target_branch") or snap_pol.branch or "main").strip()
            raw_globs = params.get("allowed_write_globs")
            raw_cmds = params.get("allowed_command_prefixes", [])
            if not isinstance(raw_cmds, list):
                raise WorkerProtocolError("INVALID_PARAMS", "allowed_command_prefixes must be an array.")
            raw_gates = (
                self._parse_strict_gate_commands(params["gate_commands"])
                if "gate_commands" in params
                else []
            )
            gate_tuples = [(f"gate_{i}", list(g)) for i, g in enumerate(raw_gates)]
            max_calls = params.get("max_calls_per_mission", 16)
            max_conc = params.get("max_concurrency", 2)
            auto_merge_local = self._parse_strict_bool(params, "auto_merge_local", False)
            expires_at = str(params.get("expires_at") or "").strip()
            pol_rec = build_signed_project_policy(
                repo_common_dir_sha256=repo_sha,
                target_branch=target_branch,
                allowed_write_globs=raw_globs if isinstance(raw_globs, list) else [],
                allowed_command_prefixes=raw_cmds,
                gate_commands=gate_tuples,
                max_calls_per_mission=max_calls,
                max_concurrency=max_conc,
                allow_network=False,
                auto_merge_local=auto_merge_local,
                expires_at=expires_at,
                signed_by_human=True,
            )
            if not _confirm_project_policy_native(repo_root, pol_rec):
                raise WorkerProtocolError("NATIVE_CONFIRMATION_REQUIRED", "Project policy not signed.")
            with self._io_lock:
                valid, reason = is_policy_currently_valid(pol_rec)
                if (not valid or self._shutdown_event.is_set() or self._store is not store
                        or self._validate_bound_repo_path(params) != repo_root
                        or compute_repo_common_dir_sha256(repo_root) != repo_sha):
                    raise WorkerProtocolError("POLICY_CONFIRMATION_STALE", f"Policy or workspace changed: {reason}")
                saved_pol = store.create_project_policy(pol_rec)
            return {"policy": serialize_project_policy(saved_pol)}

        if method == "revoke_project_policy":
            store, _ = self._require_bound()
            repo_root = self._validate_bound_repo_path(params)
            repo_sha = compute_repo_common_dir_sha256(repo_root)
            pol_id = str(params.get("policy_id") or "").strip()
            if not pol_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`policy_id` is required.")
            existing_pol = store.get_project_policy(pol_id)
            if existing_pol is None or existing_pol.repo_common_dir_sha256 != repo_sha:
                raise WorkerProtocolError("POLICY_NOT_FOUND", f"Project policy `{pol_id}` not found for bound workspace.")
            reason = str(params.get("reason") or "HUMAN_REVOKED").strip() or "HUMAN_REVOKED"
            revoked = store.revoke_project_policy(pol_id, reason=reason)
            updated_pol = store.get_project_policy(pol_id)
            return {
                "revoked": bool(revoked),
                "policy": serialize_project_policy(updated_pol) if updated_pol is not None else None,
            }

        raise WorkerProtocolError("UNKNOWN_METHOD", method)

    def _advance_queue(self, explicit: str | None = None) -> None:
        store, scheduler = self._require_bound()
        mid = store.queue_front(self._bound_common_dir)
        if not mid or (explicit and explicit != mid):
            if explicit:
                raise MissionError("QUEUE_ORDER", "请先处理队首任务。")
            return
        dep = store.dependency(mid)
        if self._last_dependency != (mid, dep):
            self._last_dependency = (mid, dep)
            self._push_mission_snapshot(mid)
        if not explicit and dep.get("status") != "completed":
            return
        if (any(not t.done() for t in list(self._mission_tasks.values()))
                or any(not t.done() for group in list(self._candidate_tasks.values()) for t in list(group))):
            if explicit:
                raise MissionError("QUEUE_BUSY", "前一任务尚未结束。")
            return
        mission = store.get_mission(mid)
        if Path(mission.repo_root).resolve() != self._bound_repo_root:
            if explicit:
                raise MissionError("QUEUE_WORKSPACE", "请打开该排队任务原来的工作目录。")
            return
        run = store.get_workflow_run(mid)
        mock = bool(json.loads(run.snapshot_json).get("mock_mode"))
        if mock != self._default_mock_mode:
            raise MissionError("QUEUE_MODE", "排队任务的运行环境已变化。")
        try:
            sha = get_branch_head_sha(self._bound_repo_root, mission.target_branch)
        except Exception as exc:
            store.fail_queued(mid, "QUEUE_BRANCH_UNAVAILABLE")
            scheduler._emit_event(mid, "queue_start_failed", {"error": str(exc)})
            self._push_mission_snapshot(mid)
            return
        if not store.claim_queued(mid, sha, proceed=bool(explicit), owner={
            "supervisor_pid": self._supervisor_pid, "supervisor_create_time_ns": self._supervisor_create_time_ns,
            "worker_pid": os.getpid(), "worker_create_time_ns": get_process_create_time_ns(os.getpid()),
        }):
            if explicit:
                raise MissionError("QUEUE_BUSY", "请先完成或结束前置任务。")
            return
        generation = store.get_mission(mid).owner_generation
        try:
            self._record_launcher_manifest_mission(self._bound_db_path, mid, generation)
            scheduler._emit_event(mid, "workflow_queue_started", {"after": dep["mission_id"], "base_commit_sha": sha})
            self._spawn_dag_mission_task(store, scheduler, mid, mock_mode=mock,
                                         mock_scenario=self._mission_mock_scenarios.get(mid, "standard"))
        except Exception:
            store.update_workflow_run_status(mid, "failed", pause_reason="QUEUE_LAUNCH_FAILED",
                                             expected_generation=generation, only_if_non_terminal=True)
            self._push_mission_snapshot(mid)
            raise

    def _start_mission(self, params: dict[str, Any], *, iteration: dict | None = None) -> dict[str, Any]:
        store, dag_sched = self._require_bound()
        repo_root = self._validate_bound_repo_path(params)
        if params.get("workspace_handle"):
            self._bound_workspace_handle = str(params["workspace_handle"])
        prompt = str(params.get("prompt") or params.get("goal") or "").strip()
        if not prompt:
            raise WorkerProtocolError("INVALID_PARAMS", "`prompt` or `goal` is required.")
        title = str(params.get("title") or (prompt[:72].strip() or "Nice Mission"))
        snap_cur = capture_git_snapshot(repo_root)
        target_branch = str(params.get("target_branch") or snap_cur.branch or "main").strip()
        gate_commands = self._named_gates(params.get("gate_commands") or ())
        gate_mode = params.get("gate_mode", "local")
        if gate_mode not in ("local", "strict_offline"):
            raise WorkerProtocolError("INVALID_PARAMS", "`gate_mode` must be local or strict_offline.")
        gate_source = self._gate_source(params, gate_commands)
        raw_policy_id = params.get("project_policy_id")
        if raw_policy_id is not None and (not isinstance(raw_policy_id, str) or not raw_policy_id.strip()):
            raise WorkerProtocolError("INVALID_PARAMS", "`project_policy_id` must be a non-empty string if provided.")
        project_policy_id = raw_policy_id.strip() if isinstance(raw_policy_id, str) else None
        policy = store.get_project_policy(project_policy_id) if project_policy_id else None
        if project_policy_id and policy is None:
            raise MissionError("POLICY_NOT_FOUND", "找不到所选项目策略。")
        if policy and policy.auto_merge_local:
            gate_mode = "strict_offline"
        # On-demand generation itself may cost a planner call; check before routing.
        if (gate_commands or gate_source == "auto") and gate_mode == "strict_offline":
            env = probe_gate_environment(gate_mode)
            if not env["strict_offline_ready"]:
                recovery = (
                    "无人值守自动合并要求严格断网门禁，请恢复严格环境或新建人工合并任务。"
                    if policy and policy.auto_merge_local else "可关闭严格断网门禁改用本地门禁，或恢复严格环境。"
                )
                raise MissionError(
                    "GATE_ENVIRONMENT_NOT_READY",
                    f"严格断网门禁未就绪：{env['strict_offline_reason']} {recovery}",
                    details={"gate_environment": env, "gate_mode": gate_mode, "recovery": recovery},
                )

        raw_stage_policies = params.get("stage_policies")
        raw_stage_models = params.get("stage_models")
        if raw_stage_policies is not None and raw_stage_models is not None:
            raise WorkerProtocolError(
                "INVALID_ARGS",
                "Cannot pass both `stage_policies` and `stage_models` in the same `start_mission` request.",
            )
        if raw_stage_policies is not None and not isinstance(raw_stage_policies, dict):
            raise WorkerProtocolError("INVALID_ARGS", "`stage_policies` must be an object.")
        if raw_stage_models is not None and not isinstance(raw_stage_models, dict):
            raise WorkerProtocolError("INVALID_ARGS", "`stage_models` must be an object.")

        if "pause_after_plan_approved" in params:
            pause_after_plan_approved = bool(params.get("pause_after_plan_approved"))
        elif "auto_approve_plan" in params:
            pause_after_plan_approved = not bool(params.get("auto_approve_plan"))
        else:
            pause_after_plan_approved = False

        mock_mode = bool(params.get("mock_mode", self._default_mock_mode))
        if mock_mode and not self._default_mock_mode:
            raise WorkerProtocolError(
                "MOCK_MODE_DISABLED",
                "Simulated `mock_mode` mission runs are only allowed when worker starts with `--mock-mode`.",
            )
        mock_scenario = str(params.get("mock_scenario") or "standard")
        raw_workflow = params.get("workflow")
        raw_max_concurrency = params.get("max_concurrency", 2)
        if (
            isinstance(raw_max_concurrency, bool)
            or not isinstance(raw_max_concurrency, int)
            or not (1 <= raw_max_concurrency <= 4)
        ):
            raise WorkerProtocolError(
                "INVALID_PARAMS", "`max_concurrency` must be an integer between 1 and 4."
            )

        raw_stage_map = (
            raw_stage_policies
            if isinstance(raw_stage_policies, dict)
            else (raw_stage_models if isinstance(raw_stage_models, dict) else None)
        )
        allow_write = self._parse_strict_bool(params, "allow_write", True)
        auto_route_mode = str(params.get("auto_route_mode") or "").strip().lower()
        raw_wf_source = str(params.get("workflow_source") or "manual").strip() or "manual"
        if raw_wf_source not in ("manual", "auto_route", "generated"):
            raise WorkerProtocolError(
                "INVALID_PARAMS",
                "`workflow_source` must be one of `manual`, `auto_route`, or `generated`.",
            )
        workflow_source = raw_wf_source
        enforce_generated_policy = self._parse_strict_bool(params, "enforce_generated_policy", False)
        declared_protected_paths = self._parse_strict_declared_protected_paths(params)
        catalog = getattr(self, "_last_models_catalog", None)
        if iteration and not catalog:
            catalog = None
        if raw_workflow is not None:
            graph = parse_and_validate_workflow_graph(raw_workflow)
            if raw_stage_map is not None and has_conflicting_stage_models(graph, raw_stage_map):
                raise WorkerProtocolError(
                    "INVALID_ARGS",
                    "工作流节点模型与 stage_models 冲突，请保持一致后再启动。",
                )
        elif auto_route_mode == "template" or (
            auto_route_mode and auto_route_mode not in ("off", "none", "false", "0") and is_auto_route_enabled()
        ):
            catalog, quotas = self._routing_models(store, repo_root, mock_mode)
            commands = [g["argv"] for g in normalize_gate_commands(gate_commands)[0]]
            context = {
                "gate_commands": commands, "has_gate_commands": bool(commands), "gate_source": gate_source,
                "pause_after_plan_approved": pause_after_plan_approved,
                "declared_protected_paths": declared_protected_paths,
            }
            if auto_route_mode == "on_demand":
                generated = self._generate_dag(
                    store, dag_sched, repo_root, prompt, context, catalog, quotas,
                    allow_write=allow_write, mock_mode=mock_mode, target_branch=target_branch,
                )
                if not generated.ok or generated.decision is None:
                    raise WorkerProtocolError(
                        generated.error_code or "PLANNER_GENERATION_LIMIT_EXCEEDED",
                        generated.error_message or "按需生成工作流失败，请人工确认或切换确定性模板。",
                    )
                decision = generated.decision
                workflow_source = "generated"
            else:
                decision = route_workflow_template(
                    prompt, context, models_catalog=catalog, budget_policy=dag_sched.budget_manager.policy,
                    provider_quotas=quotas, allow_write=allow_write,
                )
                workflow_source = "auto_route"
            graph = decision.graph
            for path in decision.matched_protected_paths:
                if path not in declared_protected_paths:
                    declared_protected_paths.append(path)
            enforce_generated_policy = True
        else:
            graph = build_default_four_stage_workflow(
                raw_stage_map if raw_stage_map is not None else pick_adaptive_stage_models(catalog or []),
                pause_after_plan_approved=pause_after_plan_approved,
            )
        if "review_mode" in params:
            graph = parse_and_validate_workflow_graph({**graph.to_dict(), "review_mode": params["review_mode"]})
        graph = apply_pause_after_plan_to_graph(
            graph, pause_after_plan_approved=pause_after_plan_approved
        )
        pause_violations = validate_pause_after_plan_requirement(
            graph,
            pause_after_plan_approved=pause_after_plan_approved,
            allow_write=allow_write,
        )
        if pause_violations:
            raise WorkerProtocolError(
                "PAUSE_AFTER_PLAN_NODE_MISSING",
                pause_violations[0].message,
            )

        if self._shutdown_event.is_set():
            raise WorkerProtocolError("WORKER_SHUTDOWN", "工作区正在关闭。")
        mission, _ = dag_sched.create_workflow_mission(
            repo_root=repo_root,
            title=title,
            prompt=prompt,
            workflow=graph,
            serial=True, attachments=params.get("attachments"),
            require_acceptance=True,
            parent_mission_id=params.get("parent_mission_id"),
            wish_text=params.get("wish_text"),
            iteration=iteration,
            target_branch=target_branch,
            max_concurrency=raw_max_concurrency,
            mock_mode=mock_mode,
            gate_commands=gate_commands,
            stage_models=(
                raw_stage_policies
                if isinstance(raw_stage_policies, dict)
                else (raw_stage_models if isinstance(raw_stage_models, dict) else None)
            ),
            allow_write=allow_write,
            workflow_source=workflow_source,
            enforce_generated_policy=enforce_generated_policy,
            models_catalog=catalog,
            declared_protected_paths=declared_protected_paths,
            project_policy_id=project_policy_id,
            gate_mode=gate_mode,
            gate_source=gate_source,
            supervisor_pid=self._supervisor_pid,
            supervisor_create_time_ns=self._supervisor_create_time_ns,
            worker_pid=os.getpid(),
            worker_create_time_ns=get_process_create_time_ns(os.getpid()),
        )
        self._mission_mock_scenarios[mission.mission_id] = mock_scenario
        if mission.status == "queued":
            self._queue_due = 0
            return _serialize_mission_bundle(store, mission.mission_id, workspace_handle=self._bound_workspace_handle)
        self._record_launcher_manifest_mission(
            self._bound_db_path, mission.mission_id, mission.owner_generation
        )
        self._spawn_dag_mission_task(
            store,
            dag_sched,
            mission.mission_id,
            mock_mode=mock_mode,
            mock_scenario=mock_scenario,
        )
        return _serialize_mission_bundle(
            store,
            mission.mission_id,
            workspace_handle=self._bound_workspace_handle,
        )

    def _handle_request(self, req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method in ("project_bill", "version_file_changes"):
            store, _ = self._require_bound()
            root = self._validate_bound_repo_path(params)
            if self._bound_workspace_handle != params.get("workspace_handle"):
                raise MissionError("WORKSPACE_MISMATCH", "项目已切换，请重新打开。")
            if method == "version_file_changes":
                return version_file_changes(store, root, params.get("left"), params.get("right"))
            mission = store.get_mission(str(params.get("mission_id", "")))
            if not mission or Path(mission.repo_root).resolve() != root or mission.status == "planner_scope":
                raise MissionError("MISSION_NOT_FOUND", "当前项目中找不到这条任务。")
            return store.project_bill(mission)
        if method in ("project_notes", "advance_queue"):
            store, _ = self._require_bound()
            self._validate_bound_repo_path(params)
            if self._bound_workspace_handle != params.get("workspace_handle"):
                raise MissionError("WORKSPACE_MISMATCH", "项目已切换，请重新打开。")
            if method == "project_notes":
                notes = project_notes(params["notes"]) if "notes" in params else None
                return {"notes": store.project_notes(self._bound_common_dir, notes)}
            mid = str(params.get("mission_id", ""))
            if not mid or store.get_mission(mid) is None:
                raise MissionError("MISSION_NOT_FOUND", "排队任务不存在。")
            self._advance_queue(mid)
            return _serialize_mission_bundle(store, mid, workspace_handle=self._bound_workspace_handle)
        if method in ("continue_wish", "add_requirement", "preview_iteration"):
            store, scheduler = self._require_bound()
            root = self._validate_bound_repo_path(params)
            mid = str(params.get("mission_id") or "")
            generation = params.get("owner_generation")
            text = request_text(params.get("request"))
            if type(generation) is not int or self._mission_generations.get(mid, generation) != generation:
                raise MissionError("STALE_MISSION_GENERATION", "任务已更新，请重新打开。")
            if method == "preview_iteration" or (method == "continue_wish" and "iteration" in params):
                if params.get("workspace_handle", self._bound_workspace_handle) != self._bound_workspace_handle:
                    raise MissionError("WORKSPACE_MISMATCH", "项目已切换，请重新打开。")
                preview = method == "preview_iteration"
                prepared = prepare_iteration(store, root, mid, generation, text, params.get("iteration", {}),
                                             getattr(self, "_last_models_catalog", None), preview=preview)
                if preview:
                    return prepared
                launch, frozen = prepared
                if frozen["source"] and any(not task.done() for task in self._candidate_tasks.get(mid, ())):
                    raise MissionError("ITERATION_BUSY", "当前版本正在处理，请稍后继续。")
                return self._start_mission(launch, iteration=frozen)
            if method == "continue_wish":
                return self._start_mission(continuation(store, root, mid, generation, text))
            scheduler.add_requirement(mid, str(params.get("node_id") or ""), generation, text)
            return _serialize_mission_bundle(store, mid, workspace_handle=self._bound_workspace_handle)
        if method == "web_check_result":
            if self._loop:
                self._loop.call_soon_threadsafe(self.web_previews.complete, params)
            return {}
        if method == "close_web_preview":
            self.web_previews.close(params.get("token"))
            return {}
        if method in ("open_web_preview", "web_screenshot"):
            store, _ = self._require_bound()
            candidate = store.get_workflow_candidate(str(params.get("candidate_id", "")))
            if not candidate or candidate.mission_id != params.get("mission_id"):
                raise MissionError("CANDIDATE_NOT_FOUND", "找不到本次任务的候选版本。")
            report = store.web_check(candidate)
            if "candidate_head_sha" in params and params["candidate_head_sha"] != candidate.candidate_head_sha:
                raise MissionError("STALE_VERSION", "版本已更新，请重新选择。")
            if method == "web_screenshot" and report.get("screenshot"):
                image = screenshot_path(store, candidate).read_bytes()
                if report.get("image_sha256") and hashlib.sha256(image).hexdigest() != report["image_sha256"]:
                    raise MissionError("WEB_PREVIEW_UNAVAILABLE", "验收截图与记录不一致，请重新验收。")
                return {"image": base64.b64encode(image).decode("ascii")}
            if method == "open_web_preview" and report.get("entry") and self._bound_repo_root:
                return self.web_previews.open(self._bound_repo_root, candidate, report["entry"])
            raise MissionError("WEB_PREVIEW_UNAVAILABLE", "当前版本没有可用的网页预览。")
        if method == "ping":
            return {
                "pong": True,
                "protocol_version": 2,
                "pid": os.getpid(),
                "bound_workspace": str(self._bound_repo_root) if self._bound_repo_root else None,
                "db_path": str(self._bound_db_path) if self._bound_db_path else None,
            }

        if method == "bind_workspace":
            raw_repo = str(params.get("repo_path") or params.get("repo_root") or params.get("cwd") or "").strip()
            if not raw_repo:
                raise WorkerProtocolError("INVALID_PARAMS", "`repo_path` or `repo_root` is required.")
            repo_root = Path(raw_repo).resolve()
            if params.get("create_project") is True:
                try:
                    WorkspaceManager().initialize_empty_repository(repo_root)
                except FileExistsError as exc:
                    raise WorkerProtocolError(
                        "PROJECT_FOLDER_NOT_EMPTY", "请选择一个空文件夹。已有项目请用「绑定 Git 仓库」。"
                    ) from exc
                except (OSError, NiceError) as exc:
                    raise WorkerProtocolError(
                        "PROJECT_INIT_FAILED", "无法创建项目。请确认本机已安装 Git，并且所选文件夹可写。"
                    ) from exc
            workspace_handle = str(params.get("workspace_handle") or (
                self._bound_workspace_handle if self._bound_repo_root == repo_root else ""
            ))
            common_dir, derived_db, repo_id = derive_authoritative_db_path(
                repo_root, state_root=self._state_root
            )
            eff_db = self._unsafe_test_db if self._unsafe_test_db is not None else derived_db
            if self._store is not None and self._bound_db_path != eff_db:
                # Await cancellation outside the lock used by the finalizers.
                self._cleanup_active_workspace_state("WORKSPACE_SWITCHED")
            with self._io_lock:
                if self._store is None or self._bound_db_path != eff_db:
                    if self._store is not None:
                        self._store.close()
                        self._store = None
                        self._approval_broker = None
                        self._dag_scheduler = None
                    store = NiceStore(eff_db)
                    store.reconcile_merged_reviews()
                    gate_mode = self._gate_sandbox_mode or (
                        "unsandboxed_test_only" if self._default_mock_mode else "codex_windows_elevated"
                    )
                    gate_runner = QualityGateRunner(
                        sandbox_mode=gate_mode,
                        require_network_isolation=(gate_mode != "unsandboxed_test_only"),
                    )
                    broker = ApprovalBroker(store=store, io_lock=self._io_lock)
                    dag_sched = WorkflowDagScheduler(
                        store=store,
                        approval_broker=broker,
                        workspace_manager=WorkspaceManager(),
                        gate_runner=gate_runner,
                        require_sandboxed_gates=(gate_mode != "unsandboxed_test_only"),
                        stream_callback=self._emit_display_event,
                        web_previews=self.web_previews,
                        on_approval_created=self._on_runtime_approval_created,
                        on_state_changed=self._push_mission_snapshot,
                        io_lock=self._io_lock,
                    )
                    self._store = store
                    self._approval_broker = broker
                    self._dag_scheduler = dag_sched
                    self._bound_repo_root = repo_root
                    self._bound_common_dir = common_dir
                    self._bound_db_path = eff_db

                snap = capture_git_snapshot(repo_root)
                target_branch = snap.branch or "main"
                head_sha = snap.head_sha or get_branch_head_sha(repo_root, target_branch)
                warnings: list[str] = []
                git_iso_ok = True
                try:
                    verify_safe_git_context(repo_root)
                except Exception as exc:
                    git_iso_ok = False
                    warnings.append(str(exc))
                if not snap.is_clean:
                    warnings.append("Main checkout has uncommitted local changes.")

                common_sha = hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()
                deferred = params.get("defer_discovery") is True and not self._default_mock_mode
                if deferred:
                    catalog, statuses = [], []
                else:
                    catalog, statuses = self._build_models_catalog(repo_root, mock_mode=self._default_mock_mode)
                self._last_models_catalog = list(catalog)
                self._bound_workspace_handle = workspace_handle
                return {
                    "repo_root": str(repo_root),
                    "repo_label": repo_root.name or str(repo_root),
                    "repo_common_dir": str(common_dir),
                    "repo_common_dir_sha256": common_sha,
                    "repo_id": repo_id,
                    "db_path": str(eff_db),
                    "target_branch": target_branch,
                    "head_sha": head_sha,
                    "working_tree_clean": bool(snap.is_clean),
                    "models_catalog": catalog,
                    "providers_status": statuses,
                    "discovery_pending": deferred,
                    "git_isolation_ok": git_iso_ok,
                    "gate_environment": probe_gate_environment(),
                    "warnings": warnings,
                    "missions_schema_ready": True,
                }

        if method == "discover_models":
            if params.get("preview") is True:
                # Preset editing without a project uses only the user's global CLI configuration.
                with tempfile.TemporaryDirectory(prefix="nice-models-", ignore_cleanup_errors=True) as tmp:
                    catalog, statuses = self._build_models_catalog(Path(tmp), mock_mode=self._default_mock_mode)
            else:
                with self._io_lock:
                    cwd = self._validate_bound_repo_path(params)
                    previous = self._last_models_catalog
                catalog, statuses = self._build_models_catalog(cwd, mock_mode=self._default_mock_mode)
                with self._io_lock:
                    # Never publish a late refresh after a rebind, even to the same project.
                    if params.get("background") is True and previous is not self._last_models_catalog:
                        raise WorkerProtocolError("STALE_DISCOVERY", "已切换项目或重新扫描。")
                    self._last_models_catalog = list(catalog)
            return {"models_catalog": catalog, "providers_status": statuses}

        if method == "list_missions":
            store, _ = self._require_bound()
            limit = max(1, min(int(params.get("limit") or 50), 200))
            summaries: list[dict[str, Any]] = []
            rows = store.list_mission_summary_rows(limit=limit)
            for m, has_pend, is_dag, lineage in rows:
                item = asdict(m)
                item.update(
                    _build_electron_summary(
                        m,
                        has_pending_approval=has_pend and is_dag,
                        workflow_is_dag=is_dag,
                        workspace_handle=self._bound_workspace_handle,
                    )
                )
                item.update(iteration_summary(lineage))
                summaries.append(item)
            return {"missions": summaries}

        if method in ("get_mission", "get_mission_detail"):
            store, _ = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            if not mission_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` is required.")
            since_seq = int(params.get("since_seq") or 0)
            events_limit = max(1, min(int(params.get("events_limit") or 200), 1000))
            return _serialize_mission_bundle(
                store,
                mission_id,
                since_seq=since_seq,
                events_limit=events_limit,
                workspace_handle=self._bound_workspace_handle,
                include_approval_history=method == "get_mission",
            )

        if method == "get_model_speech":
            store, _ = self._require_bound()
            mission_id = str(params.get("mission_id") or "")
            cursor = str(params.get("cursor", "0"))
            if not mission_id or not cursor.isascii() or not cursor.isdigit() or len(cursor) > 19 or int(cursor) > 2**63 - 1:
                raise WorkerProtocolError("INVALID_PARAMS", "Invalid model speech cursor or mission.")
            mission = store.get_mission(mission_id)
            if (not mission or self._bound_workspace_handle != params.get("workspace_handle")
                    or self._validate_bound_repo_path({}) != Path(mission.repo_root).resolve()):
                raise WorkerProtocolError("WORKSPACE_MISMATCH", "Mission is not in the bound workspace.")
            if params.get("owner_generation") != mission.owner_generation:
                raise WorkerProtocolError("STALE_GENERATION", "Mission generation has changed.")
            return store.list_model_speech_page(mission_id, int(cursor))

        if method == "get_workflow_node_output":
            store, _ = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            if not mission_id or not node_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `node_id` are required.")
            attempt_no = int(params.get("attempt_no") or 1)
            raw_offset = int(params.get("offset") or 0)
            raw_limit = int(params.get("limit") or 120_000)
            if raw_offset < 0 or raw_limit < 1 or raw_limit > 180_000:
                raise WorkerProtocolError(
                    "INVALID_PARAMS", "`offset` must be >= 0 and `limit` must be between 1 and 180000."
                )
            row = store.get_workflow_node_output_row(mission_id, node_id, attempt_no=attempt_no)
            if row is None:
                raise MissionError(
                    "WORKFLOW_NODE_NOT_FOUND",
                    f"Workflow node `{node_id}` not found in mission `{mission_id}`.",
                )
            full_text = str(row["output_text"] or "")
            total_chars = len(full_text)
            start_idx = min(raw_offset, total_chars)
            end_idx = min(total_chars, start_idx + raw_limit)
            chunk = full_text[start_idx:end_idx]
            return {
                "mission_id": mission_id,
                "node_id": row["node_id"],
                "attempt_no": int(row["attempt_no"]),
                "status": row["status"],
                "review_verdict": row["review_verdict"],
                "offset": start_idx,
                "limit": raw_limit,
                "total_chars": total_chars,
                "has_more": end_idx < total_chars,
                "next_offset": end_idx if end_idx < total_chars else None,
                "output_text": chunk,
            }

        if method in ("preview_workflow_route", "generate_workflow_dag"):
            return self._plan_request(method, params)
        if method in ("get_project_policy", "sign_project_policy", "revoke_project_policy"):
            return self._project_policy_request(method, params)
        if method == "start_mission":
            return self._start_mission(params)

        if method == "resolve_approval":
            store, _ = self._require_bound()
            assert self._approval_broker is not None
            approval_id = str(params.get("approval_id") or "").strip()
            if not approval_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`approval_id` is required.")
            if "approved" in params:
                approved = bool(params.get("approved"))
            else:
                approved = str(params.get("decision") or "").strip().lower() in ("approve", "approved")
            if approved and params.get("human_confirmed_native_dialog") is False:
                raise WorkerProtocolError(
                    "NATIVE_AUTH_REQUIRED",
                    "High-risk approval requires explicit native dialog confirmation.",
                )
            decided_by = str(params.get("decided_by") or "human")
            comment = str(params.get("comment") or "")
            cancel_turn = bool(params.get("cancel_turn", False))
            expected_gen = params.get("expected_generation", params.get("owner_generation"))
            expected_sha = params.get("operation_summary_sha256")
            mission_id = str(params.get("mission_id") or "").strip()

            with self._io_lock:
                if not mission_id:
                    raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` is required for `resolve_approval`.")
                m_chk = store.get_mission(mission_id)
                if m_chk is None:
                    raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
                if expected_gen is not None and int(expected_gen) != m_chk.owner_generation:
                    raise MissionError("STALE_MISSION_GENERATION", "Stale mission generation for approval.")
                apr_check = next(
                    (a for a in store.list_mission_approvals(mission_id) if a.id == approval_id),
                    None,
                )
                if apr_check is None or apr_check.status != ApprovalStatus.PENDING:
                    raise WorkerProtocolError(
                        "APPROVAL_NOT_ACTIVE",
                        f"Approval `{approval_id}` is expired, revoked, or not pending.",
                    )
                if apr_check.mission_generation != m_chk.owner_generation:
                    raise MissionError("STALE_MISSION_GENERATION", "Approval belongs to a stale mission generation.")
                now_utc = datetime.now(timezone.utc).isoformat()
                if apr_check.deadline_at and now_utc > apr_check.deadline_at:
                    raise WorkerProtocolError("APPROVAL_EXPIRED", f"Approval `{approval_id}` deadline has expired.")
                is_high_apr = (
                    apr_check.risk_level == RiskLevel.HIGH
                    or bool((apr_check.request_payload or {}).get("is_high_risk"))
                )
                if approved and is_high_apr and params.get("human_confirmed_native_dialog") is not True:
                    raise WorkerProtocolError(
                        "NATIVE_AUTH_REQUIRED",
                        "High-risk or protected-path approval requires explicit `human_confirmed_native_dialog=true`.",
                    )
                if (
                    expected_sha is not None
                    and apr_check.operation_summary_sha256
                    and apr_check.operation_summary_sha256 != str(expected_sha)
                ):
                    raise MissionError("HASH_MISMATCH", "Approval operation summary hash mismatch.")

                if self._approval_broker.submit_mission_decision(
                    approval_id,
                    approved=approved,
                    decided_by=decided_by,
                    comment=comment,
                    cancel_turn=cancel_turn,
                ):
                    out: dict[str, Any] = {"resolved": True, "approval_id": approval_id, "approved": approved}
                    out.update(
                        _serialize_mission_bundle(
                            store, mission_id, workspace_handle=self._bound_workspace_handle
                        )
                    )
                    return out

                raise WorkerProtocolError(
                    "APPROVAL_NOT_ACTIVE",
                    f"Approval `{approval_id}` has no active runtime waiter.",
                )

        if method == "confirm_workflow_checkpoint":
            store, dag_sched = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            action = str(params.get("action") or "continue").strip()
            comment = str(params.get("comment") or "")
            owner_gen = params.get("owner_generation")
            attempt_no = params.get("attempt_no")
            if (
                not mission_id or not node_id or type(owner_gen) is not int or owner_gen < 1
                or type(attempt_no) is not int or attempt_no < 1
            ):
                raise WorkerProtocolError("INVALID_PARAMS", "mission_id, node_id, owner_generation and attempt_no are required.")
            m_cur = store.get_mission(mission_id)
            if m_cur is None:
                raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
            if owner_gen != m_cur.owner_generation:
                raise MissionError("STALE_MISSION_GENERATION", "Stale mission owner_generation.")

            eff_gen = owner_gen
            if action in ("continue", "rework"):
                cur_pid = os.getpid()
                cur_ctime = get_process_create_time_ns(cur_pid)
                same_owner = _matches_same_live_owner(
                    m_cur,
                    current_supervisor_pid=self._supervisor_pid,
                    current_supervisor_create_time_ns=self._supervisor_create_time_ns,
                    current_worker_pid=cur_pid,
                    current_worker_create_time_ns=cur_ctime,
                )
                if not same_owner:
                    if not self._wait_for_retiring_dag_task(mission_id, dag_sched, timeout_s=2.0):
                        raise WorkerProtocolError(
                            "MISSION_ALREADY_RUNNING",
                            f"Workflow `{mission_id}` is already running in this worker.",
                        )
                    rec_dag = dag_sched.recover_workflow_run(
                        mission_id,
                        new_supervisor_pid=self._supervisor_pid,
                        new_supervisor_create_time_ns=self._supervisor_create_time_ns,
                        new_worker_pid=cur_pid,
                        new_worker_create_time_ns=cur_ctime,
                        force_confirm_tree_clean=False,
                    )
                    if not rec_dag.get("recovered"):
                        self._push_mission_snapshot(mission_id)
                        raise MissionError(
                            str(rec_dag.get("reason") or "WORKFLOW_RECOVERY_REQUIRED"),
                            "检查点尚未确认，请先恢复任务或确认旧进程已退出。",
                        )
                    if rec_dag.get("owner_generation") is not None:
                        eff_gen = int(rec_dag["owner_generation"])
                        self._record_launcher_manifest_mission(self._bound_db_path, mission_id, eff_gen)

            cp_res = dag_sched.confirm_node_checkpoint(
                mission_id,
                node_id,
                action=action,
                comment=comment,
                expected_generation=eff_gen,
                expected_attempt_no=attempt_no,
            )
            if action == "abort":
                task_obj = self._mission_tasks.get(mission_id)
                if task_obj is not None and not task_obj.done() and self._loop is not None:
                    self._loop.call_soon_threadsafe(task_obj.cancel)
                for ct in list(self._candidate_tasks.get(mission_id) or ()):
                    if not ct.done() and self._loop is not None:
                        self._loop.call_soon_threadsafe(ct.cancel)
            elif cp_res.get("should_resume"):
                self._ensure_dag_task_running_or_relaunch(
                    store,
                    dag_sched,
                    mission_id,
                    woke_active_loop=bool(cp_res.get("woke_active_loop")),
                )
            bundle = _serialize_mission_bundle(
                store, mission_id, workspace_handle=self._bound_workspace_handle
            )
            bundle["checkpoint"] = cp_res
            return bundle

        if method == "recover_mission":
            store, dag_sched = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            if not mission_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` is required.")
            action = str(params.get("action") or "").strip()
            owner_gen = params.get("owner_generation")
            m_cur = store.get_mission(mission_id)
            if m_cur is None:
                raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
            if owner_gen is not None and int(owner_gen) != m_cur.owner_generation:
                raise MissionError("STALE_MISSION_GENERATION", "Stale mission owner_generation.")

            if action not in ("abort", "resume", "force_takeover"):
                raise MissionError(
                    "WORKFLOW_RECOVERY_UNSUPPORTED",
                    f"工作流恢复不支持 `{action}` 操作（请使用候选标签页或节点检查点操作）。",
                )

            wf_run = store.get_workflow_run(mission_id)
            if wf_run and wf_run.status == "queued" and action != "abort":
                raise MissionError("QUEUE_ORDER", "请等待前一任务完成。")
            if wf_run is None:
                if action != "abort":
                    raise MissionError("LEGACY_MISSION_READ_ONLY", "旧四阶段任务可查看历史或终止。请新建 DAG 任务继续。")
                for pid, started in ((m_cur.supervisor_pid, m_cur.supervisor_create_time_ns),
                                     (m_cur.worker_pid, m_cur.worker_create_time_ns)):
                    if pid is not None and probe_process_identity(pid, started) != "dead":
                        raise MissionError("OWNER_TREE_EXIT_UNPROVEN", "无法确认旧版任务进程已退出，请先关闭旧版 Nice。")
                store.abort_legacy_mission(mission_id, m_cur.owner_generation)
                self._push_mission_snapshot(mission_id)
                return _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)

            if action in ("resume", "force_takeover"):
                if action != "force_takeover":
                    if params.get("force_confirm_tree_clean") or params.get("confirm_takeover"):
                        raise WorkerProtocolError(
                            "FORBIDDEN_TAKEOVER_FLAG",
                            f"Recovery action `{action}` cannot override owner job tree exit check; use `force_takeover` with native confirmation.",
                        )
                    force_clean_dag = False
                else:
                    if params.get("human_confirmed_native_dialog") is not True:
                        raise WorkerProtocolError(
                            "NATIVE_AUTH_REQUIRED",
                            "`force_takeover` requires explicit `human_confirmed_native_dialog=true`.",
                        )
                    if m_cur.pause_reason != "OWNER_TREE_EXIT_UNPROVEN":
                        raise WorkerProtocolError(
                            "INVALID_RECOVERY_STATE",
                            f"`force_takeover` only permitted when paused with `OWNER_TREE_EXIT_UNPROVEN` (current `{m_cur.pause_reason}`).",
                        )
                    force_clean_dag = True

                if action == "resume":
                    cur_task = self._mission_tasks.get(mission_id)
                    if cur_task is not None and not cur_task.done():
                        if (wf_run.status not in ("completed", "cancelled", "failed")
                                or not self._wait_for_terminal_task(cur_task)
                                or self._mission_tasks.get(mission_id) is not cur_task):
                            raise WorkerProtocolError(
                                "MISSION_ALREADY_RUNNING",
                                f"Workflow `{mission_id}` is already running in this worker.",
                            )
                        after = store.get_mission(mission_id)
                        if after is None or after.owner_generation != m_cur.owner_generation:
                            raise MissionError("STALE_MISSION_GENERATION", "Mission ownership changed during recovery.")

                rec_dag = dag_sched.recover_workflow_run(
                    mission_id,
                    new_supervisor_pid=self._supervisor_pid,
                    new_supervisor_create_time_ns=self._supervisor_create_time_ns,
                    new_worker_pid=os.getpid(),
                    new_worker_create_time_ns=get_process_create_time_ns(os.getpid()),
                    force_confirm_tree_clean=force_clean_dag,
                )
                if rec_dag.get("owner_generation") is not None:
                    self._record_launcher_manifest_mission(
                        self._bound_db_path, mission_id, int(rec_dag["owner_generation"])
                    )
                if rec_dag.get("recovered") is True and rec_dag.get("status") == "running":
                    self._spawn_dag_mission_task(
                        store,
                        dag_sched,
                        mission_id,
                        mock_mode=self._default_mock_mode,
                        mock_scenario=self._mission_mock_scenarios.get(mission_id, "standard"),
                    )
                bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
                bundle.update(rec_dag)
                return bundle

            generation = int(owner_gen) if owner_gen is not None else self._mission_generations.get(
                mission_id, m_cur.owner_generation,
            )
            self._cancel_dag(store, dag_sched, mission_id, generation, "ABORTED_BY_USER")
            return _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)

        if method == "cancel_mission":
            store, dag_sched = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            if not mission_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` is required.")
            m_chk = store.get_mission(mission_id)
            if m_chk is None:
                raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
            generation = int(params.get("owner_generation", self._mission_generations.get(
                mission_id, m_chk.owner_generation,
            )))
            final_status, changed_rows = self._cancel_dag(
                store, dag_sched, mission_id, generation, "CANCELLED_BY_USER"
            )
            already_terminal = changed_rows == 0
            return {
                "cancelled": not already_terminal,
                "already_terminal": already_terminal,
                "status": final_status,
                "mission_id": mission_id,
            }

        # ---- Phase 3C: DAG Candidate Diff, Gates, Review, Rebase, Recovery & CAS Merge RPCs ----

        if method == "get_workflow_candidate_diff":
            store, _ = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            if not mission_id or not candidate_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `candidate_id` are required.")
            m_cur = store.get_mission(mission_id)
            if m_cur is None:
                raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
            offset_chars = int(params.get("offset_chars") or params.get("offset") or 0)
            limit_chars = int(params.get("limit_chars") or params.get("limit") or 60_000)
            return get_candidate_diff_paginated(
                m_cur.repo_root,
                store,
                candidate_id,
                offset_chars=offset_chars,
                limit_chars=limit_chars,
            )

        if method == "authorize_workflow_candidate_protected_paths":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            if not mission_id or not candidate_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `candidate_id` are required.")
            approved = bool(params.get("approved"))
            if approved and params.get("human_confirmed_native_dialog") is not True:
                raise WorkerProtocolError(
                    "NATIVE_AUTH_REQUIRED",
                    "Protected path authorization requires explicit `human_confirmed_native_dialog=true`.",
                )
            m_cur = store.get_mission(mission_id)
            if m_cur is None:
                raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
            owner_gen = params.get("owner_generation")
            if owner_gen is not None and int(owner_gen) != m_cur.owner_generation:
                raise MissionError("STALE_MISSION_GENERATION", "Stale mission owner_generation.")

            running = self._mission_tasks.get(mission_id)
            if running is not None and not running.done():
                raise MissionError("MISSION_ALREADY_RUNNING", "请等待当前运行节点结束后，再处理受保护路径授权。")

            auth_res = authorize_candidate_protected_paths(
                store,
                mission_id,
                candidate_id,
                approved=approved,
                expected_candidate_head_sha=params.get("expected_candidate_head_sha"),
                expected_target_base_sha=params.get("expected_target_base_sha"),
                comment=str(params.get("comment") or ""),
            )
            next_status = self._dag_scheduler._sync_workflow_pause_status_after_node_action(mission_id)
            if next_status == "running" and mission_id not in self._mission_tasks:
                self._spawn_dag_mission_task(
                    store,
                    self._dag_scheduler,
                    mission_id,
                    mock_mode=self._default_mock_mode,
                    mock_scenario="standard",
                )
            elif next_status == "running":
                cur_t = self._mission_tasks.get(mission_id)
                if cur_t is None or cur_t.done():
                    self._spawn_dag_mission_task(
                        store,
                        self._dag_scheduler,
                        mission_id,
                        mock_mode=self._default_mock_mode,
                        mock_scenario="standard",
                    )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle["protected_path_decision"] = auth_res
            return bundle

        if method == "configure_workflow_gates":
            store, _ = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            raw_gates = params.get("gate_commands")
            if not mission_id or not isinstance(raw_gates, list):
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and array `gate_commands` are required.")
            gate_cmds = self._named_gates(raw_gates)
            norm_gates, gates_sha = normalize_gate_commands(gate_cmds)
            changed = store.update_workflow_run_gate_commands(
                mission_id,
                json.dumps(norm_gates, separators=(",", ":"), ensure_ascii=False),
                gates_sha,
            )
            if changed == 0:
                raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
            self._push_mission_snapshot(mission_id)
            return _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)

        if method == "run_workflow_candidate_gates":
            store, dag_sched = self._require_bound()
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            if not mission_id or not candidate_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `candidate_id` are required.")
            m_cur = store.get_mission(mission_id)
            wf_cur = store.get_workflow_run(mission_id)
            cand = store.get_workflow_candidate(candidate_id)
            if m_cur is None or wf_cur is None or cand is None or cand.mission_id != mission_id:
                raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")
            assert self._loop is not None
            repo_r = Path(m_cur.repo_root).resolve()

            checkpoint = dag_sched.gate_retry_checkpoint(wf_cur, cand)

            async def _run_gates_bg() -> dict[str, Any]:
                all_passed, gate_evs, gate_ids_sha = await run_candidate_gates(
                    store,
                    wf_cur,
                    cand,
                    gate_runner=dag_sched.gate_runner,
                    web_previews=self.web_previews,
                    require_sandboxed_gates=dag_sched.require_sandboxed_gates,
                    expected_repo_root=repo_r,
                    managed_worktree_root=dag_sched._worktree_root_for(repo_r),
                )
                if (all_passed and checkpoint and not self._shutdown_event.is_set()
                        and self._mission_generations.get(mission_id) == m_cur.owner_generation
                        and dag_sched.gate_retry_checkpoint(wf_cur, cand) == checkpoint):
                    # confirm_node_checkpoint revalidates current evidence, attempt and owner.
                    resumed = dag_sched.confirm_node_checkpoint(
                        mission_id, checkpoint.node_id, expected_generation=m_cur.owner_generation,
                        expected_attempt_no=checkpoint.attempt_no,
                    )
                    if resumed["should_resume"]:
                        # Relaunch waits for this event loop, so it must run off-loop.
                        await asyncio.to_thread(
                            self._ensure_dag_task_running_or_relaunch, store, dag_sched, mission_id,
                            woke_active_loop=resumed["woke_active_loop"],
                        )
                self._push_mission_snapshot(mission_id)
                bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
                bundle["gate_run_result"] = {
                    "candidate_id": candidate_id,
                    "passed": all_passed,
                    "gate_receipt_ids_sha256": gate_ids_sha,
                    "count": len(gate_evs),
                    **(_gate_failure_projection(store, gate_evs) or ({} if all_passed else _web_failure_projection(store.web_check(cand)))),
                }
                return bundle

            self._spawn_candidate_rpc(req_id, mission_id, _run_gates_bg())
            return self._ASYNC_RPC_DEFERRED

        if method == "run_workflow_candidate_review":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            rev_provider = str(params.get("reviewer_provider") or "").strip()
            rev_model = str(params.get("reviewer_model") or "").strip()
            rev_reasoning = str(params.get("reasoning_level") or "high").strip()
            if not mission_id or not candidate_id or not rev_provider or not rev_model:
                raise WorkerProtocolError(
                    "INVALID_PARAMS",
                    "`mission_id`, `candidate_id`, `reviewer_provider`, and `reviewer_model` are required.",
                )
            m_cur = store.get_mission(mission_id)
            wf_cur = store.get_workflow_run(mission_id)
            cand_chk = store.get_workflow_candidate(candidate_id)
            if m_cur is None or wf_cur is None or cand_chk is None or cand_chk.mission_id != mission_id:
                raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")

            mock_rev = bool(params.get("mock_mode", self._default_mock_mode))
            if mock_rev and not self._default_mock_mode:
                raise WorkerProtocolError("MOCK_MODE_DISABLED", "mock_mode requires `--mock-mode` worker.")

            async def _mock_candidate_review(msn, cand, diff_b, target_sha, prov, model):
                return {
                    "output_text": json.dumps(
                        {
                            "verdict": "REVIEW_PASS",
                            "acceptance_results": mock_results(load_checklist(store, wf_cur, cand).items),
                            "approved": True,
                            "blocking_issues": [],
                            "reviewed_base_sha": cand.target_base_commit_sha,
                            "reviewed_head_sha": cand.candidate_head_sha,
                            "full_diff_reviewed": True,
                        }
                    )
                }

            assert self._loop is not None

            async def _run_review_bg() -> dict[str, Any]:
                for retry in (False, True):
                    try:
                        rev_ev = await run_candidate_review(
                            store,
                            input_context(store, with_requirements(m_cur, [
                                r for r in store.workflow_requirements(mission_id) if r["node_id"] == cand_chk.node_id
                            ]), json.loads(wf_cur.snapshot_json), None,
                                {n.node_id: n for n in store.list_latest_workflow_node_runs(mission_id)}),
                            wf_cur,
                            candidate_id,
                            reviewer_provider=rev_provider,
                            reviewer_model=rev_model,
                            reasoning_level=rev_reasoning,
                            timeout_retry=retry,
                            require_sandboxed_gates=self._dag_scheduler.require_sandboxed_gates,
                            review_executor=_mock_candidate_review if mock_rev else None,
                            custom_argv_by_provider=self._dag_scheduler.custom_argv_by_provider,
                            budget_manager=self._dag_scheduler.budget_manager,
                        )
                        break
                    except TimeoutError as exc:
                        if retry:
                            raise MissionError("REVIEW_TIMEOUT", "审阅重试后仍超时，已保留候选，可更换模型再试。") from exc
                self._push_mission_snapshot(mission_id)
                bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
                reviewed_candidate = store.get_workflow_candidate(candidate_id)
                flags = candidate_review_warnings(reviewed_candidate, rev_ev, store.get_review_receipt(rev_ev.receipt_id)) if reviewed_candidate else {}
                bundle["candidate_review"] = {**asdict(rev_ev), **flags}
                return bundle

            # Each read-only turn enforces its own limit. Allow both turns plus cleanup.
            self._spawn_candidate_rpc(req_id, mission_id, _run_review_bg(), timeout_s=31 * 60)
            return self._ASYNC_RPC_DEFERRED

        if method == "rebase_workflow_candidate":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            if not mission_id or not candidate_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `candidate_id` are required.")
            m_cur = store.get_mission(mission_id)
            wf_cur = store.get_workflow_run(mission_id)
            if m_cur is None or wf_cur is None:
                raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
            new_cand = rebase_workflow_candidate(
                store,
                self._dag_scheduler.workspace_manager,
                m_cur,
                wf_cur,
                candidate_id,
                managed_worktree_root=self._dag_scheduler._worktree_root_for(Path(m_cur.repo_root).resolve()),
            )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle["rebased_candidate_id"] = new_cand.candidate_id
            return bundle

        if method == "confirm_workflow_candidate_merge":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            candidate_id = str(params.get("candidate_id") or "").strip()
            if not mission_id or not candidate_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `candidate_id` are required.")
            if params.get("human_confirmed_native_dialog") is not True:
                raise WorkerProtocolError(
                    "NATIVE_AUTH_REQUIRED",
                    "Dual-SHA candidate merge requires explicit `human_confirmed_native_dialog=true`.",
                )
            required_keys = (
                "receipt_id",
                "binding_snapshot_sha256",
                "target_base_commit_sha",
                "candidate_ref",
                "reviewed_candidate_sha",
                "target_ref",
                "old_target_sha",
                "diff_sha256",
                "gate_receipt_ids_sha256",
            )
            snap_vals: dict[str, str] = {}
            for k in required_keys:
                raw_v = params.get(k)
                if not isinstance(raw_v, str) or not raw_v.strip():
                    raise WorkerProtocolError(
                        "MERGE_SNAPSHOT_REQUIRED",
                        f"Missing required confirmed merge snapshot field `{k}`.",
                    )
                snap_vals[k] = raw_v.strip()

            owner_gen = params.get("owner_generation")
            auth = self._dag_scheduler.merge_service.execute_candidate_merge(
                mission_id,
                candidate_id,
                approval_id=str(params.get("approval_id") or f"wma_{uuid.uuid4().hex[:12]}"),
                owner_generation=int(owner_gen) if owner_gen is not None else None,
                expected_receipt_id=snap_vals["receipt_id"],
                expected_binding_snapshot_sha256=snap_vals["binding_snapshot_sha256"],
                expected_target_base_commit_sha=snap_vals["target_base_commit_sha"],
                expected_candidate_ref=snap_vals["candidate_ref"],
                expected_reviewed_candidate_sha=snap_vals["reviewed_candidate_sha"],
                expected_target_ref=snap_vals["target_ref"],
                expected_old_target_sha=snap_vals["old_target_sha"],
                expected_diff_sha256=snap_vals["diff_sha256"],
                expected_gate_receipt_ids_sha256=snap_vals["gate_receipt_ids_sha256"],
            )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle["merge_authorization"] = asdict(auth)
            return bundle

        if method == "recover_workflow_write_node":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            action = str(params.get("action") or "").strip()
            if not mission_id or not node_id or not action:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id`, `node_id`, and `action` are required.")
            if params.get("human_confirmed_native_dialog") is not True:
                raise WorkerProtocolError(
                    "NATIVE_AUTH_REQUIRED",
                    "Write node recovery requires explicit `human_confirmed_native_dialog=true`.",
                )
            raw_gen = params.get("owner_generation")
            raw_att = params.get("attempt_no")
            if raw_gen is None or isinstance(raw_gen, bool) or not isinstance(raw_gen, int):
                raise WorkerProtocolError("INVALID_PARAMS", "Integer `owner_generation` is required.")
            if raw_att is None or isinstance(raw_att, bool) or not isinstance(raw_att, int):
                raise WorkerProtocolError("INVALID_PARAMS", "Integer `attempt_no` is required.")
            res = self._dag_scheduler.recover_write_node(
                mission_id,
                node_id,
                action=action,
                expected_generation=int(raw_gen),
                expected_attempt_no=int(raw_att),
                current_supervisor_pid=self._supervisor_pid,
                current_supervisor_create_time_ns=self._supervisor_create_time_ns,
                current_worker_pid=os.getpid(),
                current_worker_create_time_ns=get_process_create_time_ns(os.getpid()),
            )
            if res.get("workflow_status") == "running":
                cur_t = self._mission_tasks.get(mission_id)
                if cur_t is None or cur_t.done():
                    self._spawn_dag_mission_task(
                        store,
                        self._dag_scheduler,
                        mission_id,
                        mock_mode=self._default_mock_mode,
                        mock_scenario="standard",
                    )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle.update(res)
            return bundle

        if method == "resolve_workflow_conflict":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            action = str(params.get("action") or "").strip()
            cand_id = params.get("candidate_id")
            if not mission_id or not node_id or not action:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id`, `node_id`, and `action` are required.")
            res = self._dag_scheduler.resolve_write_conflict(
                mission_id,
                node_id,
                action=action,
                candidate_id=str(cand_id) if cand_id else None,
            )
            if res.get("workflow_status") == "running":
                cur_t = self._mission_tasks.get(mission_id)
                if cur_t is None or cur_t.done():
                    self._spawn_dag_mission_task(
                        store,
                        self._dag_scheduler,
                        mission_id,
                        mock_mode=self._default_mock_mode,
                        mock_scenario="standard",
                    )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle.update(res)
            return bundle

        if method == "resume_workflow_quota_node":
            store, _ = self._require_bound()
            assert self._dag_scheduler is not None
            mission_id = str(params.get("mission_id") or "").strip()
            node_id = str(params.get("node_id") or "").strip()
            if not mission_id or not node_id:
                raise WorkerProtocolError("INVALID_PARAMS", "`mission_id` and `node_id` are required.")
            raw_gen = params.get("owner_generation")
            raw_att = params.get("attempt_no")
            if raw_gen is None or isinstance(raw_gen, bool) or not isinstance(raw_gen, int):
                raise WorkerProtocolError("INVALID_PARAMS", "Integer `owner_generation` is required.")
            if raw_att is None or isinstance(raw_att, bool) or not isinstance(raw_att, int):
                raise WorkerProtocolError("INVALID_PARAMS", "Integer `attempt_no` is required.")
            raw_cd = params.get("clear_cooldown", False)
            if not isinstance(raw_cd, bool):
                raise WorkerProtocolError("INVALID_PARAMS", "Boolean `clear_cooldown` is required when provided.")
            clear_cd = raw_cd
            res = self._dag_scheduler.resume_quota_paused_node(
                mission_id,
                node_id,
                expected_generation=int(raw_gen),
                expected_attempt_no=int(raw_att),
                clear_cooldown=clear_cd,
            )
            if res.get("should_resume"):
                self._ensure_dag_task_running_or_relaunch(
                    store,
                    self._dag_scheduler,
                    mission_id,
                    woke_active_loop=bool(res.get("woke_active_loop")),
                )
            self._push_mission_snapshot(mission_id)
            bundle = _serialize_mission_bundle(store, mission_id, workspace_handle=self._bound_workspace_handle)
            bundle.update(res)
            return bundle

        if method in ("shutdown_graceful", "control_shutdown"):
            self._shutdown_event.set()
            self._suspend_or_cancel_tasks_on_shutdown("WINDOW_CLOSED", wait_timeout_s=0.5)
            return {"shutting_down": True, "closed": True}

        raise WorkerProtocolError("UNKNOWN_METHOD", f"Unknown method `{method}`.")

    def _spawn_candidate_rpc(self, req_id: Any, mission_id: str, coro: Any, *, timeout_s: float = 300.0) -> None:
        assert self._loop is not None

        async def _runner() -> None:
            task = asyncio.current_task()
            try:
                result = await asyncio.wait_for(coro, timeout=timeout_s)
                if not self._shutdown_event.is_set() and not self._writer.broken:
                    self._emit_control({"id": req_id, "ok": True, "result": result})
            except asyncio.CancelledError:
                if not self._writer.broken:
                    self._emit_control(
                        {
                            "id": req_id,
                            "ok": False,
                            "error": {"code": "CANCELLED", "message": "Candidate job cancelled."},
                        }
                    )
            except Exception as exc:
                if not self._writer.broken:
                    self._emit_control({"id": req_id, "ok": False, "error": self._error_payload_for_exception(exc)})
            finally:
                with self._io_lock:
                    bucket = self._candidate_tasks.get(mission_id)
                    if bucket is not None and task is not None:
                        bucket.discard(task)
                        if not bucket:
                            self._candidate_tasks.pop(mission_id, None)

        async def _spawn() -> asyncio.Task[Any]:
            return asyncio.create_task(_runner())

        fut = asyncio.run_coroutine_threadsafe(_spawn(), self._loop)
        task_obj = fut.result(timeout=5.0)
        with self._io_lock:
            self._candidate_tasks.setdefault(mission_id, set()).add(task_obj)

    @staticmethod
    def _error_payload_for_exception(exc: BaseException) -> dict[str, str]:
        if isinstance(exc, UnsupportedSchemaVersionError):
            return {"code": "UNSUPPORTED_SCHEMA_VERSION", "message": str(exc)}
        if isinstance(exc, DatabaseProbeError):
            return {"code": "DATABASE_PROBE_ERROR", "message": str(exc)}
        if isinstance(exc, LockContendedError):
            return {"code": "LOCK_CONTENDED", "message": str(exc)}
        if isinstance(exc, MergePreconditionError):
            return {"code": "MERGE_PRECONDITION_FAILED", "message": str(exc)}
        if isinstance(exc, MergeOutcomeUnknownError):
            return {"code": "MERGE_OUTCOME_UNKNOWN", "message": str(exc)}
        if isinstance(exc, MissionError):
            payload = {"code": exc.code, "message": exc.message}
            if exc.code == "GATE_ENVIRONMENT_NOT_READY":
                payload["details"] = exc.details
            return payload
        if isinstance(exc, WorkerProtocolError):
            return {"code": exc.code, "message": exc.message}
        if isinstance(exc, NiceError):
            return {"code": "NICE_ERROR", "message": scrub_secret_text(str(exc))}
        return {"code": "INTERNAL_ERROR", "message": scrub_secret_text(str(exc))}

    def _dispatch_line(self, raw_line: bytes) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            obj = json.loads(line.decode("utf-8", errors="strict"))
        except Exception as exc:
            self._emit_control(
                {"id": 0, "ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}
            )
            return
        if not isinstance(obj, dict):
            self._emit_control(
                {"id": 0, "ok": False, "error": {"code": "INVALID_REQUEST", "message": "Request must be an object."}}
            )
            return

        req_id = obj.get("id", 0)
        method = str(obj.get("method") or "")
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}

        if method == "cancel":
            # Out-of-band cancel acknowledgement for Electron compatibility
            return

        def dispatch() -> None:
            try:
                result = self._handle_request(req_id, method, params)
                if result is not self._ASYNC_RPC_DEFERRED:
                    self._emit_control({"id": req_id, "ok": True, "result": result})
            except Exception as exc:
                self._emit_control({"id": req_id, "ok": False, "error": self._error_payload_for_exception(exc)})

        # Background probes have no store dependency. Let project selection and planning proceed.
        if method == "discover_models" and params.get("background") is True:
            if self._auto_scan and self._auto_scan.is_alive():
                self._emit_control({"id": req_id, "ok": False, "error": {
                    "code": "MODEL_REQUEST_BUSY", "message": "正在刷新模型列表。"}})
                return
            self._auto_scan = threading.Thread(target=dispatch, name="nice-auto-scan", daemon=True)
            self._auto_scan.start()
            return

        # Model discovery/plan generation wait on the asyncio loop. Keep stdin free
        # for approvals, stop and shutdown. Pin the workspace until the reply.
        model_request = method in ("discover_models", "generate_workflow_dag") or (
            method == "preview_workflow_route" and not getattr(self, "_last_models_catalog", None)
        ) or (method == "start_mission" and (
            params.get("auto_route_mode") == "on_demand" or (
                params.get("auto_route_mode") == "template" and not getattr(self, "_last_models_catalog", None)
            )
        ))
        if (model_request or method == "bind_workspace") and self._model_request is not None and self._model_request.is_alive():
            self._emit_control({"id": req_id, "ok": False, "error": {
                "code": "MODEL_REQUEST_BUSY", "message": "正在扫描模型或生成工作流，请稍后重试。"}})
            return
        if model_request and not self._default_mock_mode:
            self._model_request = threading.Thread(target=dispatch, name="nice-model-request", daemon=True)
            self._model_request.start()
        elif method == "sign_project_policy":
            # A user may leave the OS dialog open. The control channel must still accept revocation and shutdown.
            if not self._policy_dialog_lock.acquire(blocking=False):
                self._emit_control({"id": req_id, "ok": False, "error": {"code": "POLICY_CONFIRMATION_PENDING", "message": "A native confirmation is already pending."}})
                return
            def confirm_and_dispatch() -> None:
                try:
                    dispatch()
                finally:
                    self._policy_dialog_lock.release()
            threading.Thread(target=confirm_and_dispatch, name="nice-policy-consent", daemon=True).start()
        else:
            dispatch()

    def run(self) -> int:
        self._start_async_loop()
        self._writer.start()
        self._start_watchdog()
        stdin_q: queue.Queue[bytes | None] = queue.Queue()

        def _stdin_reader() -> None:
            try:
                while not self._shutdown_event.is_set():
                    raw = self._in.readline()
                    if not raw:
                        break
                    stdin_q.put(raw)
            except Exception:
                pass
            finally:
                try:
                    stdin_q.put(None)
                except Exception:
                    pass

        reader_thread = threading.Thread(target=_stdin_reader, name="nice-worker-stdin", daemon=True)
        reader_thread.start()
        try:
            while not self._shutdown_event.is_set() and not self._writer.broken:
                if (self._store and time.monotonic() >= self._queue_due
                        and not (self._model_request and self._model_request.is_alive())):
                    self._queue_due = time.monotonic() + 1
                    try:
                        self._advance_queue()
                    except Exception:
                        # A reader or another worker may be changing the queue.
                        # Never assign this error to the next mission in line.
                        self._queue_due = time.monotonic() + 5
                try:
                    raw_line = stdin_q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if raw_line is None:
                    break
                if len(raw_line) > MAX_FRAME_BYTES:
                    self._emit_control(
                        {
                            "id": 0,
                            "ok": False,
                            "error": {"code": "REQUEST_TOO_LARGE", "message": "Request exceeded 1 MiB limit."},
                        }
                    )
                    continue
                self._dispatch_line(raw_line)
        finally:
            self._shutdown_event.set()
            self._cleanup_active_workspace_state(self.emergency_abort_reason or "WORKER_EXIT")
            if self._loop is not None:
                try:
                    self._loop.call_soon_threadsafe(self._loop.stop)
                except Exception:
                    pass
            if self._loop_thread is not None:
                self._loop_thread.join(timeout=2.0)
            for request in (self._model_request, self._auto_scan):
                if request is not None:
                    request.join(timeout=1.0)
            if self._watchdog_thread is not None:
                self._watchdog_thread.join(timeout=1.0)
            if self._store is not None:
                try:
                    self._store.close()
                except Exception:
                    pass
            for token in list(self.web_previews.opened):
                self.web_previews.close(token)
            self._writer.stop()
            self._writer.join(timeout=0.5 if self.emergency_abort_reason else 2.0)
        return 1 if self.emergency_abort_reason else 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nice-workflow-worker", description="Nice Mission Studio NDJSON Worker")
    p.add_argument(
        "--unsafe-test-db",
        default=None,
        help="Explicit test-only DB override path (no environment variable override supported).",
    )
    p.add_argument(
        "--state-root",
        default=None,
        help="Root directory where `<sha256(canonical_common_dir)>/nice.db` authoritative DBs live.",
    )
    p.add_argument("--supervisor-pid", type=int, default=None, help="Supervisor OS PID for recovery tracking.")
    p.add_argument(
        "--supervisor-create-time-ns",
        type=int,
        default=None,
        help="Supervisor OS creation timestamp in nanoseconds.",
    )
    p.add_argument(
        "--launcher-manifest",
        default=None,
        help="Manifest JSON written with owned `(db_path, mission_id, owner_generation)` tuples for JobSupervisor teardown recording.",
    )
    p.add_argument(
        "--mock-mode",
        action="store_true",
        help="Enable deterministic mock E2E driver over real Git repos.",
    )
    p.add_argument("--write-stall-timeout-s", type=float, default=_DEFAULT_STDOUT_WRITE_STALL_TIMEOUT_S)
    p.add_argument("--control-put-timeout-s", type=float, default=2.0)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    server = WorkflowWorkerServer(
        unsafe_test_db=Path(args.unsafe_test_db) if args.unsafe_test_db else None,
        state_root=Path(args.state_root) if args.state_root else None,
        supervisor_pid=args.supervisor_pid,
        supervisor_create_time_ns=args.supervisor_create_time_ns,
        launcher_manifest=Path(args.launcher_manifest) if args.launcher_manifest else None,
        default_mock_mode=bool(args.mock_mode),
        control_put_timeout_s=float(args.control_put_timeout_s),
        write_stall_timeout_s=float(args.write_stall_timeout_s),
    )
    rc = server.run()
    if rc != 0 and server.emergency_abort_reason is not None:
        # Subprocess emergency abort already completed store/task cleanup; skip Py_FinalizeEx stdio flush.
        try:
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(rc)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
