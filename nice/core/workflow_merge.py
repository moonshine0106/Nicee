"""Phase 3C dual-SHA CAS atomic merge service and crash reconciliation for modular DAG candidates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable
import uuid

from nice.adapters.base import (
    MergeOutcomeUnknownError,
    MergePreconditionError,
    MissionError,
)
from nice.core.models import (
    MissionEventRecord,
    TaskStatus,
    WorkflowCandidateRecord,
    WorkflowCandidateReviewRecord,
    WorkflowMergeAuthorizationRecord,
    utc_now_iso,
)
from nice.core.project_policy import (
    compute_repo_common_dir_sha256,
    is_policy_currently_valid,
    verify_policy_allows_commit_diff_paths,
)
from nice.core.scrubbing import scrub_secret_text
from nice.core.candidate_acceptance import enforce_checklist, load_checklist
from nice.core.iteration_requirements import snapshot_requirements
from nice.core.workflow_policy import _parse_final_review_json
from nice.core.store import NiceStore
from nice.core.workflow_candidates import (
    candidate_review_contributors,
    candidate_review_warnings,
    frozen_manual_review_provider,
    compute_candidate_binding_snapshot_sha256,
    compute_eligible_reviewer_providers,
    is_candidate_protected_paths_authorized,
    is_workflow_run_high_risk,
    is_workflow_run_policy_deliverable,
    parse_gate_commands_from_run,
    verify_candidate_l2_evidence,
)
from nice.core.workspace import (
    LockContext,
    WorkspaceManager,
    get_branch_head_sha,
    probe_merge_landing_state,
)


class WorkflowCandidateMergeService:
    """Validates L2/L3 receipts and executes serialized dual-SHA CAS merges for DAG candidates."""

    def __init__(
        self,
        *,
        store: NiceStore,
        workspace_manager: WorkspaceManager | None = None,
        lock_context: LockContext | None = None,
        require_sandboxed_gates: bool = True,
        on_event: Callable[[MissionEventRecord], None] | None = None,
    ) -> None:
        self.store = store
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.lock_context = lock_context or LockContext()
        self.require_sandboxed_gates = require_sandboxed_gates
        self._on_event = on_event

    def _emit(
        self,
        mission_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        node_id: str | None = None,
    ) -> None:
        safe_json = scrub_secret_text(json.dumps(payload, ensure_ascii=False))
        ev = MissionEventRecord(
            seq=None,
            mission_id=mission_id,
            step_id=node_id,
            run_id=None,
            stage=4,
            kind=kind,
            summary=kind,
            payload=json.loads(safe_json),
        )
        recorded = self.store.append_mission_event(ev)
        if self._on_event is not None:
            self._on_event(recorded)

    def validate_candidate_merge_preconditions(
        self,
        mission_id: str,
        candidate_id: str,
        *,
        expected_generation: int | None = None,
        force_strict: bool = False,
    ) -> dict[str, Any]:
        """Fail-closed validation of L2 gates, protected paths, L3 independent review, and CAS snapshot."""
        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        if expected_generation is not None and mission.owner_generation != expected_generation:
            raise MissionError(
                "STALE_MISSION_GENERATION",
                f"Expected generation {expected_generation}, current is {mission.owner_generation}.",
            )

        if json.loads(wf_run.snapshot_json).get("workflow", {}).get("delivery_mode") == "competition":
            if force_strict or wf_run.status != "completed":
                raise MissionError("COMPETITION_NOT_READY", "请等待双方案流程完成后手动选择合并版本。")
            if any(c.status == "merged" for c in self.store.list_workflow_candidates(mission_id)):
                raise MissionError("COMPETITION_DECIDED", "本次双方案已有合并版本。")

        inflight_auths = [
            a
            for a in self.store.list_workflow_merge_authorizations(mission_id)
            if a.status in ("executing_git", "ref_landed")
        ]
        if inflight_auths:
            blocking = inflight_auths[-1]
            raise MissionError(
                "UNRESOLVED_MERGE_AUTHORIZATION",
                f"任务 `{mission_id}` 存在未结的合并授权（{blocking.approval_id} / 候选 {blocking.candidate_id}，状态 {blocking.status}），请先完成对账再发起新合并。",
                details={
                    "blocking_approval_id": blocking.approval_id,
                    "blocking_candidate_id": blocking.candidate_id,
                    "blocking_status": blocking.status,
                },
            )

        cand = self.store.get_workflow_candidate(candidate_id)
        if cand is None or cand.mission_id != mission_id:
            raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")
        if cand.status not in ("active", "ready_to_merge"):
            raise MissionError(
                "INVALID_CANDIDATE_STATUS",
                f"Candidate `{candidate_id}` is `{cand.status}`, expected `active` or `ready_to_merge`.",
            )
        if not cand.has_code_changes or not cand.candidate_head_sha or not cand.branch_name:
            raise MissionError(
                "NO_CODE_CHANGES_TO_MERGE",
                f"Candidate `{candidate_id}` has no committed code changes relative to baseline.",
            )

        if not parse_gate_commands_from_run(wf_run):
            raise MissionError(
                "GATES_NOT_CONFIGURED",
                "未配置门禁命令（gate_commands 为空）；候选已保留，需补充门禁并运行通过后才能合并。",
            )

        if not is_workflow_run_policy_deliverable(wf_run):
            raise MissionError(
                "WORKFLOW_NOT_DELIVERABLE",
                "当前工作流在冻结时缺少完整 L2/L3 交付门槛（例如终端写节点缺少 L3 终审），候选一律保持 active，禁止进入合并授权。",
            )

        if not is_candidate_protected_paths_authorized(cand):
            raise MissionError(
                "PROTECTED_PATH_APPROVAL_REQUIRED",
                f"Candidate `{candidate_id}` modified protected paths without human authorization.",
            )

        ordered_gates, gate_receipt_ids_sha256 = verify_candidate_l2_evidence(
            self.store,
            wf_run,
            cand,
            require_sandboxed_gates=self.require_sandboxed_gates,
            force_strict=force_strict,
        )

        contributing = candidate_review_contributors(cand)
        manual_provider = frozen_manual_review_provider(wf_run)
        effective_high_risk = bool(cand.is_high_risk or is_workflow_run_high_risk(wf_run))
        eligible_reviewers = compute_eligible_reviewer_providers(
            contributing, is_high_risk=effective_high_risk or force_strict,
            manual_review_provider=None if force_strict else manual_provider,
        )

        expected_binding_sha = compute_candidate_binding_snapshot_sha256(
            mission_id=mission_id,
            candidate_id=candidate_id,
            candidate_head_sha=cand.candidate_head_sha,
            target_base_commit_sha=cand.target_base_commit_sha,
            workflow_snapshot_sha256=wf_run.snapshot_sha256,
            plan_output_sha256=cand.plan_output_sha256,
            gate_commands_sha256=wf_run.gate_commands_sha256,
            gate_receipt_ids_sha256=gate_receipt_ids_sha256,
        )

        matching_reviews = [
            r
            for r in self.store.list_workflow_candidate_reviews(candidate_id)
            if r.status == "valid"
            and r.target_base_commit_sha == cand.target_base_commit_sha
            and r.target_head_sha_at_review == cand.target_base_commit_sha
            and r.candidate_head_sha == cand.candidate_head_sha
            and r.diff_sha256 == cand.diff_sha256
            and r.gate_commands_sha256 == wf_run.gate_commands_sha256
            and r.gate_receipt_ids_sha256 == gate_receipt_ids_sha256
            and r.binding_snapshot_sha256 == expected_binding_sha
        ]
        review_ev = matching_reviews[-1] if matching_reviews else None
        if review_ev is None or review_ev.verdict != "approved":
            raise MissionError(
                "L3_REVIEW_EVIDENCE_INVALID",
                f"Candidate `{candidate_id}` lacks valid approved L3 review bound to current diff, plan/workflow snapshot, target baseline, and gates.",
            )
        if not contributing or review_ev.reviewer_provider not in eligible_reviewers:
            raise MissionError(
                "INDEPENDENT_REVIEWER_UNAVAILABLE",
                f"Candidate reviewer is not eligible for this merge (contributors: {contributing}).",
            )

        receipt = self.store.get_review_receipt(review_ev.receipt_id)
        if (
            receipt is None
            or receipt.status != "valid"
            or receipt.verdict != "REVIEW_PASS"
            or receipt.base_commit_sha != cand.target_base_commit_sha
            or receipt.candidate_head_sha != cand.candidate_head_sha
            or receipt.target_base_commit_sha != review_ev.target_head_sha_at_review
            or receipt.diff_sha256 != review_ev.diff_sha256
            or not receipt.diff_complete
            or receipt.full_diff_reviewed != review_ev.full_diff_reviewed
            or receipt.gate_ids != tuple(g.gate_id for g in ordered_gates)
        ):
            raise MissionError(
                "L3_REVIEW_EVIDENCE_INVALID",
                f"Underlying ReviewReceipt `{review_ev.receipt_id}` is invalid, incomplete, or bound to stale diff/gates.",
            )
        snapshot = json.loads(wf_run.snapshot_json)
        if snapshot.get("require_acceptance") or any(item["policy"] == "keep" for item in snapshot_requirements(snapshot)):
            checklist = load_checklist(self.store, wf_run, cand)
            parsed = _parse_final_review_json(
                receipt.verdict_raw, expected_base_sha=cand.target_base_commit_sha,
                expected_head_sha=cand.candidate_head_sha,
            )
            if not enforce_checklist(parsed, checklist)["approved"]:
                raise MissionError("REVIEW_UNVERIFIED", "该版本仍有未核实的验收要求，请重新审阅并补证。")

        warnings = candidate_review_warnings(cand, review_ev, receipt)
        if not receipt.full_diff_reviewed or warnings["diff_truncated"]:
            explicit_partial = (
                not force_strict and manual_provider == review_ev.reviewer_provider
                and receipt.diff_truncated and not receipt.full_diff_reviewed
                and receipt.review_run_id.startswith("wfrev_partial_")
            )
            if not explicit_partial:
                raise MissionError("L3_REVIEW_EVIDENCE_INVALID", "Missing full fixed-SHA review evidence.")
        return {
            "mission": mission,
            "wf_run": wf_run,
            "candidate": cand,
            "review_evidence": review_ev,
            **warnings,
            "receipt": receipt,
            "gate_evidences": ordered_gates,
            "gate_receipt_ids_sha256": gate_receipt_ids_sha256,
            "binding_snapshot_sha256": expected_binding_sha,
        }

    def execute_candidate_merge(
        self,
        mission_id: str,
        candidate_id: str,
        *,
        approval_id: str | None = None,
        owner_generation: int | None = None,
        expected_receipt_id: str | None = None,
        expected_binding_snapshot_sha256: str | None = None,
        expected_target_base_commit_sha: str | None = None,
        expected_candidate_ref: str | None = None,
        expected_reviewed_candidate_sha: str | None = None,
        expected_target_ref: str | None = None,
        expected_old_target_sha: str | None = None,
        expected_diff_sha256: str | None = None,
        expected_gate_receipt_ids_sha256: str | None = None,
        policy_id: str | None = None,
        policy_version_sha256: str | None = None,
        before_executing_git_hook: Callable[[WorkflowMergeAuthorizationRecord], None] | None = None,
        before_atomic_ref_update: Callable[[], None] | None = None,
        before_working_tree_sync: Callable[[], None] | None = None,
    ) -> WorkflowMergeAuthorizationRecord:
        """Execute serialized dual-SHA CAS atomic merge for a validated DAG candidate."""
        policy_bound = policy_id is not None or policy_version_sha256 is not None
        if policy_bound:
            if not policy_id or not policy_version_sha256:
                raise MissionError(
                    "POLICY_AUTO_MERGE_ARGS_INCOMPLETE",
                    "Policy-bound merge requires both `policy_id` and `policy_version_sha256`.",
                )
            required_expected = (
                ("expected_receipt_id", expected_receipt_id),
                ("expected_binding_snapshot_sha256", expected_binding_snapshot_sha256),
                ("expected_target_base_commit_sha", expected_target_base_commit_sha),
                ("expected_candidate_ref", expected_candidate_ref),
                ("expected_reviewed_candidate_sha", expected_reviewed_candidate_sha),
                ("expected_target_ref", expected_target_ref),
                ("expected_old_target_sha", expected_old_target_sha),
                ("expected_diff_sha256", expected_diff_sha256),
                ("expected_gate_receipt_ids_sha256", expected_gate_receipt_ids_sha256),
            )
            missing = [k for k, v in required_expected if not v]
            if missing:
                raise MissionError(
                    "POLICY_AUTO_MERGE_ARGS_INCOMPLETE",
                    f"Policy-bound auto-merge must supply all 9 expected snapshot fields; missing: {', '.join(missing)}.",
                )

        mission0 = self.store.get_mission(mission_id)
        if mission0 is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        repo_root = Path(mission0.repo_root).resolve()
        ctx = self.lock_context or LockContext()
        eff_approval_id = approval_id or f"wma_{uuid.uuid4().hex[:12]}"

        def _cleanup_unused_candidate_worktree(cand: WorkflowCandidateRecord) -> None:
            other_using_same_wt = any(
                c.candidate_id != cand.candidate_id
                and c.worktree_path == cand.worktree_path
                and c.status in ("active", "ready_to_merge")
                for c in self.store.list_workflow_candidates(mission_id)
            )
            if other_using_same_wt:
                return
            wt_p = Path(cand.worktree_path)
            if wt_p.exists():
                try:
                    self.workspace_manager.safe_remove_worktree(
                        repo_root,
                        wt_p,
                        task_status=TaskStatus.COMPLETED,
                        target_branch=mission0.target_branch,
                        base_commit_sha=cand.target_base_commit_sha,
                        force=False,
                        lock_context=ctx,
                    )
                except Exception:
                    pass

        def _under_repo_lock() -> WorkflowMergeAuthorizationRecord:
            existing_auth = self.store.get_workflow_merge_authorization(eff_approval_id)
            if existing_auth is not None and existing_auth.status in (
                "executing_git",
                "ref_landed",
                "merged",
                "revoked",
            ):
                raise MissionError(
                    "MERGE_AUTHORIZATION_NOT_REPLAYABLE",
                    f"Merge authorization `{eff_approval_id}` is `{existing_auth.status}` and cannot be replayed.",
                )

            pre = self.validate_candidate_merge_preconditions(
                mission_id,
                candidate_id,
                expected_generation=owner_generation,
                force_strict=policy_bound,
            )
            mission = pre["mission"]
            cand: WorkflowCandidateRecord = pre["candidate"]
            review_ev: WorkflowCandidateReviewRecord = pre["review_evidence"]
            gate_receipt_ids_sha256: str = pre["gate_receipt_ids_sha256"]
            binding_sha: str = pre["binding_snapshot_sha256"]

            cand_ref_live = f"refs/heads/{cand.branch_name}"
            targ_ref_live = f"refs/heads/{mission.target_branch}"
            snapshot_checks = (
                ("receipt_id", expected_receipt_id, review_ev.receipt_id),
                ("binding_snapshot_sha256", expected_binding_snapshot_sha256, binding_sha),
                ("target_base_commit_sha", expected_target_base_commit_sha, cand.target_base_commit_sha),
                ("candidate_ref", expected_candidate_ref, cand_ref_live),
                ("reviewed_candidate_sha", expected_reviewed_candidate_sha, cand.candidate_head_sha),
                ("target_ref", expected_target_ref, targ_ref_live),
                ("old_target_sha", expected_old_target_sha, review_ev.target_head_sha_at_review),
                ("diff_sha256", expected_diff_sha256, review_ev.diff_sha256),
                ("gate_receipt_ids_sha256", expected_gate_receipt_ids_sha256, gate_receipt_ids_sha256),
            )
            limited_review = pre["diff_truncated"] or (
                pre["same_provider_review"] and frozen_manual_review_provider(pre["wf_run"])
            )
            if limited_review and any(not expected for _, expected, _ in snapshot_checks):
                raise MissionError(
                    "MERGE_SNAPSHOT_REQUIRED", "Limited review requires the complete human-confirmed merge snapshot.",
                )
            for field_name, exp_val, live_val in snapshot_checks:
                if exp_val is not None and exp_val != live_val:
                    raise MissionError(
                        "MERGE_CONFIRMATION_SNAPSHOT_MISMATCH",
                        f"Confirmed merge snapshot `{field_name}` `{exp_val}` does not match live `{live_val}`.",
                    )

            live_target_sha = get_branch_head_sha(repo_root, mission.target_branch)
            if live_target_sha != review_ev.target_head_sha_at_review or live_target_sha != cand.target_base_commit_sha:
                self.store.invalidate_workflow_candidate_reviews(
                    candidate_id,
                    reason="TARGET_BRANCH_MOVED",
                    except_target_head_sha=None,
                )
                self.store.revoke_active_workflow_merge_authorizations(candidate_id, reason="TARGET_BRANCH_MOVED")
                self._emit(
                    mission_id,
                    "candidate_target_branch_moved",
                    {
                        "candidate_id": candidate_id,
                        "target_base_commit_sha": cand.target_base_commit_sha,
                        "reviewed_target_sha": review_ev.target_head_sha_at_review,
                        "live_target_sha": live_target_sha,
                    },
                    node_id=cand.node_id,
                )
                raise MergePreconditionError(
                    f"Target branch `{mission.target_branch}` moved ({cand.target_base_commit_sha[:12]} -> {live_target_sha[:12]}); explicit rebase required (`TARGET_BRANCH_MOVED_REQUIRES_REBASE`)."
                )

            existing_auth = self.store.get_workflow_merge_authorization(eff_approval_id)
            if existing_auth is not None:
                if existing_auth.status in ("executing_git", "ref_landed", "merged", "revoked"):
                    raise MissionError(
                        "MERGE_AUTHORIZATION_NOT_REPLAYABLE",
                        f"Merge authorization `{eff_approval_id}` is `{existing_auth.status}`.",
                    )
                if policy_bound and (
                    existing_auth.policy_id != policy_id
                    or existing_auth.policy_version_sha256 != policy_version_sha256
                ):
                    raise MissionError(
                        "LEGACY_MERGE_AUTHORIZATION_NOT_POLICY_BOUND",
                        f"Refusing to reuse merge authorization `{eff_approval_id}` not bound to policy `{policy_id}` (`{policy_version_sha256}`).",
                    )
                if existing_auth.policy_id or existing_auth.policy_version_sha256 or policy_bound:
                    raise MissionError("MERGE_AUTHORIZATION_NOT_REPLAYABLE", "Policy authorizations are single-use.")
                if (existing_auth.mission_id != mission_id or existing_auth.candidate_id != candidate_id
                        or existing_auth.owner_generation != mission.owner_generation
                        or any(getattr(existing_auth, key) != live for key, _, live in snapshot_checks)):
                    raise MissionError("MERGE_CONFIRMATION_SNAPSHOT_MISMATCH", "Stored authorization does not match current merge evidence.")
                auth = existing_auth
            else:
                auth = WorkflowMergeAuthorizationRecord(
                    approval_id=eff_approval_id,
                    mission_id=mission_id,
                    candidate_id=candidate_id,
                    owner_generation=mission.owner_generation,
                    receipt_id=review_ev.receipt_id,
                    binding_snapshot_sha256=binding_sha,
                    target_base_commit_sha=cand.target_base_commit_sha,
                    candidate_ref=cand_ref_live,
                    reviewed_candidate_sha=cand.candidate_head_sha,
                    target_ref=targ_ref_live,
                    old_target_sha=review_ev.target_head_sha_at_review,
                    diff_sha256=review_ev.diff_sha256,
                    gate_receipt_ids_sha256=gate_receipt_ids_sha256,
                    status="authorized",
                    policy_id=policy_id if policy_bound else None,
                    policy_version_sha256=policy_version_sha256 if policy_bound else None,
                )
                self.store.create_workflow_merge_authorization(auth)

            expected_merge_oid, frozen_args = self.workspace_manager.precompute_merge_commit_oid(
                repo_root,
                candidate_branch=cand.branch_name,
                target_branch=mission.target_branch,
                expected_head_sha=cand.candidate_head_sha,
                expected_target_sha=review_ev.target_head_sha_at_review,
                approval_id=eff_approval_id,
                receipt_id=review_ev.receipt_id,
                lock_context=ctx,
            )

            if policy_bound:
                live_policy = self.store.get_project_policy(policy_id)
                ok, reason = is_policy_currently_valid(
                    live_policy, expected_policy_version_sha256=policy_version_sha256,
                    expected_target_branch=mission.target_branch,
                    expected_repo_common_dir_sha256=compute_repo_common_dir_sha256(mission.repo_common_dir, is_common_dir=True),
                    expected_gate_commands_sha256=pre["wf_run"].gate_commands_sha256,
                    require_auto_merge_local=True,
                )
                if not ok:
                    raise MissionError(reason, f"Policy no longer permits auto-merge: {reason}")
                ok, reason, _ = verify_policy_allows_commit_diff_paths(
                    repo_root, cand.target_base_commit_sha, cand.candidate_head_sha, policy=live_policy,
                )
                if not ok:
                    raise MissionError(reason.split(":", 1)[0], f"Policy rejected committed paths: {reason}")
            if before_executing_git_hook is not None:
                before_executing_git_hook(auth)
            def _matches_live_merge_evidence(stored: WorkflowMergeAuthorizationRecord) -> bool:
                if stored != auth:
                    return False
                live = self.validate_candidate_merge_preconditions(
                    mission_id, candidate_id, expected_generation=mission.owner_generation,
                    force_strict=policy_bound,
                )
                live_candidate = live["candidate"]
                live_mission = live["mission"]
                live_review = live["review_evidence"]
                return (
                    live_mission.status not in ("cancelled", "failed", "completed")
                    and live_mission.repo_common_dir == mission.repo_common_dir
                    and live_candidate.target_base_commit_sha == stored.target_base_commit_sha
                    and f"refs/heads/{live_candidate.branch_name}" == stored.candidate_ref
                    and live_candidate.candidate_head_sha == stored.reviewed_candidate_sha
                    and f"refs/heads/{live_mission.target_branch}" == stored.target_ref
                    and live_review.target_head_sha_at_review == stored.old_target_sha
                    and live_review.diff_sha256 == stored.diff_sha256
                    and live_review.receipt_id == stored.receipt_id
                    and live["binding_snapshot_sha256"] == stored.binding_snapshot_sha256
                    and live["gate_receipt_ids_sha256"] == stored.gate_receipt_ids_sha256
                )

            moved = self.store.transition_workflow_merge_authorization(
                eff_approval_id,
                only_if_statuses=("authorized",),
                require_policy_id=policy_id if policy_bound else None,
                require_policy_version_sha256=policy_version_sha256 if policy_bound else None,
                require_owner_generation=mission.owner_generation if policy_bound else None,
                validate_current_evidence=_matches_live_merge_evidence if policy_bound else None,
                status="executing_git",
                expected_merge_commit_oid=expected_merge_oid,
            )
            if moved == 0:
                if policy_bound:
                    raise MissionError(
                        "POLICY_MERGE_AUTHORIZATION_DENIED",
                        f"Policy-bound merge authorization `{eff_approval_id}` failed atomic policy/generation/evidence verification before entering `executing_git`.",
                    )
                raise MissionError(
                    "MERGE_AUTHORIZATION_REVOKED",
                    f"Candidate merge authorization `{eff_approval_id}` could not enter `executing_git`.",
                )

            try:
                self.workspace_manager.execute_atomic_merge_ref_update(
                    repo_root,
                    candidate_branch=cand.branch_name,
                    target_branch=mission.target_branch,
                    expected_head_sha=cand.candidate_head_sha,
                    expected_target_sha=review_ev.target_head_sha_at_review,
                    expected_merge_commit_oid=expected_merge_oid,
                    frozen_args=frozen_args,
                    lock_context=ctx,
                    before_atomic_ref_update=before_atomic_ref_update,
                )
            except MergeOutcomeUnknownError as exc:
                self.store.update_workflow_run_status(
                    mission_id, "paused_for_human", pause_reason="MERGE_OUTCOME_UNKNOWN"
                )
                self._emit(
                    mission_id,
                    "candidate_merge_outcome_unknown",
                    {"candidate_id": candidate_id, "approval_id": eff_approval_id, "error": str(exc)},
                    node_id=cand.node_id,
                )
                raise
            except MergePreconditionError as exc:
                self.store.transition_workflow_merge_authorization(
                    eff_approval_id,
                    cas_failed_explicitly=True,
                    status="revoked",
                    revoked_reason=f"CAS_PRECONDITION_FAILED: {exc}"[:500],
                )
                self.store.update_workflow_run_status(
                    mission_id, "paused_for_human", pause_reason="MERGE_CAS_REJECTED"
                )
                self._emit(
                    mission_id,
                    "candidate_merge_cas_rejected",
                    {"candidate_id": candidate_id, "approval_id": eff_approval_id, "error": str(exc)},
                    node_id=cand.node_id,
                )
                raise

            self.store.transition_workflow_merge_authorization(
                eff_approval_id,
                status="ref_landed",
                merged_commit_sha=expected_merge_oid,
            )
            self._emit(
                mission_id,
                "candidate_merge_ref_landed",
                {"candidate_id": candidate_id, "approval_id": eff_approval_id, "merged_commit_sha": expected_merge_oid},
                node_id=cand.node_id,
            )

            if before_working_tree_sync is not None:
                before_working_tree_sync()

            sync_status = self.workspace_manager.sync_target_worktree_safe(
                repo_root,
                target_branch=mission.target_branch,
                expected_target_sha=review_ev.target_head_sha_at_review,
                merge_commit_sha=expected_merge_oid,
                frozen_args=frozen_args,
                lock_context=ctx,
            )
            if sync_status == "needs_human_sync":
                self.store.transition_workflow_merge_authorization(
                    eff_approval_id,
                    status="ref_landed",
                    worktree_sync_status="needs_human_sync",
                    merged_commit_sha=expected_merge_oid,
                )
                self.store.update_workflow_run_status(
                    mission_id, "paused_for_human", pause_reason="MERGE_LANDED_NEEDS_SYNC"
                )
                self._emit(
                    mission_id,
                    "candidate_merge_needs_human_sync",
                    {"candidate_id": candidate_id, "approval_id": eff_approval_id, "merged_commit_sha": expected_merge_oid},
                    node_id=cand.node_id,
                )
            else:
                self.store.mark_workflow_candidate_merged(
                    candidate_id,
                    eff_approval_id,
                    merged_commit_sha=expected_merge_oid,
                    worktree_sync_status=sync_status,
                )
                _cleanup_unused_candidate_worktree(cand)
                self._emit(
                    mission_id,
                    "candidate_merged",
                    {
                        "candidate_id": candidate_id,
                        "approval_id": eff_approval_id,
                        "merged_commit_sha": expected_merge_oid,
                        "worktree_sync_status": sync_status,
                    },
                    node_id=cand.node_id,
                )

            res = self.store.get_workflow_merge_authorization(eff_approval_id)
            assert res is not None
            return res

        with ctx.repo_lock(repo_root, timeout=15.0):
            return _under_repo_lock()

    def execute_policy_auto_merge(
        self,
        mission_id: str,
        candidate_id: str,
        *,
        policy_id: str,
        policy_version_sha256: str,
        approval_id: str | None = None,
        owner_generation: int | None = None,
        before_executing_git_hook: Callable[[WorkflowMergeAuthorizationRecord], None] | None = None,
        before_atomic_ref_update: Callable[[], None] | None = None,
        before_working_tree_sync: Callable[[], None] | None = None,
    ) -> WorkflowMergeAuthorizationRecord:
        """Phase 4E.2 controlled local dual-SHA CAS auto-merge strictly bound to a human-signed project policy."""
        pre = self.validate_candidate_merge_preconditions(
            mission_id,
            candidate_id,
            expected_generation=owner_generation,
            force_strict=True,
        )
        mission = pre["mission"]
        wf_run = pre["wf_run"]
        frozen = json.loads(wf_run.snapshot_json)
        if (frozen.get("workflow", {}).get("delivery_mode") in ("candidate", "confirm", "competition")
                or frozen.get("project_policy_id") != policy_id
                or frozen.get("project_policy_version_sha256") != policy_version_sha256
                or frozen.get("project_policy_auto_merge_local") is not True):
            raise MissionError("POLICY_BINDING_MISMATCH", "Auto-merge requires the exact policy frozen for this mission.")
        cand: WorkflowCandidateRecord = pre["candidate"]
        review_ev: WorkflowCandidateReviewRecord = pre["review_evidence"]
        gate_receipt_ids_sha256: str = pre["gate_receipt_ids_sha256"]
        binding_sha: str = pre["binding_snapshot_sha256"]
        repo_root = Path(mission.repo_root).resolve()
        repo_sha = compute_repo_common_dir_sha256(mission.repo_common_dir, is_common_dir=True)

        pol = self.store.get_project_policy(policy_id)
        ok_pol, pol_err = is_policy_currently_valid(
            pol,
            expected_repo_common_dir_sha256=repo_sha,
            expected_policy_version_sha256=policy_version_sha256,
            expected_target_branch=mission.target_branch,
            expected_gate_commands_sha256=wf_run.gate_commands_sha256,
            require_auto_merge_local=True,
        )
        if not ok_pol or pol is None:
            raise MissionError(
                pol_err,
                f"Project policy `{policy_id}` cannot authorize local auto-merge ({pol_err}).",
            )

        return self.execute_candidate_merge(
            mission_id,
            candidate_id,
            approval_id=approval_id,
            owner_generation=mission.owner_generation,
            expected_receipt_id=review_ev.receipt_id,
            expected_binding_snapshot_sha256=binding_sha,
            expected_target_base_commit_sha=cand.target_base_commit_sha,
            expected_candidate_ref=f"refs/heads/{cand.branch_name}",
            expected_reviewed_candidate_sha=cand.candidate_head_sha,
            expected_target_ref=f"refs/heads/{mission.target_branch}",
            expected_old_target_sha=review_ev.target_head_sha_at_review,
            expected_diff_sha256=review_ev.diff_sha256,
            expected_gate_receipt_ids_sha256=gate_receipt_ids_sha256,
            policy_id=policy_id,
            policy_version_sha256=policy_version_sha256,
            before_executing_git_hook=before_executing_git_hook,
            before_atomic_ref_update=before_atomic_ref_update,
            before_working_tree_sync=before_working_tree_sync,
        )

    def reconcile_crash_state(self, mission_id: str) -> dict[str, Any]:
        """Reconcile any in-flight `executing_git` or `ref_landed` candidate merges after worker restart."""
        mission = self.store.get_mission(mission_id)
        if mission is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        auths = self.store.list_workflow_merge_authorizations(mission_id)
        inflight = [a for a in auths if a.status in ("executing_git", "ref_landed")]
        if not inflight:
            return {"reconciled": False, "outcome": "NO_INFLIGHT_MERGE"}

        pending_auth = inflight[-1]
        cand = self.store.get_workflow_candidate(pending_auth.candidate_id)
        repo_root = Path(mission.repo_root).resolve()
        ctx = self.lock_context or LockContext()
        with ctx.repo_lock(repo_root, timeout=15.0):
            target_branch = pending_auth.target_ref.removeprefix("refs/heads/")
            probe = probe_merge_landing_state(
                repo_root,
                target_branch=target_branch,
                expected_target_sha=pending_auth.old_target_sha,
                expected_merge_commit_oid=pending_auth.expected_merge_commit_oid,
            )

            # 1. LANDED
            if probe.get("probe_ok") and probe.get("is_landed") and pending_auth.expected_merge_commit_oid:
                oid = pending_auth.expected_merge_commit_oid
                live_ref = probe.get("live_ref_sha")
                if live_ref != oid:
                    sync_status = "skipped_target_advanced"
                    self.store.mark_workflow_candidate_merged(
                        pending_auth.candidate_id,
                        pending_auth.approval_id,
                        merged_commit_sha=oid,
                        worktree_sync_status=sync_status,
                    )
                elif probe.get("checked_out_on_target") and not probe.get("target_worktree_clean"):
                    sync_status = "needs_human_sync"
                    self.store.transition_workflow_merge_authorization(
                        pending_auth.approval_id,
                        status="ref_landed",
                        worktree_sync_status=sync_status,
                        merged_commit_sha=oid,
                    )
                    self.store.update_workflow_run_status(
                        mission_id, "paused_for_human", pause_reason="MERGE_LANDED_NEEDS_SYNC"
                    )
                else:
                    sync_status = self.workspace_manager.sync_target_worktree_safe(
                        repo_root,
                        target_branch=target_branch,
                        expected_target_sha=pending_auth.old_target_sha,
                        merge_commit_sha=oid,
                        lock_context=ctx,
                    )
                    if sync_status == "needs_human_sync":
                        self.store.transition_workflow_merge_authorization(
                            pending_auth.approval_id,
                            status="ref_landed",
                            worktree_sync_status="needs_human_sync",
                            merged_commit_sha=oid,
                        )
                        self.store.update_workflow_run_status(
                            mission_id, "paused_for_human", pause_reason="MERGE_LANDED_NEEDS_SYNC"
                        )
                    else:
                        self.store.mark_workflow_candidate_merged(
                            pending_auth.candidate_id,
                            pending_auth.approval_id,
                            merged_commit_sha=oid,
                            worktree_sync_status=sync_status,
                        )
                self._emit(
                    mission_id,
                    "candidate_merge_reconciled",
                    {"outcome": "LANDED", "approval_id": pending_auth.approval_id, "worktree_sync_status": sync_status},
                    node_id=cand.node_id if cand else None,
                )
                return {"reconciled": True, "outcome": "LANDED", "worktree_sync_status": sync_status}

            # 2. DEFINITELY_NOT_LANDED (only when CAS failed explicitly and target untouched)
            if (
                probe.get("probe_ok")
                and probe.get("expected_target_matches_live")
                and pending_auth.cas_failed_explicitly
            ):
                self.store.revoke_active_workflow_merge_authorizations(
                    pending_auth.candidate_id, reason="RECONCILED_DEFINITELY_NOT_LANDED"
                )
                return {"reconciled": True, "outcome": "DEFINITELY_NOT_LANDED"}

            # 3. OUTCOME_UNKNOWN: fail-closed
            self.store.update_workflow_run_status(
                mission_id, "paused_for_human", pause_reason="MERGE_OUTCOME_UNKNOWN"
            )
            self._emit(
                mission_id,
                "candidate_merge_reconciled",
                {
                    "outcome": "OUTCOME_UNKNOWN",
                    "approval_id": pending_auth.approval_id,
                    "auth_status": pending_auth.status,
                    "live_ref_sha": probe.get("live_ref_sha"),
                    "old_target_sha": pending_auth.old_target_sha,
                    "expected_merge_commit_oid": pending_auth.expected_merge_commit_oid,
                },
                node_id=cand.node_id if cand else None,
            )
            return {"reconciled": True, "outcome": "OUTCOME_UNKNOWN"}
