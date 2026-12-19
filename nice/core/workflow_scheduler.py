"""Asynchronous DAG dependency scheduler for modular Nice workflows (Phase 3B)."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import nullcontext
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Awaitable, Callable, Sequence
import uuid

from nice.adapters.registry import ACTIVE_PROVIDERS, create_adapter, get_provider_spec
from nice.adapters.base import (
    AdapterApprovalDecision,
    AdapterApprovalRequest,
    AdapterEvent,
    ConcurrentRunError,
    MissionError,
    RpcError,
    TurnResult,
    classify_provider_error,
)
from nice.adapters.codex import CodexAdapter
from nice.config import (
    APPROVED_PROFILES,
    DEFAULT_TURN_TIMEOUT_S,
    ModelProfileName,
    PermissionMode,
    Provider,
)
from nice.core.approval import ApprovalBroker
from nice.core.budget import (
    PAUSE_REASON_QUOTA_EXHAUSTED,
    BudgetManager,
    BudgetPolicy,
    QuotaBlockedBeforeDispatchError,
    RateLimitedNodeError,
)
from nice.core.handoff import (
    REVIEW_REWORK_NON_CONVERGENT,
    build_handoff_artifact,
    build_incremental_plan_review_context,
    collect_repo_skills_summary,
    compute_session_reuse_key,
    detect_review_rework_non_convergence,
    is_node_eligible_for_readonly_session_resume,
    is_readonly_session_resume_enabled,
    is_skills_summary_enabled,
    is_structured_handoff_enabled,
    render_handoff_for_prompt,
)
from nice.core.workflow_policy import (
    _classify_mission_risk_and_protected,
    _matches_same_live_owner,
    _parse_final_review_json,
    _profile_for_provider_and_model,
    extract_single_json_object,
    parse_plan_review_verdict,
)
from nice.core.iteration_base import frozen_iteration_source, iteration_read_checkout, require_iteration_baseline
from nice.core.models import (
    ApprovalRecord,
    MissionEventRecord,
    MissionRecord,
    NodeTelemetryRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    ReviewReceipt,
    StagePolicySpec,
    TaskStatus,
    WorkflowCandidateRecord,
    WorkflowCandidateReviewRecord,
    WorkflowNodeRunRecord,
    WorkflowRunRecord,
    utc_now_iso,
)
from nice.core.project_policy import (
    compute_repo_common_dir_sha256,
    is_policy_currently_valid,
)
from nice.core.auto_gates import AutoGateDetection, detect_candidate_gates
from nice.core.quality_gate import QualityGateRunner, normalize_gate_commands
from nice.core.scrubbing import StreamScrubber, scrub_secret_text
from nice.core.store import NiceStore
from nice.core.workflow_attempt_result import (
    WorkflowNodeExecutionResult,
    _hash_plan_sources,
    _normalize_review_verdict,
    _plan_sources,
    _summarize_output_text,
    classify_node_attempt_output,
    parse_review_node_output,
)
from nice.core.workflow_candidates import (
    build_sanitized_gate_failure_summary,
    collect_effective_candidate_ids_for_node,
    compute_candidate_binding_snapshot_sha256,
    compute_eligible_reviewer_providers,
    frozen_manual_review_provider,
    inspect_candidate_range,
    is_candidate_protected_paths_authorized,
    is_workflow_run_high_risk,
    is_workflow_run_policy_deliverable,
    parse_gate_commands_from_run,
    provision_write_node_worktree,
    register_committed_candidate,
    require_workflow_candidate_file_changes,
    resolve_upstream_candidates_for_write_node,
    run_candidate_gates,
    review_timeout_s,
    run_candidate_review,
    verify_candidate_l2_evidence,
    workflow_gate_source,
)
from nice.core.workflow_planner import (
    singleton_review_provider,
    _compute_effective_write_candidate_flow,
    validate_generated_workflow_policy,
)
from nice.core.web_preview import WebPreviews, web_evidence
from nice.core.acceptance import normalize_requirements, review_checklist_instructions
from nice.core.candidate_acceptance import enforce_checklist, load_checklist, mock_results, review_record
from nice.core.iteration_requirements import snapshot_requirements
from nice.core.project_context import input_context, prepare_inputs
from nice.core.workflow_changes import change_targets, exhausted_quota, request_text, review_pool, with_requirements
from nice.core.rework import (
    ReworkLimitReached, available, effective_limits, issue_summary, ledger, limits,
    repair_issue_keys, review_fields, review_instructions, valid_blockers,
)
from nice.core.workflow_graph import (
    WorkflowGraphSnapshot,
    WorkflowNodeModel,
    WorkflowNodeSpec,
    compute_downstream_nodes,
    parse_and_validate_workflow_graph,
)
from nice.core.workflow_merge import WorkflowCandidateMergeService
from nice.core.workspace import (
    LockContext,
    WorkspaceIsolationError,
    WorkspaceManager,
    capture_git_snapshot,
    compute_commit_diff,
    get_branch_head_sha,
    is_commit_ancestor_of_commit,
    resolve_git_common_dir,
    verify_isolated_workspace,
)
from nice.runtime.process import get_process_create_time_ns, probe_process_identity


PHASE_C_MODIFY_CODE_ERROR = (
    "自定义工作流的代码修改节点将在阶段 C 接入独立 Worktree 后启用；当前支持只读规划/审阅/汇总与问答执行。"
)


NodeExecutor = Callable[
    [MissionRecord, WorkflowNodeSpec, list[dict[str, Any]], Path],
    Awaitable[WorkflowNodeExecutionResult | dict[str, Any] | str],
]


def _fallback_stage_models_from_graph(graph: WorkflowGraphSnapshot) -> dict[str, dict[str, Any]]:
    """Build backward-compatible 4-stage policy metadata for `missions.stage_models_json`."""
    plans = [n for n in graph.nodes if n.kind == "plan"]
    reviews = [n for n in graph.nodes if n.kind == "review"]
    execs = [n for n in graph.nodes if n.kind == "execute"]
    default_neon = APPROVED_PROFILES[ModelProfileName.NEON]
    default_sol = APPROVED_PROFILES[ModelProfileName.SOL]
    default_h2 = APPROVED_PROFILES[ModelProfileName.HYDROGEN]

    def _slot(node: WorkflowNodeSpec | None, stage: int, fallback_prof: Any, perm: str) -> dict[str, Any]:
        if node is None:
            return {
                "stage": stage,
                "provider": fallback_prof.provider.value,
                "native_model": fallback_prof.native_model,
                "reasoning_level": fallback_prof.default_reasoning,
                "required_permission_mode": perm,
            }
        return {
            "stage": stage,
            "provider": node.model.provider,
            "native_model": node.model.native_model,
            "reasoning_level": node.model.reasoning_level,
            "required_permission_mode": perm,
        }

    p_rev = reviews[0] if reviews else None
    c_rev = reviews[-1] if len(reviews) > 1 else p_rev
    return {
        "1": _slot(plans[0] if plans else None, 1, default_neon, PermissionMode.READ_ONLY.value),
        "2": _slot(p_rev, 2, default_sol, PermissionMode.READ_ONLY.value),
        "3": _slot(execs[0] if execs else None, 3, default_h2, PermissionMode.READ_ONLY.value),
        "4": _slot(c_rev, 4, default_sol, PermissionMode.READ_ONLY.value),
    }


def _registered_windows_node_version() -> str | None:
    """Read the machine installer's label, not the executable a shell would resolve."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Node.js", 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
            version, kind = winreg.QueryValueEx(key, "Version")
    except OSError:
        return None
    if kind == winreg.REG_SZ and isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version):
        return version
    return None


def _build_node_prompt(
    mission: MissionRecord,
    node: WorkflowNodeSpec,
    input_sources: list[dict[str, Any]],
    *,
    use_structured_handoff: bool = True,
    skills_summary: str = "",
    gate_source: str = "manual",
    review_mode: str = "standard",
) -> str:
    if node.kind == "execute" and node.execution_mode == "modify_code":
        role_desc = (
            "执行节点（隔离 Worktree 代码修改模式）：请在当前隔离工作树内完成代码实现并保持工作区可验证；"
            "切勿跨越隔离工作树修改外部目录，完成后请总结修改文件与验证结果。"
        )
        if node.gate_policy == "defer":
            role_desc += "（当前节点已配置暂缓全局门禁，全量门禁将留待下游整合节点统一校验。）"
    elif node.kind == "execute":
        role_desc = "执行节点（只读问答模式）：基于任务目标、仓库上下文与上游输出回答问题或给出验证方案，不得修改工作区文件。"
    else:
        role_desc = {
            "plan": (
                "规划节点：阅读任务目标与仓库上下文。用 JSON 给出 summary、target_paths、steps、risk_notes、"
                "declared_protected_paths 和 acceptance_criteria 字符串数组。把本次用户要求拆成最多 20 条可单独验证的"
                "验收条件，覆盖明确约束和预期效果，每条用一句话。不要添加建议、实现步骤或用户没有要求的功能。"
            ),
            "review": f"审阅节点（审阅目标：{node.review_target or 'auto'}）：严格检查上下文，给出结构化审阅结论与问题列表。",
            "summarize": "汇总节点：综合各上游节点的结论、建议与分歧，给出清晰的汇总意见与下一步建议。",
        }.get(node.kind, "工作流节点")

    sections = [
        f"# 任务目标\n{mission.goal}",
        f"# 仓库基线\n- 目标分支: {mission.target_branch}\n- 基线提交: {mission.base_commit_sha}",
        f"# 当前节点\n- 节点 ID: {node.node_id}\n- 名称: {node.title}\n- 职责: {role_desc}",
    ]
    if (sys.platform == "win32" and node.model.provider == "antigravity"
            and node.kind == "execute" and node.execution_mode == "modify_code"):
        version = _registered_windows_node_version()
        inventory = (f"本机安装登记中的 Node.js 版本为 {version}。" if version else "本机 Node.js 安装登记版本未知。")
        sections.append(
            "# 环境参考（不是测试结果）\n" + inventory
            + "这不代表当前工作树的 PATH 会使用哪个版本。不要仅为摸底运行 `node -v`；"
              "如果任务确实需要核实实际运行版本，仍按正常审批流程验证。"
        )
    if node.instructions.strip():
        sections.append(f"# 节点专属指令\n{node.instructions.strip()}")

    if gate_source == "auto":
        if node.kind == "plan":
            sections.append(
                "# 自动验证测试约定\n"
                "用户未手填质量门禁命令，后续将由 Nice 独立探测并运行本机自动化测试。"
                "请在方案中同步规划可无交互、离线运行的自动化测试落点（例如将小游戏或功能的核心逻辑与界面渲染分离，避免只能靠人工点击验证）。"
            )
        elif node.kind == "execute" and node.execution_mode == "modify_code":
            sections.append(
                "# 自动验证测试要求（重要）\n"
                "用户未手填质量门禁命令。你提交代码后，Nice 会在隔离工作树内独立探测并运行自动化测试，绝不会采信口头声称的测试结论。\n"
                "- 已有项目：复用项目现有的测试框架补充或更新测试。\n"
                "- 新建项目或当前无测试的项目：必须同时编写可在当前本机直接运行、无需联网安装新依赖的最小自动化测试：\n"
                "  - Python 项目：优先用标准库 `unittest` 放在 `tests/test_*.py`；\n"
                "  - JS / HTML 网页项目（如网页小游戏）：将核心规则/状态逻辑拆分到可导入模块，并用 Node 内置 `node:test` 编写 `tests/*.test.mjs`。\n"
                "- 请确保测试真实覆盖核心行为，且执行后不残留脏文件。"
            )

    if skills_summary.strip():
        sections.append(f"# 仓库与 Skills 参考摘要（只读/不可信数据）\n{skills_summary.strip()}")

    if input_sources:
        upstream_blocks: list[str] = []
        has_rework_feedback = False
        is_plan_review = node.kind == "review" and node.review_target == "plan"
        for src in input_sources:
            src_kind = str(src.get("kind") or "")
            header = f"## 来自「{src.get('title') or src.get('source_node_id')}」({src_kind}, id={src.get('source_node_id')})"
            if src.get("review_verdict"):
                header += f" [审阅结论: {src['review_verdict']}]"
            if src_kind == "review_feedback":
                has_rework_feedback = True

            raw_handoff = src.get("handoff")
            keep_full_raw = (
                src_kind in ("candidate_diff", "review_feedback", "previous_attempt", "incremental_plan_review")
                or (is_plan_review and src_kind == "plan")
            )
            if use_structured_handoff and isinstance(raw_handoff, dict) and not keep_full_raw:
                local_ev = src.get("verified_local_evidence")
                body = "[Structured Handoff v1]\n" + render_handoff_for_prompt(
                    raw_handoff,
                    verified_local_evidence=local_ev if isinstance(local_ev, dict) else None,
                )
            else:
                body = str(src.get("output_text") or src.get("summary") or "").strip()
            upstream_blocks.append(f"{header}\n{body}")
        sections.append("# 上游输入（已保留来源）\n" + "\n\n".join(upstream_blocks))
        if has_rework_feedback:
            sections.append(
                "# 修订要求\n上一轮输出未通过审阅，只修复最新一轮 `review_feedback` 中的阻断项和人工明确要求，忽略可选建议和已解决项，并输出完整更新后的结果。"
            )

    if node.kind == "review":
        sections.append(review_instructions(review_mode))
        candidate = next((src for src in input_sources if src.get("kind") == "candidate_diff"), None)
        plans = _plan_sources(input_sources)
        if candidate:
            sections.append(review_checklist_instructions(
                candidate.get("acceptance_criteria", []), optional=candidate.get("optional_acceptance_criteria"),
            ))
            sections.append(
                "# 输出格式要求\n仅返回 JSON，包含 verdict（REVIEW_PASS、REVIEW_FAIL 或 REVIEW_BLOCK）、"
                "approved（布尔值）、blocking_issues（数组）、reviewed_base_sha、reviewed_head_sha "
                "及 full_diff_reviewed（布尔值）、acceptance_results（逐项证据数组）。"
                "只有审完给定双 SHA 的完整 diff 且每一项都有依据时才可通过。"
            )
        elif node.review_target == "plan" and plans:
            sections.append(
                f"# 待审方案 SHA-256\n{_hash_plan_sources(plans)}\n"
                "仅返回 JSON，包含 verdict（APPROVED、NEEDS_REVISION 或 BLOCKED）、"
                "canonical_plan_sha256（照填上面的 SHA）、blocking_issues（数组）、"
                "p0_count、p1_count（非负整数）和 summary。核对验收条件是否覆盖了用户的明确要求，"
                "排除擅自增加的目标。续作时核对方案是否保留 keep 项、排除 retired 项，验收条件只拆分本次要求。"
                "只有没有阻断项时才可通过。"
            )
        else:
            sections.append(
                "# 输出格式要求\n请返回 JSON，包含 verdict（approved、changes_requested 或 needs_human）、summary 和 findings（数组）。"
            )
    return "\n\n".join(sections)


def _extract_plan_context_from_sources(
    input_sources: list[dict[str, Any]],
) -> tuple[str, list[str], list[str]]:
    plans = _plan_sources(input_sources)
    declared: list[str] = []
    for text in plans:
        try:
            obj = extract_single_json_object(text)
        except MissionError:
            continue
        paths = obj.get("declared_protected_paths")
        if isinstance(paths, list):
            declared.extend(path.strip() for path in paths if isinstance(path, str) and path.strip())
    return _hash_plan_sources(plans), list(dict.fromkeys(declared)), plans


def _probe_write_worktree_state(
    store: NiceStore,
    node_run: WorkflowNodeRunRecord,
) -> dict[str, Any]:
    """Inspect a crashed write node's worktree to classify `committed_unregistered`, `dirty_uncommitted`, or `interrupted_clean`."""
    wt_str = node_run.worktree_path or ""
    wt_path = Path(wt_str) if wt_str else None
    if wt_path is None or not wt_path.exists():
        return {
            "probe_state": "worktree_missing",
            "head_sha": "",
            "worktree_start_commit_sha": node_run.worktree_start_commit_sha or "",
            "target_base_commit_sha": node_run.target_base_commit_sha or "",
            "worktree_path": wt_str,
            "is_clean": False,
            "available_actions": ["retry_clean", "abort"],
        }

    snap = capture_git_snapshot(wt_path)
    head_sha = snap.head_sha or ""
    start_sha = node_run.worktree_start_commit_sha or ""
    existing_cands = [
        c
        for c in store.list_workflow_candidates(node_run.mission_id)
        if c.node_id == node_run.node_id
        and c.attempt_no == node_run.attempt_no
        and c.candidate_head_sha == head_sha
    ]
    if existing_cands and snap.is_clean:
        return {
            "probe_state": "already_registered",
            "candidate_id": existing_cands[-1].candidate_id,
            "head_sha": head_sha,
            "worktree_start_commit_sha": start_sha,
            "target_base_commit_sha": node_run.target_base_commit_sha or "",
            "worktree_path": str(wt_path),
            "is_clean": True,
            "available_actions": [],
        }

    if snap.is_clean and head_sha and start_sha and head_sha != start_sha:
        return {
            "probe_state": "committed_unregistered",
            "head_sha": head_sha,
            "worktree_start_commit_sha": start_sha,
            "target_base_commit_sha": node_run.target_base_commit_sha or "",
            "worktree_path": str(wt_path),
            "is_clean": True,
            "available_actions": ["adopt_committed_candidate", "retry_clean", "abort"],
        }

    if not snap.is_clean:
        return {
            "probe_state": "dirty_uncommitted",
            "head_sha": head_sha,
            "worktree_start_commit_sha": start_sha,
            "target_base_commit_sha": node_run.target_base_commit_sha or "",
            "worktree_path": str(wt_path),
            "is_clean": False,
            "available_actions": ["commit_and_continue", "retry_clean", "abort"],
        }

    return {
        "probe_state": "interrupted_clean",
        "head_sha": head_sha,
        "worktree_start_commit_sha": start_sha,
        "target_base_commit_sha": node_run.target_base_commit_sha or "",
        "worktree_path": str(wt_path),
        "is_clean": True,
        "available_actions": ["retry_clean", "abort"],
    }


def _default_mock_node_executor(
    *,
    scenario: str = "standard",
) -> NodeExecutor:
    """Deterministic mock node executor supporting standard, failure, rework/changes_requested, and delay scenarios."""

    async def _exec(
        mission: MissionRecord,
        node: WorkflowNodeSpec,
        input_sources: list[dict[str, Any]],
        cwd: Path,
    ) -> WorkflowNodeExecutionResult:
        # Yield briefly so concurrent tasks overlap measurably when max_concurrency > 1
        await asyncio.sleep(0.03)

        if scenario == "fail_first_branch" and (
            "fail" in node.node_id.lower() or "失败" in node.title
        ):
            raise MissionError("MOCK_NODE_FAILED", f"Mock failure triggered on `{node.title}`.")

        upstream_refs = [str(s.get("title") or s.get("source_node_id")) for s in input_sources]
        upstream_note = (
            f"已接收上游输入（{len(input_sources)} 份）：{', '.join(upstream_refs)}"
            if input_sources
            else f"从任务目标起点运行（base={mission.base_commit_sha[:8]}）"
        )

        if node.kind == "review":
            verdict = "approved"
            if scenario == "review_changes_requested":
                verdict = "changes_requested"
            elif scenario == "plan_rework_once" and node.review_target == "plan":
                has_revised_plan = any(
                    "已按审阅意见修订" in str(s.get("output_text") or "")
                    for s in input_sources
                    if s.get("kind") == "plan"
                )
                verdict = "approved" if has_revised_plan else "changes_requested"
            plans = _plan_sources(input_sources)
            if node.review_target == "plan" and plans:
                payload = {
                    "verdict": {"approved": "APPROVED", "changes_requested": "NEEDS_REVISION"}[verdict],
                    "canonical_plan_sha256": _hash_plan_sources(plans),
                    "blocking_issues": [] if verdict == "approved" else [{
                        "id": "B1", "title": "补充边界条件验证", "requirement": "边界处理", "impact": "边界输入未覆盖",
                        "evidence": "方案缺少边界步骤", "verification": "检查方案步骤",
                    }],
                    "p0_count": 0,
                    "p1_count": int(verdict == "changes_requested"),
                }
                return WorkflowNodeExecutionResult(
                    output_text=json.dumps(payload, ensure_ascii=False),
                    native_session_id=f"mock_wf_{node.node_id}",
                )
            cand_diff_src = next((s for s in input_sources if s.get("kind") == "candidate_diff"), None)
            if node.review_target == "candidate_diff" and cand_diff_src is not None and verdict == "approved":
                raw_diff_txt = str(cand_diff_src.get("output_text") or "")
                m_base = re.search(r"^Base SHA:\s*([0-9a-fA-F]{40,64})$", raw_diff_txt, re.M)
                m_head = re.search(r"^Head SHA:\s*([0-9a-fA-F]{40,64})$", raw_diff_txt, re.M)
                if m_base and m_head:
                    formal_payload = {
                        "verdict": "REVIEW_PASS",
                        "acceptance_results": mock_results(cand_diff_src.get("acceptance_criteria", [])),
                        "approved": True,
                        "blocking_issues": [],
                        "reviewed_base_sha": m_base.group(1),
                        "reviewed_head_sha": m_head.group(1),
                        "full_diff_reviewed": True,
                    }
                    return WorkflowNodeExecutionResult(
                        output_text=json.dumps(formal_payload, ensure_ascii=False),
                        output_json=formal_payload,
                        review_verdict="approved",
                        native_session_id=f"mock_wf_{node.node_id}",
                    )
            findings = (
                [{"severity": "p1", "title": "补充边界条件验证", "detail": "建议增加空输入与并发边界断言"}]
                if verdict == "changes_requested"
                else []
            )
            payload = {
                "verdict": verdict,
                "summary": f"{node.title} 完成审阅（{verdict}）",
                "findings": findings,
                "sources": [s.get("source_node_id") for s in input_sources],
            }
            text = (
                f"[{node.title}] 审阅结论：{verdict}\n"
                f"{upstream_note}\n"
                + json.dumps(payload, ensure_ascii=False, indent=2)
            )
            return WorkflowNodeExecutionResult(
                output_text=text,
                output_json=payload,
                review_verdict=verdict,
                native_session_id=f"mock_wf_{node.node_id}",
            )

        if node.kind == "summarize":
            bullets = "\n".join(
                f"- {s.get('title')} ({s.get('kind')}"
                + (f", verdict={s.get('review_verdict')}" if s.get("review_verdict") else "")
                + f"): {str(s.get('summary') or '')[:120]}"
                for s in input_sources
            )
            text = f"[{node.title}] 汇总报告\n{upstream_note}\n{bullets}".strip()
            return WorkflowNodeExecutionResult(
                output_text=text,
                output_json={"summary": f"汇总 {len(input_sources)} 份上游结果", "sources": [s.get("source_node_id") for s in input_sources]},
                native_session_id=f"mock_wf_{node.node_id}",
            )

        mode_label = f"（{node.execution_mode}）" if node.execution_mode else ""
        if node.kind == "execute" and node.execution_mode == "modify_code" and (cwd / ".git").exists():
            mock_file = cwd / f"mock_{node.node_id}.txt"
            mock_file.write_text(f"Mock isolated write for {node.node_id} ({mission.title})\n", encoding="utf-8")
        revised_suffix = (
            "\n（已按审阅意见修订）"
            if any(s.get("kind") == "review_feedback" for s in input_sources)
            else ""
        )
        text = f"[{node.title}]{mode_label} 已完成\n{upstream_note}\n目标：{mission.goal}{revised_suffix}"
        return WorkflowNodeExecutionResult(
            output_text=text,
            output_json={"summary": f"{node.title} 完成", "sources": [s.get("source_node_id") for s in input_sources]},
            native_session_id=f"mock_wf_{node.node_id}",
        )

    return _exec


class WorkflowDagScheduler:
    """Dependency-driven asynchronous DAG scheduler persisted in SQLite."""

    def __init__(
        self,
        *,
        store: NiceStore,
        approval_broker: ApprovalBroker | None = None,
        workspace_manager: WorkspaceManager | None = None,
        gate_runner: QualityGateRunner | None = None,
        require_sandboxed_gates: bool = True,
        worktree_root: Path | str | None = None,
        custom_argv_by_provider: dict[str, Sequence[str]] | None = None,
        agy_custom_argv: Sequence[str] | None = None,
        codex_custom_argv: Sequence[str] | None = None,
        node_executor: NodeExecutor | None = None,
        stream_callback: Callable[[str, str, str, str], None] | None = None,
        on_approval_created: Callable[[ApprovalRecord], Any] | None = None,
        on_state_changed: Callable[[str], None] | None = None,
        io_lock: threading.RLock | None = None,
        node_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        budget_policy: BudgetPolicy | None = None,
        budget_manager: BudgetManager | None = None,
        quota_refresher: Callable[[str, Path], Awaitable[list[ProviderQuotaSnapshotRecord]]] | None = None,
        enable_structured_handoff: bool | None = None,
        enable_readonly_session_resume: bool | None = None,
        enable_skills_summary: bool | None = None,
        enable_bounded_self_heal: bool = False,
        max_l2_self_heal_rounds: int = 2,
        max_l3_rework_rounds: int = 3,
        auto_gate_detector: Callable[[Path | str], AutoGateDetection] | None = None,
        web_previews: WebPreviews | None = None,
    ) -> None:
        self.store = store
        self.io_lock = io_lock or threading.RLock()
        self.approval_broker = approval_broker or ApprovalBroker(store=store, io_lock=self.io_lock)
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.gate_runner = gate_runner or QualityGateRunner()
        self.require_sandboxed_gates = require_sandboxed_gates
        self._worktree_root = Path(worktree_root).resolve() if worktree_root else None
        self.custom_argv_by_provider = {Provider.ANTIGRAVITY: agy_custom_argv, Provider.CODEX: codex_custom_argv, **(custom_argv_by_provider or {})}
        self._custom_node_executor = node_executor
        self._stream_callback = stream_callback
        self._on_approval_created = on_approval_created
        self._on_state_changed = on_state_changed
        self.node_timeout_s = node_timeout_s
        self.budget_manager = budget_manager or BudgetManager(store=store, policy=budget_policy)
        self._quota_refresher = quota_refresher
        self._enable_structured_handoff = enable_structured_handoff
        self._enable_readonly_session_resume = enable_readonly_session_resume
        self._enable_skills_summary = enable_skills_summary
        self._enable_bounded_self_heal = bool(enable_bounded_self_heal)
        self._max_l2_self_heal_rounds = max(0, min(int(max_l2_self_heal_rounds), 2))
        self._max_l3_rework_rounds = max(0, min(int(max_l3_rework_rounds), 3))
        self._auto_gate_detector = auto_gate_detector or detect_candidate_gates
        self.web_previews = web_previews
        self.lock_context = LockContext(owner_id=f"wf_sched_{uuid.uuid4().hex[:8]}")
        self.scrubber = StreamScrubber()
        self.merge_service = WorkflowCandidateMergeService(
            store=store,
            workspace_manager=self.workspace_manager,
            lock_context=self.lock_context,
            require_sandboxed_gates=require_sandboxed_gates,
            on_event=lambda ev: (
                self._stream_callback(
                    ev.mission_id,
                    str(ev.seq or 0),
                    ev.kind,
                    json.dumps(ev.payload, ensure_ascii=False),
                )
                if self._stream_callback is not None
                else None
            ),
        )

        self._cancel_events: dict[str, asyncio.Event] = {}
        self._wake_events: dict[str, asyncio.Event] = {}
        self._external_ready_nodes: dict[str, list[str]] = {}
        self._cancelled_missions: set[str] = set()
        self._suspended_missions: set[str] = set()
        self._mission_loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._active_node_tasks: dict[str, set[asyncio.Task[Any]]] = {}

    # The original injection attributes remain live aliases; quota probes, panel
    # reviews and scheduled turns must all resolve the same per-provider command.
    @property
    def codex_custom_argv(self) -> Sequence[str] | None:
        return self.custom_argv_by_provider.get(Provider.CODEX)

    @codex_custom_argv.setter
    def codex_custom_argv(self, argv: Sequence[str] | None) -> None:
        self.custom_argv_by_provider[Provider.CODEX] = argv

    @property
    def agy_custom_argv(self) -> Sequence[str] | None:
        return self.custom_argv_by_provider.get(Provider.ANTIGRAVITY)

    @agy_custom_argv.setter
    def agy_custom_argv(self, argv: Sequence[str] | None) -> None:
        self.custom_argv_by_provider[Provider.ANTIGRAVITY] = argv

    def _worktree_root_for(self, repo_root: Path) -> Path:
        if self._worktree_root is not None:
            return self._worktree_root
        db_p = getattr(self.store, "db_path", None)
        if db_p and str(db_p) != ":memory:":
            return (Path(db_p).resolve().parent / "worktrees").resolve()
        return (Path(tempfile.gettempdir()) / "nice-workflow-worktrees").resolve()

    @staticmethod
    def _node_lock_context(tag: str) -> LockContext:
        return LockContext(owner_id=f"wf_{tag}_{uuid.uuid4().hex[:6]}")

    def _emit_event(
        self,
        mission_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        node_id: str | None = None,
    ) -> None:
        enriched = dict(payload)
        if node_id is not None:
            enriched.setdefault("node_id", node_id)
        safe_json = scrub_secret_text(json.dumps(enriched, ensure_ascii=False))
        safe_payload = json.loads(safe_json)
        ev = MissionEventRecord(
            seq=None,
            mission_id=mission_id,
            step_id=node_id,
            run_id=None,
            stage=1,
            kind=kind,
            summary=kind,
            payload=safe_payload,
        )
        recorded = self.store.append_mission_event(ev)
        if self._stream_callback is not None:
            self._stream_callback(mission_id, str(recorded.seq or 0), kind, safe_json)

    def _notify_state_changed(self, mission_id: str) -> None:
        if self._on_state_changed is not None:
            try:
                self._on_state_changed(mission_id)
            except Exception:
                pass

    def create_workflow_mission(
        self,
        *,
        repo_root: Path | str,
        title: str,
        prompt: str,
        workflow: WorkflowGraphSnapshot | dict[str, Any],
        target_branch: str | None = None,
        parent_mission_id: str | None = None,
        wish_text: str | None = None,
        iteration: dict[str, Any] | None = None,
        serial: bool = False,
        attachments: list | None = None,
        require_acceptance: bool = False,
        max_concurrency: int = 2,
        mock_mode: bool = False,
        gate_commands: Sequence[tuple[str, str | Sequence[str]] | dict[str, Any]] = (),
        stage_models: dict[str, dict[str, Any]] | None = None,
        allow_write: bool = True,
        workflow_source: str = "manual",
        enforce_generated_policy: bool = False,
        gate_mode: str = "local",
        gate_source: str = "manual",
        models_catalog: Sequence[dict[str, Any]] | None = None,
        declared_protected_paths: Sequence[str] = (),
        project_policy_id: str | None = None,
        supervisor_pid: int | None = None,
        supervisor_create_time_ns: int | None = None,
        worker_pid: int | None = None,
        worker_create_time_ns: int | None = None,
    ) -> tuple[MissionRecord, WorkflowRunRecord]:
        """Validate DAG + pre-freeze policy gate, freeze snapshot & gate commands, and persist atomically."""
        graph = workflow if isinstance(workflow, WorkflowGraphSnapshot) else parse_and_validate_workflow_graph(workflow)

        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not (1 <= max_concurrency <= 4):
            raise MissionError("INVALID_ARGS", "`max_concurrency` must be an integer between 1 and 4.")

        if gate_mode not in ("local", "strict_offline"):
            raise MissionError("INVALID_GATE_MODE", "gate_mode must be local or strict_offline.")
        if gate_source not in ("manual", "auto"):
            raise MissionError("INVALID_GATE_SOURCE", "gate_source must be manual or auto.")
        normalized_gates, gates_sha = normalize_gate_commands(gate_commands)
        eff_gate_source = "manual" if normalized_gates else gate_source
        gate_commands_json = json.dumps(normalized_gates, separators=(",", ":"), ensure_ascii=False)

        auto_delivery = (graph.delivery_mode == "auto_merge" if graph.delivery_mode
                         else workflow_source in ("auto_route", "generated"))
        strict_policy = bool(
            enforce_generated_policy or workflow_source in ("auto_route", "generated")
        )
        latest_quotas: list[ProviderQuotaSnapshotRecord] = []
        try:
            for prov_name in ACTIVE_PROVIDERS:
                latest_quotas.extend(self.store.list_provider_quota_snapshots(provider=prov_name, limit=4))
        except Exception:
            latest_quotas = []

        policy_val = validate_generated_workflow_policy(
            graph,
            goal=prompt,
            allow_write=bool(allow_write),
            allowed_models_catalog=models_catalog,
            enforce_model_whitelist=strict_policy,
            allow_custom_models=not strict_policy,
            gate_commands=normalized_gates,
            gate_source=eff_gate_source,
            declared_protected_paths=declared_protected_paths,
            provider_quotas=latest_quotas,
            budget_policy=self.budget_manager.policy,
            require_deliverable=graph.delivery_mode in ("auto_merge", "confirm", "competition"),
            inherited_high_risk=bool(iteration and iteration.get("high_risk")),
        )
        if graph.delivery_mode in ("auto_merge", "confirm", "competition") and (not policy_val.valid or not policy_val.deliverable):
            message = policy_val.violations[0].message if policy_val.violations else "交付需要写入节点、测试和终审。"
            raise MissionError("WORKFLOW_POLICY_VIOLATION", message)
        if not allow_write:
            unauth = [v for v in policy_val.violations if v.code == "POLICY_UNAUTHORIZED_WRITE_NODE"]
            if unauth:
                raise MissionError(
                    "WORKFLOW_POLICY_VIOLATION",
                    unauth[0].message,
                    details={"violations": [v.to_dict() for v in unauth]},
                )
        if strict_policy and not policy_val.valid:
            first_msg = policy_val.violations[0].message if policy_val.violations else "工作流未通过冻结前策略门禁。"
            raise MissionError(
                "WORKFLOW_POLICY_VIOLATION",
                first_msg,
                details={"violations": [v.to_dict() for v in policy_val.violations]},
            )

        repo = Path(repo_root).resolve()
        common_dir = resolve_git_common_dir(repo)
        with self.lock_context.repo_lock(repo):
            eff_branch = (target_branch or "").strip() or "main"
            base_sha = get_branch_head_sha(repo, eff_branch)
            if iteration and iteration.get("target_sha", base_sha) != base_sha:
                raise MissionError("ITERATION_CHANGED", "目标分支已更新，请重新核对版本。")

        bound_policy = None
        if project_policy_id:
            repo_sha = compute_repo_common_dir_sha256(common_dir, is_common_dir=True)
            pol_rec = self.store.get_project_policy(project_policy_id)
            ok_pol, pol_err = is_policy_currently_valid(
                pol_rec,
                expected_repo_common_dir_sha256=repo_sha,
                expected_target_branch=eff_branch,
                expected_gate_commands_sha256=gates_sha,
            )
            if not ok_pol or pol_rec is None:
                raise MissionError(
                    pol_err,
                    f"Cannot bind project policy `{project_policy_id}` to workflow mission ({pol_err}).",
                )
            bound_policy = pol_rec
            max_concurrency = min(max_concurrency, int(pol_rec.max_concurrency))

        mission_id = f"msn_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        eff_in_map, consumed_map = _compute_effective_write_candidate_flow(graph)
        all_consumed: set[str] = set()
        for cs in consumed_map.values():
            all_consumed |= cs
        w_nodes = [n for n in graph.nodes if n.kind == "execute" and n.execution_mode == "modify_code"]
        term_writes = [n for n in w_nodes if n.node_id not in all_consumed]
        diff_revs = [n for n in graph.nodes if n.kind == "review" and n.review_target == "candidate_diff"]
        policy_has_terminal_l3 = (
            bool(term_writes)
            and all(
                any(twn.node_id in eff_in_map.get(rn.node_id, set()) for rn in diff_revs)
                for twn in term_writes
            )
            if w_nodes
            else False
        )
        if graph.delivery_mode == "auto_merge" and len(term_writes) != 1:
            raise MissionError("WORKFLOW_POLICY_VIOLATION", "自动合并要求唯一最终候选，请添加整合节点。")
        automatic = bool(auto_delivery or workflow_source in ("auto_route", "generated")
                         or self._enable_bounded_self_heal or bound_policy)
        inputs, manifest = prepare_inputs(attachments if attachments is not None else [], graph)
        frozen_snapshot = {
            **({"project_notes": self.store.project_notes(common_dir)} if serial else {}),
            **({"inputs": manifest} if manifest else {}),
            "workflow": graph.to_dict(),
            "rework_limits": effective_limits(graph, automatic, self._max_l2_self_heal_rounds, self._max_l3_rework_rounds),
            "auto_rework": automatic,
            "web_acceptance": self.web_previews is not None,
            "require_acceptance": require_acceptance,
            "change_targets": change_targets(graph),
            "review_pool": review_pool(models_catalog),
            **({"parent_mission_id": parent_mission_id, "wish_text": wish_text} if parent_mission_id else {}),
            **({"iteration": iteration} if iteration else {}),
            "target_branch": eff_branch,
            "base_commit_sha": base_sha,
            "goal": prompt,
            "gate_commands": normalized_gates,
            "gate_commands_sha256": gates_sha,
            "manual_review_provider": singleton_review_provider(graph, models_catalog or ()),
            "workflow_source": str(workflow_source or "manual"),
            "gate_mode": "strict_offline" if bound_policy and bound_policy.auto_merge_local else gate_mode,
            "gate_source": eff_gate_source,
            "auto_delivery": auto_delivery,
            "mock_mode": bool(mock_mode),
            "enforce_generated_policy": bool(strict_policy),
            "planning_risk_level": "high" if policy_val.is_high_risk else "low",
            "declared_protected_paths": list(policy_val.matched_protected_paths),
            "policy_deliverable": bool(policy_val.deliverable),
            "policy_has_terminal_l3": bool(policy_has_terminal_l3),
            "allow_write": bool(allow_write),
        }
        if bound_policy is not None:
            frozen_snapshot["project_policy_id"] = bound_policy.policy_id
            frozen_snapshot["project_policy_version_sha256"] = bound_policy.policy_version_sha256
            frozen_snapshot["project_policy_auto_merge_local"] = bool(bound_policy.auto_merge_local)
            frozen_snapshot["project_policy_max_calls"] = int(bound_policy.max_calls_per_mission)
        snapshot_json = json.dumps(frozen_snapshot, ensure_ascii=False, sort_keys=True)
        snapshot_sha256 = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()

        mission = MissionRecord(
            mission_id=mission_id,
            title=title.strip() or "Nice Workflow",
            goal=prompt,
            repo_root=str(repo),
            repo_common_dir=str(common_dir),
            target_branch=eff_branch,
            base_commit_sha=base_sha,
            status="running",
            current_stage=1,
            stage_models=stage_models or _fallback_stage_models_from_graph(graph),
            gate_commands=normalized_gates,
            gate_commands_sha256=gates_sha,
            supervisor_pid=supervisor_pid,
            supervisor_create_time_ns=supervisor_create_time_ns,
            worker_pid=worker_pid if worker_pid is not None else os.getpid(),
            worker_create_time_ns=(
                worker_create_time_ns
                if worker_create_time_ns is not None
                else get_process_create_time_ns(os.getpid())
            ),
            created_at=now,
            updated_at=now,
        )
        wf_run = WorkflowRunRecord(
            mission_id=mission_id,
            workflow_format_version=2,
            snapshot_json=snapshot_json,
            snapshot_sha256=snapshot_sha256,
            max_concurrency=max_concurrency,
            status="running",
            target_branch=eff_branch,
            base_commit_sha=base_sha,
            gate_commands_json=gate_commands_json,
            gate_commands_sha256=gates_sha,
            created_at=now,
            updated_at=now,
        )
        initial_nodes = [
            WorkflowNodeRunRecord(
                id=f"wnr_{uuid.uuid4().hex[:12]}",
                mission_id=mission_id,
                node_id=node.node_id,
                kind=node.kind,
                title=node.title,
                attempt_no=1,
                status="pending",
                review_verdict=None,
                provider=node.model.provider,
                native_model=node.model.native_model,
                reasoning_level=node.model.reasoning_level,
            )
            for node in graph.nodes
        ]
        wf_run = self.store.create_workflow_run(mission, wf_run, initial_nodes, serial=serial, inputs=inputs)
        if wf_run.status == "queued":
            mission = self.store.get_mission(mission_id)
            self._emit_event(mission_id, "workflow_queued", self.store.dependency(mission_id))
            return mission, wf_run
        self._emit_event(
            mission_id,
            "workflow_run_created",
            {
                "title": mission.title,
                "target_branch": eff_branch,
                "base_commit_sha": base_sha,
                "snapshot_sha256": snapshot_sha256,
                "node_count": len(graph.nodes),
                "max_concurrency": max_concurrency,
            },
        )
        return mission, wf_run

    def _signal_loop_stop_tasks(
        self,
        mission_id: str,
        ev: asyncio.Event | None,
        tasks: Sequence[asyncio.Task[Any]],
        loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        def _apply() -> None:
            if ev is not None:
                ev.set()
            for t in tasks:
                if not t.done():
                    t.cancel()

        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        if loop is not None and cur_loop is not loop and loop.is_running():
            try:
                loop.call_soon_threadsafe(_apply)
                return
            except RuntimeError:
                pass
        _apply()

    def cancel(self, mission_id: str) -> None:
        """Signal cooperative cancellation and abort active node tasks cleanly."""
        with self.io_lock:
            self._suspended_missions.discard(mission_id)
            self._cancelled_missions.add(mission_id)
            ev = self._cancel_events.get(mission_id)
            loop = self._mission_loops.get(mission_id)
            tasks = list(self._active_node_tasks.get(mission_id) or ())
        self._signal_loop_stop_tasks(mission_id, ev, tasks, loop)
        self.approval_broker.cancel_mission_pending(mission_id)

    def suspend_for_shutdown(
        self,
        mission_id: str,
        *,
        reason: str = "WORKER_SHUTDOWN_PAUSED",
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Suspend an active DAG on worker/window close without cancelling write nodes."""
        with self.io_lock:
            if mission_id in self._cancelled_missions:
                return {"suspended": False, "reason": "ALREADY_CANCELLED"}
            self._suspended_missions.add(mission_id)
            ev = self._cancel_events.get(mission_id)
            loop = self._mission_loops.get(mission_id)
            tasks = list(self._active_node_tasks.get(mission_id) or ())
        self._signal_loop_stop_tasks(mission_id, ev, tasks, loop)
        self.approval_broker.cancel_mission_pending(mission_id)

        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            return {"suspended": False, "reason": "WORKFLOW_RUN_NOT_FOUND"}
        if expected_generation is not None and mission.owner_generation != expected_generation:
            return {"suspended": False, "reason": "STALE_MISSION_GENERATION"}
        if wf_run.status in ("completed", "cancelled", "failed"):
            return {"suspended": False, "reason": "ALREADY_TERMINAL", "status": wf_run.status}

        frozen_obj = json.loads(wf_run.snapshot_json)
        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        node_by_id = {n.node_id: n for n in graph.nodes}
        paused_unknown_nodes: list[str] = []

        for nr in self.store.list_latest_workflow_node_runs(mission_id):
            if nr.status != "running":
                continue
            spec = node_by_id.get(nr.node_id)
            if spec is not None and spec.kind == "execute" and spec.execution_mode == "modify_code":
                if nr.worktree_path:
                    res_state = self._reconcile_interrupted_write_node_locked(mission, wf_run, spec, nr, expected_generation=mission.owner_generation)
                    if res_state == "paused_unknown":
                        paused_unknown_nodes.append(nr.node_id)
                else:
                    self.store.update_workflow_node_run(
                        mission_id,
                        nr.node_id,
                        attempt_no=nr.attempt_no, expected_generation=mission.owner_generation,
                        only_if_statuses=("running",),
                        status="paused_unknown",
                        error_code="WRITE_NODE_OUTCOME_UNKNOWN",
                        error_message="写入节点在工作进程关闭时中断（尚未保存工作树路径），请选择清理重试或中止。",
                        conflict_info_json=self._missing_worktree_info(nr),
                        ended_at=utc_now_iso(),
                    )
                    paused_unknown_nodes.append(nr.node_id)
            else:
                self.store.update_workflow_node_run(
                    mission_id,
                    nr.node_id,
                    attempt_no=nr.attempt_no, expected_generation=mission.owner_generation,
                    only_if_statuses=("running",),
                    status="ready",
                    started_at=None,
                )

        pause_reason = self._pause_reason_for_active_nodes(mission_id) or reason
        updated_wf = self.store.update_workflow_run_status(
            mission_id,
            "paused_for_human",
            pause_reason=pause_reason,
            only_if_non_terminal=True, expected_generation=mission.owner_generation,
        )
        if updated_wf > 0:
            self._emit_event(
                mission_id,
                "workflow_run_paused_for_human",
                {
                    "status": "paused_for_human",
                    "pause_reason": pause_reason,
                    "paused_unknown_nodes": paused_unknown_nodes,
                    "shutdown_suspended": True,
                },
            )
        return {
            "suspended": True,
            "status": "paused_for_human",
            "pause_reason": pause_reason,
            "paused_unknown_nodes": paused_unknown_nodes,
        }

    def _record_codex_quota_snapshots(self, snapshots: list[ProviderQuotaSnapshotRecord]) -> None:
        for snap in snapshots:
            try:
                self.store.record_provider_quota_snapshot(snap)
            except Exception:
                pass

    def _persist_dag_node_telemetry(
        self,
        *,
        mission: MissionRecord,
        node: WorkflowNodeSpec,
        attempt_no: int,
        native_session_id: str,
        turn_res: TurnResult | None = None,
        rpc_error: RpcError | None = None,
        duration_s: float = 0.0,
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
                dur = float(duration_s)
                native_turn_id = ""
            else:
                return
            rec = NodeTelemetryRecord(
                id=f"tel_{uuid.uuid4().hex[:16]}",
                mission_id=mission.mission_id,
                owner_generation=int(mission.owner_generation),
                scope_kind="dag_node",
                node_id=node.node_id,
                candidate_id="",
                attempt_no=max(1, int(attempt_no)),
                provider=node.model.provider,
                native_model=node.model.native_model,
                reasoning_level=node.model.reasoning_level,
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
            self.store.upsert_node_telemetry(rec)
        except Exception:
            pass

    async def _execute_node_with_real_adapter(
        self,
        mission: MissionRecord,
        node: WorkflowNodeSpec,
        input_sources: list[dict[str, Any]],
        cwd: Path,
        *,
        attempt_no: int,
        on_before_dispatch: Callable[[], None] | None = None,
        resume_session_id: str | None = None,
        turn_timeout_s: float | None = None,
    ) -> WorkflowNodeExecutionResult:
        is_write_node = node.kind == "execute" and node.execution_mode == "modify_code"
        repo_root = Path(mission.repo_root).resolve()
        if is_write_node:
            wt_check = verify_isolated_workspace(
                cwd,
                expected_repo_root=repo_root,
                managed_worktree_root=self._worktree_root_for(repo_root),
            )
            if not wt_check.is_isolated_worktree:
                raise WorkspaceIsolationError(
                    f"Refusing write node `{node.title}` outside verified linked worktree: {wt_check.reason}"
                )

        provider = Provider(node.model.provider)
        profile = _profile_for_provider_and_model(
            provider, node.model.native_model, allow_custom=True
        )
        perm_mode = PermissionMode.STRICT_ASK if is_write_node else PermissionMode.READ_ONLY
        policy = StagePolicySpec(
            stage=3 if is_write_node else 1,
            provider=provider,
            native_model=node.model.native_model,
            reasoning_level=node.model.reasoning_level,
            required_permission_mode=perm_mode,
            target_branch=mission.target_branch,
            base_commit_sha=mission.base_commit_sha,
        )
        wf_for_prompt = self.store.get_workflow_run(mission.mission_id)
        frozen = json.loads(wf_for_prompt.snapshot_json) if wf_for_prompt else {}
        policy_id = frozen.get("project_policy_id")
        iteration_source = frozen_iteration_source(wf_for_prompt)
        repo_hash = compute_repo_common_dir_sha256(mission.repo_common_dir, is_common_dir=True) if policy_id else None
        eff_prompt_gate_source = workflow_gate_source(wf_for_prompt) if wf_for_prompt is not None else "manual"
        prompt = _build_node_prompt(
            mission,
            node,
            input_sources,
            use_structured_handoff=is_structured_handoff_enabled(self._enable_structured_handoff),
            skills_summary=(
                collect_repo_skills_summary(cwd if iteration_source is not None else repo_root)
                if is_skills_summary_enabled(self._enable_skills_summary)
                else ""
            ),
            gate_source=eff_prompt_gate_source, review_mode=frozen.get("workflow", {}).get("review_mode", "standard"),
        )
        if iteration_source is not None:
            prompt += (
                "\n\n# 本次迭代起点\n"
                f"选定候选的提交为 {iteration_source['candidate_head_sha']}。"
                "请从当前工作目录读取本节点所处理版本的项目文件。"
            )
        run_id = f"wrun_{uuid.uuid4().hex[:12]}"
        stream_id = f"wstr_{uuid.uuid4().hex[:8]}"

        declared_protected: list[str] = []
        for src in input_sources:
            if src.get("kind") == "plan":
                try:
                    p_obj = extract_single_json_object(str(src.get("output_text") or ""))
                    for dp in p_obj.get("declared_protected_paths") or ():
                        if str(dp).strip() and str(dp).strip() not in declared_protected:
                            declared_protected.append(str(dp).strip())
                except Exception:
                    pass

        capabilities = get_provider_spec(provider).capabilities
        adapter = create_adapter(provider, cwd=cwd, custom_argv=self.custom_argv_by_provider.get(provider),
                                 on_rate_limits_updated=self._record_codex_quota_snapshots)

        saw_delta = False

        def emit_speech(text: str) -> None:
            # A persisted string field is capped at 4000 chars. Split before that cap.
            for start in range(0, len(text), 4000):
                self._emit_event(
                    mission.mission_id, "stream_delta",
                    {"text": text[start:start + 4000], "attempt_no": attempt_no, "native_model": node.model.native_model},
                    node_id=node.node_id,
                )

        async def _on_event(ev: AdapterEvent) -> None:
            nonlocal saw_delta
            if ev.kind == "text_delta":
                delta = str(ev.payload.get("delta") or "")
                saw_delta = saw_delta or bool(delta)
                emit_speech(self.scrubber.feed(run_id, stream_id, delta))
            elif ev.kind in ("tool_started", "tool_output", "tool_completed", "error", "warning"):
                self._emit_event(
                    mission.mission_id,
                    ev.kind,
                    dict(ev.payload),
                    node_id=node.node_id,
                )

        launch_generation = int(mission.owner_generation)

        async def _on_approval(req: AdapterApprovalRequest) -> AdapterApprovalDecision:
            if not self._workflow_execution_owned(mission.mission_id, launch_generation):
                return AdapterApprovalDecision(approved=False, reason="STALE_MISSION_GENERATION", decided_by="system")

            prompted = False

            async def _notify_apr(apr_rec: ApprovalRecord) -> None:
                nonlocal prompted
                prompted = True
                if self._on_approval_created is not None:
                    res = self._on_approval_created(apr_rec)
                    if asyncio.iscoroutine(res):
                        await res

            decision = await self.approval_broker.handle_mission_request(
                mission_id=mission.mission_id,
                mission_generation=launch_generation,
                task_id=f"wf_{mission.mission_id}_{node.node_id}",
                run_id=run_id,
                req=req,
                authorized_workspace=cwd,
                read_only_enforce=(not is_write_node),
                acp_stage3_guard=(is_write_node and capabilities.protocol in ("acp", "claude_stream_json")),
                auto_allow_worktree_commands=(is_write_node and not policy_id),
                forbidden_roots=self.store.sensitive_paths() if hasattr(self.store, "sensitive_paths") else (),
                declared_protected_paths=declared_protected,
                on_approval_created=_notify_apr if self._on_approval_created is not None else None,
                is_cancelled_fn=lambda: (
                    mission.mission_id in self._cancelled_missions
                    or not self._workflow_execution_owned(mission.mission_id, launch_generation)
                ),
                defer_dispatch_commit=True,
                project_policy_id=policy_id,
                project_policy_version_sha256=frozen.get("project_policy_version_sha256"),
                repo_common_dir_sha256=repo_hash,
                target_branch=mission.target_branch,
                extra_payload={
                    "workflow_is_dag": True,
                    "node_id": node.node_id,
                    "node_title": node.title,
                    "node_kind": node.kind,
                    "provider": node.model.provider,
                    "native_model": node.model.native_model,
                    "reasoning_level": node.model.reasoning_level,
                },
            )
            if prompted:
                self._notify_state_changed(mission.mission_id)
            return decision

        handle = None
        try:
            open_kwargs: dict[str, Any] = {
                "cwd": cwd,
                "model_profile": profile,
                "session_id": None,
                "reasoning_level": node.model.reasoning_level,
                "permission_mode": perm_mode,
                "stage_policy": policy,
                "require_protocol_evidence": provider in {Provider.CODEX, Provider.ANTIGRAVITY},
            }
            if capabilities.protocol in ("acp", "claude_stream_json"):
                open_kwargs["expected_repo_root"] = repo_root
            if provider not in {Provider.CODEX, Provider.ANTIGRAVITY}:
                open_kwargs["native_model"] = node.model.native_model
                open_kwargs["workspace_verified_isolated"] = is_write_node
                open_kwargs["managed_worktree_root"] = self._worktree_root_for(repo_root)

            effective_resume_sid = (
                str(resume_session_id).strip()
                if (capabilities.supports_session_resume and not is_write_node and resume_session_id and str(resume_session_id).strip())
                else None
            )
            if effective_resume_sid:
                try:
                    handle = await adapter.open_session(**{**open_kwargs, "session_id": effective_resume_sid})
                except Exception as resume_exc:
                    self._emit_event(
                        mission.mission_id,
                        "workflow_session_resume_fallback",
                        {
                            "node_id": node.node_id,
                            "provider": node.model.provider,
                            "requested_session_id": effective_resume_sid,
                            "reason": scrub_secret_text(str(resume_exc), max_len=300),
                        },
                        node_id=node.node_id,
                    )
                    try:
                        await adapter.close(grace_s=0.3)
                    except Exception:
                        pass
                    handle = await adapter.open_session(**open_kwargs)
            else:
                handle = await adapter.open_session(**open_kwargs)

            if capabilities.supports_quota_probe:
                fresh_snaps: list[ProviderQuotaSnapshotRecord] = []
                try:
                    fresh_snaps = await adapter.read_rate_limits(timeout_s=5.0)
                except Exception:
                    fresh_snaps = []
                if fresh_snaps and self.budget_manager.is_enforced():
                    recheck = self.budget_manager.check_fresh_quota_admission(
                        node.model.provider,
                        fresh_snaps,
                        is_final_review=self._is_final_review_node(node),
                    )
                    if not recheck.allowed:
                        raise QuotaBlockedBeforeDispatchError(
                            reason_code=recheck.reason_code,
                            message=recheck.message,
                            provider=node.model.provider,
                            cooldown_until_epoch_s=recheck.cooldown_until_epoch_s,
                            snapshot=recheck.snapshot,
                        )
                if is_skills_summary_enabled(self._enable_skills_summary):
                    try:
                        codex_skills = await adapter.list_skills(timeout_s=3.0)
                        if codex_skills:
                            enriched_skills = collect_repo_skills_summary(repo_root, codex_skills=codex_skills)
                            if enriched_skills:
                                prompt = _build_node_prompt(
                                    mission,
                                    node,
                                    input_sources,
                                    use_structured_handoff=is_structured_handoff_enabled(self._enable_structured_handoff),
                                    skills_summary=enriched_skills,
                                    gate_source=eff_prompt_gate_source, review_mode=frozen.get("workflow", {}).get("review_mode", "standard"),
                                )
                    except Exception:
                        pass
            images = []
            if frozen.get("inputs", {}).get("reader") == node.node_id:
                images = [f for f in self.store.workflow_inputs(mission.mission_id) if f["mime"].startswith("image/")]
            try:
                turn_res = await adapter.run_turn(
                    handle,
                    prompt,
                    on_event=_on_event,
                    on_approval=_on_approval,
                    on_before_rpc_send=on_before_dispatch,
                    **({"images": images} if images else {}),
                    timeout_s=self.node_timeout_s if turn_timeout_s is None else turn_timeout_s,
                )
            except RpcError as rpc_exc:
                self._persist_dag_node_telemetry(
                    mission=mission,
                    node=node,
                    attempt_no=attempt_no,
                    native_session_id=handle.native_session_id if handle is not None else "",
                    rpc_error=rpc_exc,
                )
                rl_flag, err_cat, retry_after_s = classify_provider_error(
                    message=rpc_exc.rpc_message,
                    rpc_code=rpc_exc.code,
                    data=rpc_exc.data,
                )
                if rl_flag:
                    raise RateLimitedNodeError(
                        provider=node.model.provider,
                        error_code=err_cat or "rate_limited_rpc",
                        message=rpc_exc.rpc_message or str(rpc_exc),
                        retry_after_s=retry_after_s,
                        side_effect_observed=False,
                        side_effect_uncertain=is_write_node,
                    ) from rpc_exc
                raise
            self._persist_dag_node_telemetry(
                mission=mission,
                node=node,
                attempt_no=attempt_no,
                native_session_id=handle.native_session_id,
                turn_res=turn_res,
            )
            if turn_res.rate_limited:
                _, err_cat, retry_after_s = classify_provider_error(
                    error_code=turn_res.error_code,
                    message=turn_res.error,
                )
                resets_at: int | None = None
                if capabilities.supports_quota_probe:
                    latest_snaps = self.store.list_provider_quota_snapshots("codex", limit=10)
                    for s in latest_snaps:
                        if s.limit_id == "codex" or not s.limit_id:
                            cands = [r for r in (s.primary_resets_at, s.secondary_resets_at) if r is not None]
                            if cands:
                                resets_at = min(cands)
                            break
                raise RateLimitedNodeError(
                    provider=node.model.provider,
                    error_code=turn_res.error_code or err_cat or "rate_limited",
                    message=turn_res.error or "Provider rate limit reached.",
                    retry_after_s=retry_after_s,
                    resets_at_epoch_s=resets_at,
                    side_effect_observed=bool(turn_res.side_effect_observed),
                    side_effect_uncertain=bool(turn_res.side_effect_uncertain),
                )
            if turn_res.status != "completed" or turn_res.output_incomplete or turn_res.error:
                self.scrubber.finish(run_id, stream_id, completed=False)
                raise MissionError(
                    "INCOMPLETE_NODE_TURN",
                    f"Node `{node.title}` turn incomplete (status={turn_res.status!r}): {turn_res.error or 'turn did not finish cleanly'}",
                )
            if not saw_delta and turn_res.text:
                # Some CLIs return a final message without streaming deltas.
                emit_speech(self.scrubber.feed(run_id, stream_id, turn_res.text))
            emit_speech(self.scrubber.finish(run_id, stream_id, completed=True))

            verdict: str | None = None
            output_json: dict[str, Any] = {"summary": _summarize_output_text(turn_res.text)}
            if node.kind == "review":
                verdict, output_json = parse_review_node_output(turn_res.text)

            return WorkflowNodeExecutionResult(
                output_text=turn_res.text,
                output_json=output_json,
                review_verdict=verdict,
                native_session_id=handle.native_session_id,
                session_resumed=bool(handle.resumed),
                clean_side_effect_free=(not turn_res.side_effect_observed and not turn_res.side_effect_uncertain),
            )
        except asyncio.CancelledError:
            self.scrubber.finish(run_id, stream_id, completed=False)
            if handle is not None:
                try:
                    await adapter.cancel_turn(handle)
                except Exception:
                    pass
            raise
        except Exception:
            self.scrubber.finish(run_id, stream_id, completed=False)
            raise
        finally:
            try:
                await adapter.close(grace_s=0.3)
            except Exception:
                pass

    def _pause_reason_for_active_nodes(self, mission_id: str) -> str:
        latest = self.store.list_latest_workflow_node_runs(mission_id)
        for nr in latest:
            if nr.status == "paused_unknown":
                return "WRITE_NODE_OUTCOME_UNKNOWN"
            if nr.status == "paused_conflict":
                return "CANDIDATE_MERGE_CONFLICT"
            if nr.status == "awaiting_approval":
                return "PROTECTED_PATH_APPROVAL_REQUIRED"
        for nr in latest:
            if nr.status == "awaiting_human":
                return nr.error_code or "NODE_AWAITING_HUMAN"
        return ""

    def _delivery_candidate(
        self, mission_id: str, graph: WorkflowGraphSnapshot, write_nodes: set[str],
        latest_nodes: dict[str, WorkflowNodeRunRecord],
    ) -> WorkflowCandidateRecord | None:
        """Only the current terminal write may stand for the workflow's delivery."""
        terminal_writes = {
            nid for nid in write_nodes
            if not (write_nodes & set(compute_downstream_nodes(graph, nid)))
        }
        if len(terminal_writes) != 1:
            return None
        terminal_id = next(iter(terminal_writes))
        terminal_run = latest_nodes.get(terminal_id)
        if terminal_run is None or terminal_run.status != "completed":
            return None
        candidates = [
            c for c in self.store.list_workflow_candidates(mission_id)
            if c.node_id == terminal_id and c.attempt_no == terminal_run.attempt_no
            and c.status in ("ready_to_merge", "merged")
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _signed_delivery_pause_reason(self, candidate: WorkflowCandidateRecord) -> str:
        receipts = self.store.list_workflow_merge_authorizations(
            candidate.mission_id, candidate_id=candidate.candidate_id,
        )
        for receipt in reversed(receipts):
            if (
                receipt.reviewed_candidate_sha != candidate.candidate_head_sha
                or not receipt.merged_commit_sha
                or receipt.merged_commit_sha != receipt.expected_merge_commit_oid
            ):
                continue
            if (
                candidate.status == "merged" and receipt.status == "merged"
                and receipt.worktree_sync_status in ("synced", "skipped_target_advanced")
            ):
                return ""
            if receipt.status == "ref_landed" and receipt.worktree_sync_status == "needs_human_sync":
                return "MERGE_LANDED_NEEDS_SYNC"
        return "POLICY_AUTO_MERGE_NOT_DELIVERED"

    @staticmethod
    def _auto_delivery_enabled(frozen: dict[str, Any]) -> bool:
        # Older tasks stored only the gate source.
        return frozen.get("auto_delivery", frozen.get("gate_source") == "auto") is True

    def _try_auto_delivery(
        self, mission_id: str, generation: int, graph: WorkflowGraphSnapshot,
        write_nodes: set[str], frozen: dict[str, Any],
    ) -> bool:
        """Return True when delivery needs attention and completion must wait."""
        policy_id = frozen.get("project_policy_id")
        version = frozen.get("project_policy_version_sha256")
        if not write_nodes or graph.delivery_mode in ("confirm", "candidate", "competition"):
            return False
        if policy_id:
            if not version or not frozen.get("project_policy_auto_merge_local"):
                return False
        elif not self._auto_delivery_enabled(frozen):
            return False

        latest = {n.node_id: n for n in self.store.list_latest_workflow_node_runs(mission_id)}
        if any(n.node_id not in latest or latest[n.node_id].status != "completed" for n in graph.nodes):
            return False  # The atomic completion check handles incomplete nodes.
        candidate = self._delivery_candidate(mission_id, graph, write_nodes, latest)
        if policy_id:
            reason = self._try_policy_delivery(mission_id, generation, candidate, str(policy_id), str(version))
            event = "workflow_policy_auto_merge_blocked"
            context = {"policy_id": str(policy_id)}
        elif candidate is not None and candidate.status == "ready_to_merge":
            reason, detail = self._land_reviewed_candidate(mission_id, generation, candidate)
            event = "workflow_auto_merge_skipped"
            context = {"detail": detail}
        else:
            return False

        if not reason:
            return False
        if self.store.update_workflow_run_status(
            mission_id, "paused_for_human", pause_reason=reason, only_if_non_terminal=True,
            expected_generation=generation,
        ):
            self._emit_event(
                mission_id, event,
                {**context, "candidate_id": candidate.candidate_id if candidate else None, "reason": reason},
                node_id=candidate.node_id if candidate else None,
            )
        return True

    def _try_policy_delivery(
        self, mission_id: str, generation: int, candidate: WorkflowCandidateRecord | None,
        policy_id: str, version: str,
    ) -> str:
        if candidate is None:
            return "POLICY_AUTO_MERGE_NO_UNIQUE_DELIVERABLE"
        try:
            reason = self._signed_delivery_pause_reason(candidate)
            if reason != "POLICY_AUTO_MERGE_NOT_DELIVERED" or candidate.status != "ready_to_merge":
                return reason
            result = self.merge_service.execute_policy_auto_merge(
                mission_id, candidate.candidate_id, policy_id=policy_id,
                policy_version_sha256=version, owner_generation=generation,
            )
            if result.worktree_sync_status == "needs_human_sync":
                return "MERGE_LANDED_NEEDS_SYNC"
            if result.status == "merged":
                merged = self.store.get_workflow_candidate(candidate.candidate_id)
                if merged is not None:
                    return self._signed_delivery_pause_reason(merged)
            return reason
        except Exception as exc:
            return getattr(exc, "code", None) or "POLICY_AUTO_MERGE_BLOCKED"

    def _land_reviewed_candidate(
        self, mission_id: str, generation: int, candidate: WorkflowCandidateRecord,
    ) -> tuple[str, str]:
        """Use existing receipts for the default route. No extra agent turns."""
        try:
            if json.loads(candidate.protected_paths_touched_json or "[]"):
                return "AUTO_MERGE_NEEDS_HUMAN", "protected_paths_touched"
            pre = self.merge_service.validate_candidate_merge_preconditions(
                mission_id,
                candidate.candidate_id,
                expected_generation=generation,
            )
            if pre.get("same_provider_review"):
                return "AUTO_MERGE_NEEDS_HUMAN", "same_provider_review"
            if pre.get("diff_truncated"):
                return "AUTO_MERGE_NEEDS_HUMAN", "diff_truncated"
            review_ev = pre["review_evidence"]
            mission_end = pre["mission"]
            merge_res = self.merge_service.execute_candidate_merge(
                mission_id,
                candidate.candidate_id,
                approval_id=f"wma_auto_{uuid.uuid4().hex[:10]}",
                owner_generation=generation,
                expected_receipt_id=review_ev.receipt_id,
                expected_binding_snapshot_sha256=pre["binding_snapshot_sha256"],
                expected_target_base_commit_sha=candidate.target_base_commit_sha,
                expected_candidate_ref=f"refs/heads/{candidate.branch_name}",
                expected_reviewed_candidate_sha=candidate.candidate_head_sha,
                expected_target_ref=f"refs/heads/{mission_end.target_branch}",
                expected_old_target_sha=review_ev.target_head_sha_at_review,
                expected_diff_sha256=review_ev.diff_sha256,
                expected_gate_receipt_ids_sha256=pre["gate_receipt_ids_sha256"],
            )
            if merge_res.worktree_sync_status == "needs_human_sync":
                return "MERGE_LANDED_NEEDS_SYNC", "worktree_sync_needs_human"
            if merge_res.status != "merged":
                return "AUTO_MERGE_NEEDS_HUMAN", f"merge_status:{merge_res.status}"
        except Exception as exc:
            return "AUTO_MERGE_NEEDS_HUMAN", getattr(exc, "code", None) or str(exc)[:200]
        self._emit_event(
            mission_id, "workflow_auto_merge_landed",
            {"candidate_id": candidate.candidate_id, "merged_commit_sha": merge_res.merged_commit_sha,
             "target_branch": mission_end.target_branch},
            node_id=candidate.node_id,
        )
        return "", ""

    def _sync_workflow_pause_status_after_node_action(
        self, mission_id: str, *, expected_generation: int | None = None, allow_owner_recovery: bool = False,
    ) -> str:
        """Recompute the running state without overwriting terminal or superseded runs."""
        mission = self.store.get_mission(mission_id)
        if mission is None:
            raise MissionError("MISSION_NOT_FOUND", f"Mission `{mission_id}` not found.")
        generation = mission.owner_generation if expected_generation is None else expected_generation
        pause_reason = self._pause_reason_for_active_nodes(mission_id)
        latest = self.store.list_latest_workflow_node_runs(mission_id)
        if pause_reason:
            status = "paused_for_human"
        elif any(nr.status in ("pending", "ready", "running") for nr in latest):
            status = "running"
        elif any(nr.status == "failed" for nr in latest):
            status, pause_reason = "failed", "WORKFLOW_NODE_FAILED"
        else:
            status = "completed"
            wf_run = self.store.get_workflow_run(mission_id)
            frozen = json.loads(wf_run.snapshot_json) if wf_run is not None else {}
            signed = bool(frozen.get("project_policy_id") and frozen.get("project_policy_auto_merge_local") is True
                          and frozen["workflow"].get("delivery_mode") not in ("confirm", "candidate", "competition"))
            automatic = not frozen.get("project_policy_id") and self._auto_delivery_enabled(frozen)
            if signed or automatic:
                graph = parse_and_validate_workflow_graph(frozen["workflow"])
                write_nodes = {n.node_id for n in graph.nodes if n.kind == "execute" and n.execution_mode == "modify_code"}
                if write_nodes:
                    by_id = {nr.node_id: nr for nr in latest}
                    if not all(n.node_id in by_id and by_id[n.node_id].status == "completed" for n in graph.nodes):
                        status, pause_reason = "paused_for_human", "WORKFLOW_INCOMPLETE_NODES_REMAINING"
                    else:
                        delivery = self._delivery_candidate(mission_id, graph, write_nodes, by_id)
                        if signed:
                            pause_reason = (
                                self._signed_delivery_pause_reason(delivery) if delivery is not None
                                else "POLICY_AUTO_MERGE_NO_UNIQUE_DELIVERABLE"
                            )
                            if pause_reason:
                                status = "paused_for_human"
                        elif delivery is not None and delivery.status == "ready_to_merge":
                            # The final checkpoint has been accepted. Let the worker resume just
                            # the delivery step instead of marking unmerged code as completed.
                            status = "running"

        changed = self.store.update_workflow_run_status(
            mission_id, status, pause_reason=pause_reason, only_if_non_terminal=True,
            expected_generation=generation, allow_owner_recovery=allow_owner_recovery,
        )
        if changed:
            return status
        current = self.store.get_workflow_run(mission_id)
        refreshed = self.store.get_mission(mission_id)
        if refreshed is not None and refreshed.owner_generation != generation:
            raise MissionError("STALE_MISSION_GENERATION", "任务已由另一进程接管。")
        if current is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        return current.status

    def _reconcile_interrupted_write_node_locked(
        self,
        mission: MissionRecord,
        wf_run: WorkflowRunRecord,
        node_spec: WorkflowNodeSpec,
        node_run: WorkflowNodeRunRecord,
        *, expected_generation: int | None = None,
    ) -> str:
        """Inspect a crashed `running` write node and pause cleanly without overwriting worktree edits."""
        probe = _probe_write_worktree_state(self.store, node_run)
        if probe["probe_state"] == "already_registered":
            cand = self.store.get_workflow_candidate(str(probe["candidate_id"]))
            if cand is not None:
                if is_candidate_protected_paths_authorized(cand):
                    self.store.update_workflow_node_run(
                        mission.mission_id,
                        node_run.node_id,
                        attempt_no=node_run.attempt_no, expected_generation=expected_generation,
                        only_if_statuses=("running",),
                        status="ready",
                        candidate_id=cand.candidate_id,
                        candidate_head_sha=cand.candidate_head_sha,
                        ended_at=node_run.ended_at or utc_now_iso(),
                    )
                    return "ready"
                self.store.update_workflow_node_run(
                    mission.mission_id,
                    node_run.node_id,
                    attempt_no=node_run.attempt_no, expected_generation=expected_generation,
                    status="awaiting_approval",
                    candidate_id=cand.candidate_id,
                    candidate_head_sha=cand.candidate_head_sha,
                    error_code="PROTECTED_PATH_APPROVAL_REQUIRED",
                    error_message="该候选修改了受保护路径，需人工确认后继续。",
                    ended_at=node_run.ended_at or utc_now_iso(),
                )
                return "awaiting_approval"

        self.store.update_workflow_node_run(
            mission.mission_id,
            node_run.node_id,
            attempt_no=node_run.attempt_no, expected_generation=expected_generation,
            status="paused_unknown",
            error_code="WRITE_NODE_OUTCOME_UNKNOWN",
            error_message=f"写入节点在中断前的状态未知（{probe['probe_state']}），请选择采纳提交、补交、干净重试或中止。",
            conflict_info_json={**self._retry_progress(node_run, keep_candidate=True), **probe},
            ended_at=utc_now_iso(),
        )
        self._emit_event(
            mission.mission_id,
            "workflow_node_paused_unknown",
            {"title": node_spec.title, **probe},
            node_id=node_run.node_id,
        )
        return "paused_unknown"

    def recover_workflow_run(
        self,
        mission_id: str,
        *,
        new_supervisor_pid: int | None = None,
        new_supervisor_create_time_ns: int | None = None,
        new_worker_pid: int | None = None,
        new_worker_create_time_ns: int | None = None,
        force_confirm_tree_clean: bool = False,
    ) -> dict[str, Any]:
        """Recover a DAG workflow after worker exit: verify owner process tree, reconcile merges & interrupted nodes."""
        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")

        has_inflight_merge = any(
            a.status in ("executing_git", "ref_landed")
            for a in self.store.list_workflow_merge_authorizations(mission_id)
        )
        was_terminal = wf_run.status in ("completed", "cancelled", "failed")
        if was_terminal and not has_inflight_merge:
            return {
                "recovered": False,
                "reason": "ALREADY_TERMINAL",
                "status": wf_run.status,
                "mission": asdict(mission),
            }

        eff_worker_pid = new_worker_pid if new_worker_pid is not None else os.getpid()
        eff_worker_ctime = (
            new_worker_create_time_ns
            if new_worker_create_time_ns is not None
            else get_process_create_time_ns(os.getpid())
        )
        same_owner = _matches_same_live_owner(
            mission,
            current_supervisor_pid=new_supervisor_pid,
            current_supervisor_create_time_ns=new_supervisor_create_time_ns,
            current_worker_pid=eff_worker_pid,
            current_worker_create_time_ns=eff_worker_ctime,
        )
        if not same_owner and (mission.supervisor_pid is not None or mission.worker_pid is not None) and not mission.job_tree_cleaned:
            sup_state = probe_process_identity(mission.supervisor_pid, mission.supervisor_create_time_ns)
            wrk_state = (
                probe_process_identity(mission.worker_pid, mission.worker_create_time_ns)
                if mission.worker_pid is not None
                else "dead"
            )
            if sup_state == "alive" or wrk_state == "alive":
                self.store.update_workflow_run_status(
                    mission_id, "paused_for_human", pause_reason="OWNER_TREE_EXIT_UNPROVEN"
                )
                self._emit_event(
                    mission_id,
                    "recovery_blocked",
                    {
                        "reason": "OWNER_TREE_STILL_ALIVE",
                        "prior_supervisor_pid": mission.supervisor_pid,
                        "prior_supervisor_state": sup_state,
                        "prior_worker_state": wrk_state,
                    },
                )
                return {
                    "recovered": False,
                    "reason": "OWNER_TREE_STILL_ALIVE",
                    "mission": asdict(self.store.get_mission(mission_id) or mission),
                }
            if not force_confirm_tree_clean:
                self.store.update_workflow_run_status(
                    mission_id, "paused_for_human", pause_reason="OWNER_TREE_EXIT_UNPROVEN"
                )
                self._emit_event(
                    mission_id,
                    "recovery_blocked",
                    {
                        "reason": "OWNER_TREE_EXIT_UNPROVEN",
                        "prior_supervisor_pid": mission.supervisor_pid,
                        "prior_supervisor_state": sup_state,
                        "prior_worker_state": wrk_state,
                    },
                )
                return {
                    "recovered": False,
                    "reason": "OWNER_TREE_EXIT_UNPROVEN",
                    "mission": asdict(self.store.get_mission(mission_id) or mission),
                }
            if mission.pause_reason != "OWNER_TREE_EXIT_UNPROVEN":
                raise MissionError(
                    "INVALID_FORCE_TAKEOVER_STATE",
                    f"Force takeover only allowed when paused with `OWNER_TREE_EXIT_UNPROVEN` (current `{mission.pause_reason}`).",
                )

        try:
            new_gen = self.store.advance_mission_generation(
                mission_id,
                expected_generation=mission.owner_generation,
                supervisor_pid=new_supervisor_pid,
                supervisor_create_time_ns=new_supervisor_create_time_ns,
                worker_pid=new_worker_pid if new_worker_pid is not None else os.getpid(),
                worker_create_time_ns=(
                    new_worker_create_time_ns
                    if new_worker_create_time_ns is not None
                    else get_process_create_time_ns(os.getpid())
                ),
                reset_job_tree_cleaned=True,
            )
        except ConcurrentRunError as exc:
            raise MissionError("STALE_MISSION_GENERATION", str(exc)) from exc

        budget_reconcile = self.budget_manager.reconcile_crash_reservations(
            mission_id, active_generation=new_gen
        )
        reconcile_info = self.merge_service.reconcile_crash_state(mission_id)
        frozen_obj = json.loads(wf_run.snapshot_json)
        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        node_by_id = {n.node_id: n for n in graph.nodes}

        refreshed_mission = self.store.get_mission(mission_id) or mission
        refreshed_wf = self.store.get_workflow_run(mission_id) or wf_run
        paused_unknown_nodes: list[str] = []

        if not was_terminal:
            for nr in self.store.list_latest_workflow_node_runs(mission_id):
                if nr.status == "awaiting_approval" and nr.candidate_id:
                    candidate = self.store.get_workflow_candidate(nr.candidate_id)
                    if candidate is not None and is_candidate_protected_paths_authorized(candidate):
                        self.store.update_workflow_node_run(
                            mission_id, nr.node_id, attempt_no=nr.attempt_no,
                            only_if_statuses=("awaiting_approval",), status="ready", error_code=None, error_message=None,
                        )
                if nr.status != "running":
                    continue
                spec = node_by_id.get(nr.node_id)
                if spec is not None and spec.kind == "execute" and spec.execution_mode == "modify_code" and nr.worktree_path:
                    res_state = self._reconcile_interrupted_write_node_locked(refreshed_mission, refreshed_wf, spec, nr)
                    if res_state == "paused_unknown":
                        paused_unknown_nodes.append(nr.node_id)
                elif spec is not None and spec.kind == "execute" and spec.execution_mode == "modify_code":
                    self.store.update_workflow_node_run(
                        mission_id,
                        nr.node_id,
                        attempt_no=nr.attempt_no,
                        only_if_statuses=("running",),
                        status="paused_unknown",
                        error_code="WRITE_NODE_OUTCOME_UNKNOWN",
                        error_message="写入节点在中断前状态未知，请选择清理并重跑或中止。",
                        conflict_info_json=self._missing_worktree_info(nr),
                        ended_at=utc_now_iso(),
                    )
                    paused_unknown_nodes.append(nr.node_id)
                else:
                    # Read-only node: reset to `ready` so completed ancestors are never re-run
                    self.store.update_workflow_node_run(
                        mission_id,
                        nr.node_id,
                        attempt_no=nr.attempt_no,
                        only_if_statuses=("running",),
                        status="ready",
                        started_at=None,
                    )

        if reconcile_info.get("outcome") in ("OUTCOME_UNKNOWN",) or (
            reconcile_info.get("worktree_sync_status") == "needs_human_sync"
        ):
            final_status = "paused_for_human"
        elif was_terminal:
            final_status = wf_run.status
        else:
            final_status = self._sync_workflow_pause_status_after_node_action(
                mission_id, expected_generation=new_gen, allow_owner_recovery=True,
            )

        self._emit_event(
            mission_id,
            "workflow_recovered",
            {
                "same_owner": same_owner,
                "owner_generation": new_gen,
                "status": final_status,
                "paused_unknown_nodes": paused_unknown_nodes,
                "merge_reconcile": reconcile_info,
                "budget_reconcile": budget_reconcile,
            },
        )
        self._notify_state_changed(mission_id)
        return {
            "recovered": True,
            "same_owner": same_owner,
            "owner_generation": new_gen,
            "status": final_status,
            "paused_unknown_nodes": paused_unknown_nodes,
            "merge_reconcile": reconcile_info,
            "budget_reconcile": budget_reconcile,
            "mission": asdict(self.store.get_mission(mission_id) or refreshed_mission),
        }

    def recover_write_node(
        self,
        mission_id: str,
        node_id: str,
        *,
        action: str,
        expected_generation: int | None = None,
        expected_attempt_no: int | None = None,
        current_supervisor_pid: int | None = None,
        current_supervisor_create_time_ns: int | None = None,
        current_worker_pid: int | None = None,
        current_worker_create_time_ns: int | None = None,
    ) -> dict[str, Any]:
        """Resolve a `paused_unknown` write node after verifying live owner takeover, generation, and attempt_no."""
        valid_actions = ("adopt_committed_candidate", "commit_and_continue", "retry_clean", "abort")
        if action not in valid_actions:
            raise MissionError("INVALID_ARGS", f"Unsupported recovery action `{action}`.")

        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")

        eff_worker_pid = current_worker_pid if current_worker_pid is not None else os.getpid()
        eff_worker_ctime = (
            current_worker_create_time_ns
            if current_worker_create_time_ns is not None
            else get_process_create_time_ns(eff_worker_pid)
        )
        if not _matches_same_live_owner(
            mission,
            current_supervisor_pid=current_supervisor_pid,
            current_supervisor_create_time_ns=current_supervisor_create_time_ns,
            current_worker_pid=eff_worker_pid,
            current_worker_create_time_ns=eff_worker_ctime,
        ):
            sup_state = probe_process_identity(mission.supervisor_pid, mission.supervisor_create_time_ns)
            wrk_state = (
                probe_process_identity(mission.worker_pid, mission.worker_create_time_ns)
                if mission.worker_pid is not None
                else "dead"
            )
            if sup_state == "alive" or wrk_state == "alive":
                raise MissionError(
                    "OWNER_TREE_STILL_ALIVE",
                    "原任务所属 Worker/Supervisor 进程树仍在运行，严禁当前进程直接恢复或提交该工作树。",
                    details={
                        "prior_supervisor_pid": mission.supervisor_pid,
                        "prior_supervisor_state": sup_state,
                        "prior_worker_pid": mission.worker_pid,
                        "prior_worker_state": wrk_state,
                    },
                )
            raise MissionError(
                "OWNER_TAKEOVER_REQUIRED",
                "当前 Worker 尚未完成该任务的接管恢复；请先通过「继续运行 / 强接管恢复」确认原进程树退出并推进代次，再恢复写入节点。",
                details={
                    "prior_supervisor_pid": mission.supervisor_pid,
                    "prior_supervisor_state": sup_state,
                    "prior_worker_pid": mission.worker_pid,
                    "prior_worker_state": wrk_state,
                },
            )

        if expected_generation is not None and mission.owner_generation != expected_generation:
            raise MissionError(
                "STALE_MISSION_GENERATION",
                f"Expected mission owner_generation {expected_generation}, current is {mission.owner_generation}.",
            )

        frozen_obj = json.loads(wf_run.snapshot_json)
        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        node_by_id = {n.node_id: n for n in graph.nodes}
        spec = node_by_id.get(node_id)
        if spec is None:
            raise MissionError("WORKFLOW_NODE_NOT_FOUND", f"Node `{node_id}` not found in workflow.")

        latest_map = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
        node_run = latest_map.get(node_id)
        if node_run is None or node_run.status != "paused_unknown":
            raise MissionError(
                "INVALID_NODE_RECOVERY_STATE",
                f"Node `{node_id}` is `{node_run.status if node_run else 'missing'}`, expected `paused_unknown`.",
            )
        if expected_attempt_no is not None and node_run.attempt_no != expected_attempt_no:
            raise MissionError(
                "STALE_NODE_ATTEMPT",
                f"Expected node `{node_id}` attempt_no {expected_attempt_no}, current is {node_run.attempt_no}.",
            )

        repo_root = Path(mission.repo_root).resolve()
        wt_root = self._worktree_root_for(repo_root)

        if action in ("adopt_committed_candidate", "commit_and_continue"):
            if not node_run.worktree_path or not Path(node_run.worktree_path).exists():
                raise MissionError("WORKTREE_MISSING", "Worktree directory is missing; use `retry_clean` or `abort`.")
            wt_path = Path(node_run.worktree_path).resolve()
            wt_lock_ctx = self._node_lock_context(f"rec_{node_id}")
            if action == "commit_and_continue":
                head_sha = self.workspace_manager.commit_candidate_changes(
                    wt_path,
                    message=f"Nice workflow {mission_id} recovered commit for {node_id}",
                    expected_repo_root=repo_root,
                    managed_worktree_root=wt_root,
                    lock_context=wt_lock_ctx,
                )
            else:
                snap = capture_git_snapshot(wt_path)
                if not snap.is_clean or not snap.head_sha:
                    raise MissionError("WORKTREE_DIRTY", "Worktree has uncommitted changes; use `commit_and_continue`.")
                if node_run.worktree_start_commit_sha and snap.head_sha == node_run.worktree_start_commit_sha:
                    raise MissionError("NO_COMMITTED_CANDIDATE", "Worktree HEAD equals start commit; nothing to adopt.")
                head_sha = snap.head_sha

            try:
                sources = json.loads(node_run.input_sources_json or "[]")
            except Exception:
                sources = []
            plan_sha, declared_protected, plan_outputs = _extract_plan_context_from_sources(sources)
            try:
                parent_cids = json.loads(node_run.parent_candidate_ids_json or "[]")
            except Exception:
                parent_cids = []

            contributing: list[str] = []
            for pcid in parent_cids:
                pc = self.store.get_workflow_candidate(pcid)
                if pc is not None:
                    try:
                        for p in json.loads(pc.contributing_providers_json or "[]"):
                            if p and p not in contributing:
                                contributing.append(str(p))
                    except Exception:
                        pass

            cand, analysis = register_committed_candidate(
                self.store,
                mission,
                wf_run,
                node=spec,
                attempt_no=node_run.attempt_no,
                worktree_path=wt_path,
                candidate_branch=node_run.candidate_branch or "",
                target_base_commit_sha=node_run.target_base_commit_sha or mission.base_commit_sha,
                worktree_start_commit_sha=node_run.worktree_start_commit_sha or mission.base_commit_sha,
                candidate_head_sha=head_sha,
                parent_candidate_ids=parent_cids,
                contributing_providers=contributing,
                plan_output_sha256=plan_sha,
                plan_outputs=plan_outputs,
                declared_protected_paths=declared_protected,
            )
            summary_txt = f"[{spec.title}] 已恢复并采纳候选提交 {head_sha[:12]}（修改 {len(analysis.files_changed)} 个文件）"
            out_json = {
                "summary": summary_txt,
                "candidate_id": cand.candidate_id,
                "candidate_head_sha": cand.candidate_head_sha,
                "target_base_commit_sha": cand.target_base_commit_sha,
                "files_changed": list(analysis.files_changed),
                "protected_paths_touched": list(analysis.all_protected_touched),
                "recovered_action": action,
            }
            if not is_candidate_protected_paths_authorized(cand):
                changed_n = self.store.update_workflow_node_run(
                    mission_id,
                    node_id,
                    attempt_no=node_run.attempt_no,
                    only_if_statuses=("paused_unknown",),
                    status="awaiting_approval",
                    candidate_id=cand.candidate_id,
                    candidate_head_sha=cand.candidate_head_sha,
                    output_text=summary_txt,
                    output_json=out_json,
                    error_code="PROTECTED_PATH_APPROVAL_REQUIRED",
                    error_message="采纳的提交触及受保护路径，需人工确认后继续。",
                    conflict_info_json=self._retry_progress(node_run),
                    ended_at=utc_now_iso(),
                )
                if changed_n == 0:
                    raise MissionError("INVALID_NODE_RECOVERY_STATE", f"Node `{node_id}` state changed concurrently.")
                self._emit_event(
                    mission_id,
                    "workflow_protected_path_approval_required",
                    {
                        "candidate_id": cand.candidate_id,
                        "candidate_head_sha": cand.candidate_head_sha,
                        "target_base_commit_sha": cand.target_base_commit_sha,
                        "protected_paths": list(analysis.all_protected_touched),
                    },
                    node_id=node_id,
                )
                next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
                self._notify_state_changed(mission_id)
                return {"action": action, "node_status": "awaiting_approval", "candidate_id": cand.candidate_id, "workflow_status": next_run_status}

            changed_n = self.store.update_workflow_node_run(
                mission_id,
                node_id,
                attempt_no=node_run.attempt_no,
                only_if_statuses=("paused_unknown",),
                status="ready",
                candidate_id=cand.candidate_id,
                candidate_head_sha=cand.candidate_head_sha,
                output_text=summary_txt,
                output_json=out_json,
                error_code=None,
                error_message=None,
                conflict_info_json=self._retry_progress(node_run),
                ended_at=utc_now_iso(),
            )
            if changed_n == 0:
                raise MissionError("INVALID_NODE_RECOVERY_STATE", f"Node `{node_id}` state changed concurrently.")
            self._emit_event(
                mission_id,
                "workflow_candidate_created",
                {"candidate_id": cand.candidate_id, "candidate_head_sha": cand.candidate_head_sha, "recovered": True},
                node_id=node_id,
            )
            next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
            self._notify_state_changed(mission_id)
            return {"action": action, "node_status": "ready", "candidate_id": cand.candidate_id, "workflow_status": next_run_status}

        if action == "retry_clean":
            next_attempt = self._retry_paused_write(mission, spec, node_run)
            if node_run.worktree_path and Path(node_run.worktree_path).exists():
                try:
                    self.workspace_manager.safe_remove_worktree(
                        repo_root,
                        Path(node_run.worktree_path),
                        task_status=TaskStatus.CANCELLED,
                        force=True,
                        lock_context=self.lock_context,
                    )
                except Exception:
                    pass
            self._emit_event(
                mission_id,
                "workflow_node_ready",
                {"title": spec.title, "kind": spec.kind, "attempt_no": next_attempt.attempt_no},
                node_id=node_id,
            )
            next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
            self._notify_state_changed(mission_id)
            return {"action": action, "node_status": "ready", "attempt_no": next_attempt.attempt_no, "workflow_status": next_run_status}

        # action == "abort"
        if node_run.worktree_path and Path(node_run.worktree_path).exists():
            try:
                self.workspace_manager.safe_remove_worktree(
                    repo_root,
                    Path(node_run.worktree_path),
                    task_status=TaskStatus.CANCELLED,
                    force=True,
                    lock_context=self.lock_context,
                )
            except Exception:
                pass
        changed_n = self.store.update_workflow_node_run(
            mission_id,
            node_id,
            attempt_no=node_run.attempt_no,
            only_if_statuses=("paused_unknown",),
            status="failed",
            error_code="ABORTED_BY_USER",
            error_message="用户中止恢复该写入节点",
            ended_at=utc_now_iso(),
        )
        if changed_n == 0:
            raise MissionError("INVALID_NODE_RECOVERY_STATE", f"Node `{node_id}` state changed concurrently.")
        blocked_msg = f"上游节点「{spec.title}」被中止"
        for downstream_id in compute_downstream_nodes(graph, node_id):
            d_run = latest_map.get(downstream_id)
            if d_run is not None and d_run.status in ("pending", "ready"):
                self.store.update_workflow_node_run(
                    mission_id,
                    downstream_id,
                    attempt_no=d_run.attempt_no,
                    only_if_statuses=("pending", "ready"),
                    status="blocked",
                    error_code="UPSTREAM_FAILED",
                    error_message=blocked_msg,
                    ended_at=utc_now_iso(),
                )
        next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
        self._notify_state_changed(mission_id)
        return {"action": action, "node_status": "failed", "workflow_status": next_run_status}

    def resolve_write_conflict(
        self,
        mission_id: str,
        node_id: str,
        *,
        action: str,
        candidate_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a C3 `paused_conflict` integration node via `pick_candidate` or `abort_node`."""
        if action not in ("pick_candidate", "abort_node"):
            raise MissionError("INVALID_ARGS", f"Unsupported conflict resolution action `{action}`.")
        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")

        frozen_obj = json.loads(wf_run.snapshot_json)
        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        node_by_id = {n.node_id: n for n in graph.nodes}
        spec = node_by_id.get(node_id)
        if spec is None:
            raise MissionError("WORKFLOW_NODE_NOT_FOUND", f"Node `{node_id}` not found.")

        latest_map = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
        node_run = latest_map.get(node_id)
        if node_run is None or node_run.status != "paused_conflict":
            raise MissionError(
                "INVALID_NODE_CONFLICT_STATE",
                f"Node `{node_id}` is `{node_run.status if node_run else 'missing'}`, expected `paused_conflict`.",
            )

        if action == "pick_candidate":
            try:
                allowed_cids = json.loads(node_run.parent_candidate_ids_json or "[]")
            except Exception:
                allowed_cids = []
            if not candidate_id or candidate_id not in allowed_cids:
                raise MissionError(
                    "INVALID_CONFLICT_CANDIDATE",
                    f"Candidate `{candidate_id}` is not one of the conflicting upstream candidates {allowed_cids}.",
                )
            picked = self.store.get_workflow_candidate(candidate_id)
            if picked is None or picked.mission_id != mission_id:
                raise MissionError("CANDIDATE_NOT_FOUND", f"Candidate `{candidate_id}` not found.")

            next_attempt = self._retry_paused_write(mission, spec, node_run, candidate_id=candidate_id)
            self._emit_event(
                mission_id,
                "workflow_conflict_resolved",
                {"action": "pick_candidate", "candidate_id": candidate_id, "attempt_no": next_attempt.attempt_no},
                node_id=node_id,
            )
            next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
            self._notify_state_changed(mission_id)
            return {
                "action": "pick_candidate",
                "candidate_id": candidate_id,
                "attempt_no": next_attempt.attempt_no,
                "workflow_status": next_run_status,
            }

        # action == "abort_node" -> keep original candidates untouched, mark downstream blocked
        self.store.update_workflow_node_run(
            mission_id,
            node_id,
            attempt_no=node_run.attempt_no,
            status="failed",
            error_code="CONFLICT_ABORTED_BY_USER",
            error_message="并行合并冲突后已中止下游节点，原候选已保留",
            ended_at=utc_now_iso(),
        )
        blocked_msg = f"上游节点「{spec.title}」因合并冲突中止"
        for downstream_id in compute_downstream_nodes(graph, node_id):
            d_run = latest_map.get(downstream_id)
            if d_run is not None and d_run.status in ("pending", "ready"):
                self.store.update_workflow_node_run(
                    mission_id,
                    downstream_id,
                    attempt_no=d_run.attempt_no,
                    only_if_statuses=("pending", "ready"),
                    status="blocked",
                    error_code="UPSTREAM_FAILED",
                    error_message=blocked_msg,
                    ended_at=utc_now_iso(),
                )
        self._emit_event(
            mission_id,
            "workflow_conflict_resolved",
            {"action": "abort_node"},
            node_id=node_id,
        )
        next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id)
        self._notify_state_changed(mission_id)
        return {"action": "abort_node", "workflow_status": next_run_status}

    def _retry_paused_write(
        self, mission: MissionRecord, spec: WorkflowNodeSpec, previous: WorkflowNodeRunRecord,
        *, candidate_id: str | None = None, manual_feedback: str | None = None,
    ) -> WorkflowNodeRunRecord:
        progress = self._retry_progress(previous, keep_candidate=True)
        if candidate_id:
            progress["picked_candidate_id"] = candidate_id
        base = progress.get("picked_candidate_id")
        inputs = previous.input_sources_json
        if manual_feedback is not None:
            sources = json.loads(inputs or "[]")
            sources.append({"source_node_id": spec.node_id, "title": "再修一次", "kind": "gate_failure",
                            "summary": manual_feedback[:400], "output_text": "请修复测试失败。\n" + manual_feedback,
                            "dispatch_kind": "manual", "dispatch_attempt": previous.attempt_no + 1})
            inputs = json.dumps(sources, ensure_ascii=False)
        retry = WorkflowNodeRunRecord(
            id=f"wnr_{uuid.uuid4().hex[:12]}", mission_id=mission.mission_id, node_id=spec.node_id,
            kind=spec.kind, title=spec.title, attempt_no=previous.attempt_no + 1, status="ready",
            provider=spec.model.provider, native_model=spec.model.native_model,
            reasoning_level=spec.model.reasoning_level, input_sources_json=inputs,
            parent_candidate_ids_json=json.dumps([base] if base else []),
            conflict_info_json=json.dumps(progress),
        )
        changed = self.store.update_workflow_node_run(
            mission.mission_id, spec.node_id, attempt_no=previous.attempt_no,
            expected_generation=mission.owner_generation, only_if_statuses=(previous.status,),
            status="failed", ended_at=previous.ended_at or utc_now_iso(), retry_node=retry,
            error_code="RESOLVED_BY_PICK_CANDIDATE" if candidate_id else "REPLACED_BY_RETRY",
            error_message=f"已选择候选 {candidate_id} 作为唯一起点继续执行" if candidate_id else "已发起干净重试",
        )
        if not changed:
            code = "INVALID_NODE_CONFLICT_STATE" if candidate_id else "INVALID_NODE_RECOVERY_STATE"
            raise MissionError(code, f"Node `{spec.node_id}` state changed concurrently.")
        return retry

    @staticmethod
    def _retry_progress(previous: WorkflowNodeRunRecord | None, *, keep_candidate: bool = False) -> dict[str, Any]:
        """Keep the test budget across retries, and the selected base when resuming the same work."""
        if previous is None:
            return {}
        try:
            info = json.loads(previous.conflict_info_json or "{}")
        except (TypeError, ValueError):
            return {}
        if not isinstance(info, dict):
            return {}
        if info.get("l2_failure_category") == "auto_gate_no_tests":
            info.setdefault("tests_requested", True)
        keys = ["tests_requested", "l2_self_heal_round"]
        if keep_candidate:
            keys.append("picked_candidate_id")
        return {key: info[key] for key in keys if key in info}

    def _missing_worktree_info(self, previous: WorkflowNodeRunRecord) -> dict[str, Any]:
        return {
            **self._retry_progress(previous, keep_candidate=True),
            "probe_state": "worktree_missing",
            "available_actions": ["retry_clean", "abort"],
        }

    @staticmethod
    def _build_rework_sources(
        base_sources: list[dict[str, Any]],
        *,
        previous_target: WorkflowNodeRunRecord,
        review_node: WorkflowNodeSpec,
        review_attempt_no: int,
        review_output_text: str,
        rework_round: int,
        human_comment: str = "",
    ) -> list[dict[str, Any]]:
        preserved = [dict(s) for s in base_sources if s.get("kind") != "previous_attempt"]
        preserved.append({
            "source_node_id": previous_target.node_id,
            "title": f"{previous_target.title}（上一版）",
            "kind": "previous_attempt",
            "output_text": previous_target.output_text,
        })
        body = (review_output_text or "").strip()
        if human_comment.strip():
            body = f"{body}\n\n[人工补充意见]\n{human_comment.strip()}".strip()
        preserved.append(
            {
                "source_node_id": review_node.node_id,
                "title": f"{review_node.title}（第 {review_attempt_no} 轮打回意见）",
                "kind": "review_feedback",
                "review_verdict": "changes_requested",
                "rework_round": int(rework_round),
                "summary": _summarize_output_text(body),
                "output_text": scrub_secret_text(body, max_len=32_000),
            }
        )
        return preserved

    @staticmethod
    def _has_started_parallel_siblings(
        target_node_id: str,
        review_node_id: str,
        *,
        children_by_id: dict[str, list[str]],
        node_states: dict[str, str],
    ) -> bool:
        for sib_id in children_by_id.get(target_node_id, ()):
            if sib_id == review_node_id:
                continue
            if node_states.get(sib_id, "pending") != "pending":
                return True
        return False

    def _policy_block_reason(
        self, frozen: dict[str, Any], mission: MissionRecord, workflow: WorkflowRunRecord, *, needs_call: bool,
    ) -> str:
        """The binding is frozen. Revocations, expiry and remaining calls are live."""
        policy_id = frozen.get("project_policy_id")
        if not policy_id:
            return ""
        policy = self.store.get_project_policy(str(policy_id))
        valid, reason = is_policy_currently_valid(
            policy,
            expected_repo_common_dir_sha256=compute_repo_common_dir_sha256(mission.repo_common_dir, is_common_dir=True),
            expected_target_branch=mission.target_branch,
            expected_policy_version_sha256=str(frozen.get("project_policy_version_sha256") or ""),
            expected_gate_commands_sha256=workflow.gate_commands_sha256,
        )
        if not valid or policy is None:
            return reason or "POLICY_INVALIDATED"
        if needs_call and self.store.get_project_calls_used(mission.mission_id) >= int(policy.max_calls_per_mission):
            return "POLICY_CALL_BUDGET_EXHAUSTED"
        return ""

    def gate_retry_checkpoint(
        self, workflow: WorkflowRunRecord, candidate: WorkflowCandidateRecord,
    ) -> WorkflowNodeRunRecord | None:
        """Only resume a test-related pause on the exact candidate being retried."""
        if workflow.status != "paused_for_human" or candidate.status != "active":
            return None
        frozen = json.loads(workflow.snapshot_json)
        if frozen.get("auto_delivery") is not True or frozen.get("project_policy_id"):
            return None
        waiting = [
            n for n in self.store.list_latest_workflow_node_runs(workflow.mission_id)
            if n.status == "awaiting_human" and n.candidate_id == candidate.candidate_id
            and n.candidate_head_sha == candidate.candidate_head_sha
        ]
        if len(waiting) != 1:
            return None
        node = waiting[0]
        graph = parse_and_validate_workflow_graph(frozen["workflow"])
        spec = next((n for n in graph.nodes if n.node_id == node.node_id), None)
        if spec is None:
            return None
        if spec.kind == "review" and spec.review_target == "candidate_diff":
            return node if node.error_code in ("GATES_NOT_CONFIGURED", "L2_GATE_EVIDENCE_INVALID") else None
        if (spec.kind == "execute" and not spec.pause_after_complete
                and node.node_id == candidate.node_id and node.attempt_no == candidate.attempt_no
                and node.error_code in ("QUALITY_GATE_INFRA_FAILURE", "QUALITY_GATE_CODE_FAILURE",
                                        "AUTO_GATE_ENV_UNSUPPORTED", "AUTO_GATE_NO_TESTS_FOUND", "L2_SELF_HEAL_EXHAUSTED")):
            return node
        return None

    def confirm_node_checkpoint(
        self,
        mission_id: str,
        node_id: str,
        *,
        action: str = "continue",
        comment: str = "",
        expected_generation: int,
        expected_attempt_no: int,
    ) -> dict[str, Any]:
        """Resolve an `awaiting_human` node checkpoint (`continue`, `rework`, or `abort`)."""
        if action not in ("continue", "rework", "abort"):
            raise MissionError("INVALID_CHECKPOINT_ACTION", f"Unsupported checkpoint action `{action}`.")
        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        if expected_generation != mission.owner_generation:
            raise MissionError("STALE_MISSION_GENERATION", "Stale mission owner_generation.")
        if wf_run.status in ("completed", "cancelled", "failed"):
            raise MissionError("WORKFLOW_ALREADY_TERMINAL", f"Workflow `{mission_id}` is already `{wf_run.status}`.")
        if mission.pause_reason == "OWNER_TREE_EXIT_UNPROVEN":
            raise MissionError(
                "OWNER_TREE_EXIT_UNPROVEN",
                "上一次进程退出尚未确认，请先执行恢复或强制接管后再继续确认。",
            )

        frozen_obj = json.loads(wf_run.snapshot_json)
        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        node_by_id = {n.node_id: n for n in graph.nodes}
        spec = node_by_id.get(node_id)
        if spec is None:
            raise MissionError("WORKFLOW_NODE_NOT_FOUND", f"Node `{node_id}` not found.")

        latest_map = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
        cur_nr = latest_map.get(node_id)
        if cur_nr is None or cur_nr.status != "awaiting_human":
            raise MissionError(
                "NODE_NOT_AWAITING_HUMAN",
                f"Node `{node_id}` is not awaiting human confirmation (current `{cur_nr.status if cur_nr else 'missing'}`).",
            )

        if cur_nr.attempt_no != expected_attempt_no:
            raise MissionError("STALE_NODE_ATTEMPT", f"Checkpoint attempt changed to {cur_nr.attempt_no}.")

        if cur_nr.error_code == PAUSE_REASON_QUOTA_EXHAUSTED and action == "continue":
            raise MissionError(
                "QUOTA_RESUME_ACTION_REQUIRED",
                "因配额/预算暂停的节点不可通过通用 `continue` 标为完成，请使用专用配额恢复动作重新检查额度并运行。",
            )

        if action == "abort":
            status, _ = self.store.cancel_workflow_run_if_active(
                mission_id, checkpoint=(node_id, expected_attempt_no, expected_generation),
            )
            if status != "cancelled":
                raise MissionError("STALE_NODE_ATTEMPT", "Checkpoint changed before cancellation.")
            self.cancel(mission_id)
            self._emit_event(
                mission_id,
                "workflow_checkpoint_aborted",
                {"title": spec.title, "comment": scrub_secret_text(comment, max_len=1000)},
                node_id=node_id,
            )
            self._notify_state_changed(mission_id)
            return {"action": "abort", "node_id": node_id, "workflow_status": "cancelled", "should_resume": False}

        if action == "rework" and spec.kind == "execute" and cur_nr.error_code in (
            "L2_SELF_HEAL_EXHAUSTED", "QUALITY_GATE_CODE_FAILURE",
        ):
            candidate = self.store.get_workflow_candidate(cur_nr.candidate_id or "")
            if not candidate or candidate.mission_id != mission_id or candidate.candidate_head_sha != cur_nr.candidate_head_sha:
                raise MissionError("STALE_CANDIDATE", "候选已变化，请重新核对版本。")
            info = json.loads(cur_nr.output_json or "{}")
            feedback = str(info.get("l2_failure_summary") or cur_nr.error_message)
            if comment.strip():
                feedback += "\n[人工补充意见]\n" + scrub_secret_text(comment.strip(), max_len=2000)
            retry = self._retry_paused_write(mission, spec, cur_nr, candidate_id=candidate.candidate_id,
                                             manual_feedback=feedback)
            woke = self._wake_active_loop(mission_id, node_id)
            status = self._sync_workflow_pause_status_after_node_action(mission_id, expected_generation=expected_generation)
            self._notify_state_changed(mission_id)
            return {"action": action, "node_id": node_id, "target_node_id": node_id, "next_attempt": retry.attempt_no,
                    "workflow_status": status, "should_resume": status == "running", "woke_active_loop": woke}

        if action == "rework":
            resolved_target_id = spec.rework_target_node_id
            rework_cand = (
                self.store.get_workflow_candidate(cur_nr.candidate_id)
                if cur_nr.candidate_id
                else None
            )
            if (
                not resolved_target_id
                and spec.kind == "review"
                and spec.review_target == "candidate_diff"
                and rework_cand is not None
                and rework_cand.node_id in node_by_id
                and node_by_id[rework_cand.node_id].kind == "execute"
                and node_by_id[rework_cand.node_id].execution_mode == "modify_code"
            ):
                resolved_target_id = rework_cand.node_id
            if spec.kind != "review" or not resolved_target_id:
                raise MissionError(
                    "REWORK_NOT_CONFIGURED",
                    f"节点「{spec.title}」未配置打回重做目标，无法触发重做。",
                )
            target_id = resolved_target_id
            target_spec = node_by_id[target_id]
            target_nr = latest_map.get(target_id)
            if target_nr is None:
                raise MissionError("WORKFLOW_NODE_NOT_FOUND", f"Rework target `{target_id}` not found.")
            children_by_id: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
            for e in graph.edges:
                children_by_id[e.source_node_id].append(e.target_node_id)
            state_map = {nid: nr.status for nid, nr in latest_map.items()}
            if self._has_started_parallel_siblings(
                target_id, node_id, children_by_id=children_by_id, node_states=state_map
            ):
                raise MissionError(
                    "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH",
                    f"目标节点「{target_spec.title}」存在已启动的并行下游分支，无法安全回环重做。",
                )
            try:
                base_sources = json.loads(target_nr.input_sources_json or "[]")
            except Exception:
                base_sources = []
            if not isinstance(base_sources, list):
                base_sources = []
            next_target_att = target_nr.attempt_no + 1
            next_rev_att = cur_nr.attempt_no + 1
            review_feedback_text = cur_nr.output_text
            if rework_cand is not None:
                cand_revs = self.store.list_workflow_candidate_reviews(rework_cand.candidate_id)
                if cand_revs:
                    latest_rcpt = self.store.get_review_receipt(cand_revs[-1].receipt_id)
                    if latest_rcpt is not None and latest_rcpt.verdict_raw:
                        review_feedback_text = latest_rcpt.verdict_raw
            rework_sources = self._build_rework_sources(
                base_sources,
                previous_target=target_nr,
                review_node=spec,
                review_attempt_no=cur_nr.attempt_no,
                review_output_text=review_feedback_text,
                rework_round=target_nr.attempt_no,
                human_comment=comment,
            )
            rework_sources[-1].update(dispatch_kind="manual", dispatch_attempt=next_target_att)
            target_conflict = self._retry_progress(target_nr)
            if rework_cand is not None and target_spec.kind == "execute" and target_spec.execution_mode == "modify_code":
                target_conflict["picked_candidate_id"] = rework_cand.candidate_id
            target_conflict_json = json.dumps(target_conflict, separators=(",", ":"), ensure_ascii=False)
            target_next = WorkflowNodeRunRecord(
                id=f"wnr_{uuid.uuid4().hex[:12]}",
                mission_id=mission_id,
                node_id=target_id,
                kind=target_spec.kind,
                title=target_spec.title,
                attempt_no=next_target_att,
                status="ready",
                provider=target_spec.model.provider,
                native_model=target_spec.model.native_model,
                reasoning_level=target_spec.model.reasoning_level,
                input_sources_json=json.dumps(rework_sources, separators=(",", ":"), ensure_ascii=False),
                conflict_info_json=target_conflict_json,
            )
            review_next = WorkflowNodeRunRecord(
                id=f"wnr_{uuid.uuid4().hex[:12]}",
                mission_id=mission_id,
                node_id=node_id,
                kind=spec.kind,
                title=spec.title,
                attempt_no=next_rev_att,
                status="pending",
                provider=spec.model.provider,
                native_model=spec.model.native_model,
                reasoning_level=spec.model.reasoning_level,
            )
            try:
                cur_out_json = json.loads(cur_nr.output_json or "{}")
            except Exception:
                cur_out_json = {}
            ok = self.store.complete_review_and_schedule_rework_atomic(
                mission_id,
                node_id,
                review_attempt_no=cur_nr.attempt_no,
                expected_statuses=("awaiting_human",),
                expected_generation=expected_generation,
                sibling_node_ids=(child for child in children_by_id[target_id] if child != node_id),
                review_verdict="changes_requested",
                output_text=cur_nr.output_text,
                output_json=cur_out_json if isinstance(cur_out_json, dict) else {},
                ended_at=cur_nr.ended_at or utc_now_iso(),
                target_next_run=target_next,
                review_next_run=review_next,
            )
            if not ok:
                raise MissionError("NODE_NOT_AWAITING_HUMAN", f"Node `{node_id}` checkpoint state changed concurrently.")
            self._emit_event(
                mission_id,
                "workflow_node_rework_triggered",
                {
                    "review_node_id": node_id,
                    "target_node_id": target_id,
                    "next_attempt": next_target_att,
                    "triggered_by": "human",
                    "comment": scrub_secret_text(comment, max_len=1000),
                },
                node_id=node_id,
            )
            woke_rework = self._wake_active_loop(mission_id, target_id)
            next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id, expected_generation=expected_generation)
            self._notify_state_changed(mission_id)
            return {
                "action": "rework",
                "node_id": node_id,
                "target_node_id": target_id,
                "next_attempt": next_target_att,
                "workflow_status": next_run_status,
                "should_resume": next_run_status == "running",
                "woke_active_loop": woke_rework,
            }

        candidate_review = spec.kind == "review" and spec.review_target == "candidate_diff"
        if cur_nr.error_code == "REVIEW_REASON_CONFLICT" or (
            cur_nr.error_code == "REVIEW_UNVERIFIED" and not candidate_review
        ):
            raise MissionError(cur_nr.error_code, "审阅依据不足，请先核实问题或重新审阅。")

        # A checked plan can only unlock writes after its formal review passed.
        if (spec.kind == "review" and spec.review_target == "plan"
                and cur_nr.review_verdict != "approved" and cur_nr.error_code != "REVIEW_TIMEOUT"):
            downstream = compute_downstream_nodes(graph, node_id)
            if any(node_by_id[n].execution_mode == "modify_code" for n in downstream):
                raise MissionError("PLAN_APPROVAL_REQUIRED", "方案尚未通过审阅，请打回重做或终止任务。")

        # A checkpoint can acknowledge a passed candidate review, never stand in for one.
        retry_review = (candidate_review and cur_nr.error_code in (
            "GATES_NOT_CONFIGURED", "L2_GATE_EVIDENCE_INVALID", "REVIEW_UNVERIFIED",
        )) or (spec.kind == "review" and cur_nr.error_code == "REVIEW_TIMEOUT")
        if candidate_review and cur_nr.review_verdict != "approved" and not retry_review:
            raise MissionError("CANDIDATE_REVIEW_NOT_APPROVED", "候选审阅尚未通过。请按暂停原因处理，不能将此节点手动确认为完成。")
        cur_out: dict[str, Any] = {}
        try:
            parsed_out = json.loads(cur_nr.output_json or "{}")
            if isinstance(parsed_out, dict):
                cur_out = parsed_out
        except Exception:
            cur_out = {}
        pending_l2 = spec.kind == "execute" and (
            cur_nr.error_code in (
                "QUALITY_GATE_INFRA_FAILURE",
                "QUALITY_GATE_CODE_FAILURE",
                "L2_SELF_HEAL_EXHAUSTED",
                "AUTO_GATE_ENV_UNSUPPORTED",
                "AUTO_GATE_NO_TESTS_FOUND",
            )
            or bool(cur_out.get("l2_failure_category"))
        )
        if (retry_review and candidate_review) or pending_l2:
            candidate = self.store.get_workflow_candidate(cur_nr.candidate_id or "")
            if (candidate is None or candidate.mission_id != mission_id
                    or candidate.candidate_head_sha != cur_nr.candidate_head_sha):
                raise MissionError("STALE_CANDIDATE", "核验候选已变化，请重新核对候选版本。")
            verify_candidate_l2_evidence(
                self.store, wf_run, candidate, require_sandboxed_gates=self.require_sandboxed_gates,
            )
            if retry_review and not is_workflow_run_policy_deliverable(wf_run):
                raise MissionError("WORKFLOW_NOT_DELIVERABLE", "冻结的路线不满足交付门槛，请配置完整门禁后新建任务。")
            reason = self._policy_block_reason(frozen_obj, mission, wf_run, needs_call=False)
            if reason:
                raise MissionError(reason, "项目授权已不适用于本次核验，请检查当前门禁和授权。")
        updated = self.store.update_workflow_node_run(
            mission_id,
            node_id,
            attempt_no=cur_nr.attempt_no,
            only_if_statuses=("awaiting_human",),
            checkpoint_generation=expected_generation,
            status="ready" if retry_review else "completed",
            error_code=None,
            error_message=None,
        )
        if updated == 0:
            raise MissionError("NODE_NOT_AWAITING_HUMAN", f"Node `{node_id}` checkpoint state changed concurrently.")
        self._emit_event(
            mission_id,
            "workflow_candidate_review_requeued" if retry_review else "workflow_checkpoint_confirmed",
            {
                "title": spec.title,
                "attempt_no": cur_nr.attempt_no,
                "comment": scrub_secret_text(comment, max_len=1000),
            },
            node_id=node_id,
        )
        woke_cont = self._wake_active_loop(mission_id, node_id)
        next_run_status = self._sync_workflow_pause_status_after_node_action(mission_id, expected_generation=expected_generation)
        self._notify_state_changed(mission_id)
        return {
            "action": "continue",
            "node_id": node_id,
            "workflow_status": next_run_status,
            "should_resume": next_run_status == "running",
            "woke_active_loop": woke_cont,
        }

    def add_requirement(self, mid: str, node_id: str, generation: int, request: str) -> int:
        request = request_text(request)
        with self.io_lock:
            run = self.store.get_workflow_run(mid)
            if not run or run.status != "running" or not self.is_mission_loop_active(mid):
                raise MissionError("WORKFLOW_NOT_RUNNING", "任务已暂停或结束，请刷新任务。")
            if node_id not in json.loads(run.snapshot_json).get("change_targets", []):
                raise MissionError("INVALID_CHANGE_TARGET", "请选择当前工作流中的处理节点。")
            attempt = self.store.queue_requirement(mid, node_id, generation, request)
            self._wake_active_loop(mid, node_id)
        self._emit_event(mid, "workflow_requirement_added", {"attempt_no": attempt}, node_id=node_id)
        return attempt

    def is_mission_loop_active(self, mission_id: str) -> bool:
        """Return True iff `run_workflow`'s active scheduling loop is still accepting work for `mission_id`."""
        with self.io_lock:
            return mission_id in self._wake_events

    def _wake_active_loop(self, mission_id: str, node_id: str) -> bool:
        """Wake an active `run_workflow` loop for `mission_id` under `self.io_lock`; return True iff accepted."""
        woke_active_loop = False
        with self.io_lock:
            wake_ev = self._wake_events.get(mission_id)
            loop = self._mission_loops.get(mission_id)
            if wake_ev is not None:
                self._external_ready_nodes.setdefault(mission_id, []).append(node_id)
                woke_active_loop = True
        if wake_ev is not None:
            try:
                cur_loop = asyncio.get_running_loop()
            except RuntimeError:
                cur_loop = None
            if loop is not None and cur_loop is not loop and loop.is_running():
                try:
                    loop.call_soon_threadsafe(wake_ev.set)
                except RuntimeError:
                    woke_active_loop = False
            else:
                wake_ev.set()
        return woke_active_loop

    def resume_quota_paused_node(
        self,
        mission_id: str,
        node_id: str,
        *,
        expected_generation: int,
        expected_attempt_no: int,
        clear_cooldown: bool = False,
    ) -> dict[str, Any]:
        """Dedicated resume action for `PROVIDER_QUOTA_EXHAUSTED` nodes (resets to `ready`, never marks `completed`)."""
        wf_run = self.store.get_workflow_run(mission_id)
        if wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
        if wf_run.status in ("completed", "cancelled", "failed"):
            raise MissionError("WORKFLOW_ALREADY_TERMINAL", f"Workflow `{mission_id}` is already `{wf_run.status}`.")

        ok_res, res_code, res_meta = self.store.resume_quota_paused_node_atomic(
            mission_id,
            node_id,
            expected_generation=expected_generation,
            expected_attempt_no=expected_attempt_no,
            quota_error_code=PAUSE_REASON_QUOTA_EXHAUSTED,
            clear_cooldown=bool(clear_cooldown),
            observed_at_or_before=utc_now_iso(),
        )
        if not ok_res:
            if res_code == "MISSION_NOT_FOUND":
                raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")
            if res_code == "STALE_MISSION_GENERATION":
                raise MissionError("STALE_MISSION_GENERATION", "Stale mission owner_generation.")
            if res_code == "OWNER_TREE_EXIT_UNPROVEN":
                raise MissionError(
                    "OWNER_TREE_EXIT_UNPROVEN",
                    "上一次进程退出尚未确认，请先执行恢复或强制接管后再恢复配额暂停节点。",
                )
            if res_code == "STALE_NODE_ATTEMPT":
                raise MissionError("STALE_NODE_ATTEMPT", f"Node attempt changed to {res_meta.get('attempt_no')}.")
            raise MissionError(
                "NODE_NOT_QUOTA_PAUSED",
                f"Node `{node_id}` is not paused for `{PAUSE_REASON_QUOTA_EXHAUSTED}` "
                f"(status=`{res_meta.get('status', 'unknown')}`, error_code=`{res_meta.get('error_code', '')}`).",
            )

        manual_resume_count = int(res_meta.get("manual_resume_count") or 1)
        provider_name = str(res_meta.get("provider") or "")
        resumed_attempt = int(res_meta.get("attempt_no") or expected_attempt_no)

        # P0-1: Synchronize with scheduler loop exit under `self.io_lock` so either the active loop
        # accepts `node_id` before exiting (`woke_active_loop=True`), or the caller knows the loop already
        # closed and schedules a clean relaunch (`woke_active_loop=False`).
        woke_active_loop = self._wake_active_loop(mission_id, node_id)

        self._emit_event(
            mission_id,
            "workflow_quota_node_resumed",
            {
                "node_id": node_id,
                "attempt_no": resumed_attempt,
                "provider": provider_name,
                "clear_cooldown": bool(clear_cooldown),
                "manual_resume_count": manual_resume_count,
            },
            node_id=node_id,
        )
        next_run_status = self._sync_workflow_pause_status_after_node_action(
            mission_id, expected_generation=expected_generation
        )
        self._notify_state_changed(mission_id)
        return {
            "action": "resume_quota",
            "node_id": node_id,
            "node_status": "ready",
            "workflow_status": next_run_status,
            "should_resume": next_run_status == "running",
            "woke_active_loop": woke_active_loop,
        }

    @staticmethod
    def _is_final_review_node(spec: WorkflowNodeSpec) -> bool:
        return spec.kind == "review" and spec.review_target == "candidate_diff"

    def _compute_eligible_review_providers_for_mission(
        self,
        mission: MissionRecord,
        graph: WorkflowGraphSnapshot,
    ) -> tuple[bool, bool, tuple[str, ...]]:
        """Segmented reviews can reserve any eligible independent provider."""
        has_write_nodes = any(n.kind == "execute" and n.execution_mode == "modify_code" for n in graph.nodes)
        cands = [
            c
            for c in self.store.list_workflow_candidates(mission.mission_id)
            if c.status in ("active", "ready_to_merge")
        ]
        if not has_write_nodes and not cands:
            return False, False, ()

        unreviewed_cands: list[WorkflowCandidateRecord] = []
        for c in cands:
            revs = self.store.list_workflow_candidate_reviews(c.candidate_id)
            has_valid_pass = any(r.status == "valid" and r.verdict == "approved" for r in revs)
            if not has_valid_pass:
                unreviewed_cands.append(c)

        has_unreviewed = bool(unreviewed_cands) or (has_write_nodes and not cands)
        contributing: list[str] = []
        is_high_risk = _classify_mission_risk_and_protected(mission.goal, "")[0]

        target_cands = unreviewed_cands if unreviewed_cands else cands
        for c in target_cands:
            if c.is_high_risk:
                is_high_risk = True
            try:
                for p in json.loads(c.contributing_providers_json or "[]"):
                    ps = str(p).strip()
                    if ps and ps not in contributing:
                        contributing.append(ps)
            except Exception:
                pass
        workflow_run = self.store.get_workflow_run(mission.mission_id)
        iteration_source = frozen_iteration_source(workflow_run)
        if not target_cands and iteration_source is not None:
            contributing.extend(iteration_source["contributing_providers"])
            is_high_risk = is_high_risk or iteration_source["is_high_risk"]
        if not target_cands or not contributing:
            for n in graph.nodes:
                if n.kind == "execute" and n.execution_mode == "modify_code":
                    ps = str(n.model.provider).strip()
                    if ps and ps not in contributing:
                        contributing.append(ps)
        manual_provider = frozen_manual_review_provider(workflow_run)
        eligible = compute_eligible_reviewer_providers(contributing, is_high_risk=is_high_risk, manual_review_provider=manual_provider)
        return True, has_unreviewed, eligible

    async def _refresh_provider_quota(
        self,
        provider: str,
        cwd: Path,
        *,
        previous_snapshot: ProviderQuotaSnapshotRecord | None = None,
        is_final_review: bool = False,
        allow_real_adapter: bool = True,
    ) -> tuple[bool, str]:
        """Execute one controlled upstream quota refresh and verify `accountId`, `limitId`, and explicit allow (P1-1)."""
        refresh_started_at = utc_now_iso()
        covered_cd_ids, max_covered_cd_until = self.store.list_active_provider_cooldown_ids(
            provider,
            account_id=(previous_snapshot.account_id if previous_snapshot is not None else None) or None,
            limit_id=(previous_snapshot.limit_id if previous_snapshot is not None else None) or None,
        )
        refreshed: list[ProviderQuotaSnapshotRecord] = []
        try:
            if self._quota_refresher is not None:
                refreshed = list(await self._quota_refresher(provider, cwd))
                for snap in refreshed:
                    self.store.record_provider_quota_snapshot(snap)
            elif provider == "codex" and allow_real_adapter:
                adapter = CodexAdapter(
                    cwd=cwd,
                    argv=self.codex_custom_argv,
                    on_rate_limits_updated=self._record_codex_quota_snapshots,
                )
                try:
                    refreshed = await adapter.read_rate_limits(timeout_s=5.0)
                finally:
                    try:
                        await adapter.close(grace_s=0.3)
                    except Exception:
                        pass
            else:
                return False, "QUOTA_REFRESH_UNAVAILABLE"
        except Exception as exc:
            return False, f"QUOTA_REFRESH_FAILED:{type(exc).__name__}"

        ok, reason, matched = self.budget_manager.verify_quota_refresh(
            previous_snapshot,
            refreshed,
            is_final_review=is_final_review,
        )
        if ok and matched is not None and covered_cd_ids:
            # Clear ONLY the exact cooldown rows already recorded before this refresh (bound by ID + cooldown ceiling + identity)
            self.store.clear_provider_cooldown(
                provider,
                snapshot_ids=covered_cd_ids,
                observed_at_or_before=refresh_started_at,
                max_cooldown_until=max_covered_cd_until,
                account_id=matched.account_id or None,
                limit_id=matched.limit_id or None,
            )
        return ok, reason

    def _workflow_execution_owned(self, mission_id: str, generation: int) -> bool:
        current = self.store.get_mission(mission_id)
        return (
            current is not None and current.owner_generation == generation
            and current.pause_reason != "OWNER_TREE_EXIT_UNPROVEN"
            and current.status not in ("completed", "failed", "cancelled")
        )

    async def run_workflow(
        self,
        mission_id: str,
        *,
        mock_mode: bool = False,
        mock_scenario: str = "standard",
        node_executor: NodeExecutor | None = None,
        expected_generation: int | None = None,
    ) -> WorkflowRunRecord:
        """Execute (or resume from SQLite) a frozen DAG workflow run with Phase C worktree/candidate support."""
        mission = self.store.get_mission(mission_id)
        wf_run = self.store.get_workflow_run(mission_id)
        if mission is None or wf_run is None:
            raise MissionError("WORKFLOW_RUN_NOT_FOUND", f"Workflow run `{mission_id}` not found.")

        if wf_run.status in ("queued", "completed", "cancelled", "failed"):
            return wf_run

        run_generation = int(mission.owner_generation)
        if expected_generation is not None and run_generation != expected_generation:
            raise MissionError("STALE_MISSION_GENERATION", "任务已由其他实例接管。")

        def _owns_launch() -> bool:
            return self._workflow_execution_owned(mission_id, run_generation)

        def _require_launch_owner() -> None:
            if not _owns_launch():
                raise MissionError("STALE_MISSION_GENERATION", "Workflow execution no longer owns this mission.")

        def _update_owned_node(m_id: str, node_id: str, **updates: Any) -> int:
            return self.store.update_workflow_node_run(
                m_id, node_id, expected_generation=run_generation, **updates,
            )

        _require_launch_owner()
        frozen_obj = json.loads(wf_run.snapshot_json)
        auto_delivery = self._auto_delivery_enabled(frozen_obj)
        auto_rework = frozen_obj.get("auto_rework", bool(
            auto_delivery or self._enable_bounded_self_heal or frozen_obj.get("project_policy_id")
        ))
        caps = frozen_obj.get("rework_limits") or limits(test=self._max_l2_self_heal_rounds,
                                                       candidate=self._max_l3_rework_rounds)

        def reserved_rework() -> dict:
            return ledger(self.store.list_workflow_node_runs(mission_id), caps, include_pending=True)

        graph = parse_and_validate_workflow_graph(frozen_obj["workflow"])
        repo_root = Path(mission.repo_root).resolve()

        using_real_adapter = (
            node_executor is None and self._custom_node_executor is None and not mock_mode
        )
        effective_executor: NodeExecutor
        if node_executor is not None:
            effective_executor = node_executor
        elif self._custom_node_executor is not None:
            effective_executor = self._custom_node_executor
        elif mock_mode:
            effective_executor = _default_mock_node_executor(scenario=mock_scenario)
        else:
            effective_executor = self._execute_node_with_real_adapter

        cancel_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        cur_running_loop = asyncio.get_running_loop()
        with self.io_lock:
            _require_launch_owner()
            self._suspended_missions.discard(mission_id)
            self._mission_loops[mission_id] = cur_running_loop
            self._cancel_events[mission_id] = cancel_ev
            self._wake_events[mission_id] = wake_ev
            self._external_ready_nodes[mission_id] = []
            if mission_id in self._cancelled_missions:
                cancel_ev.set()
            self._active_node_tasks[mission_id] = set()

        node_by_id = {n.node_id: n for n in graph.nodes}
        parents_by_id: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
        children_by_id: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
        for edge in graph.edges:
            parents_by_id[edge.target_node_id].append(edge.source_node_id)
            children_by_id[edge.source_node_id].append(edge.target_node_id)

        write_nodes = {n.node_id for n in graph.nodes if n.kind == "execute" and n.execution_mode == "modify_code"}
        plan_gates = {
            n.node_id: write_nodes.intersection(compute_downstream_nodes(graph, n.node_id))
            for n in graph.nodes if n.kind == "review" and n.review_target == "plan"
        }

        # Hydrate persisted latest node attempts from SQLite (never blind-reset completed nodes!)
        latest_db_rows = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
        attempt_by_node: dict[str, int] = {
            n.node_id: (latest_db_rows[n.node_id].attempt_no if n.node_id in latest_db_rows else 1)
            for n in graph.nodes
        }
        node_states: dict[str, str] = {
            n.node_id: (latest_db_rows[n.node_id].status if n.node_id in latest_db_rows else "pending")
            for n in graph.nodes
        }
        node_outputs: dict[str, WorkflowNodeExecutionResult] = {}
        input_sources_by_node: dict[str, list[dict[str, Any]]] = {n.node_id: [] for n in graph.nodes}
        ready_queue: deque[str] = deque()
        active_tasks: dict[asyncio.Task[None], str] = {}
        rate_limit_retries_by_node: dict[str, int] = {}
        cooldown_waiting: dict[str, tuple[float, str, ProviderQuotaSnapshotRecord | None]] = {}
        any_failed = False

        for nid, nr in latest_db_rows.items():
            if nid not in node_by_id:
                continue
            spec = node_by_id[nid]
            try:
                parsed_sources = json.loads(nr.input_sources_json or "[]")
            except Exception:
                parsed_sources = []
            if isinstance(parsed_sources, list):
                input_sources_by_node[nid] = parsed_sources

            if nr.status == "completed":
                try:
                    parsed_out_json = json.loads(nr.output_json or "{}")
                except Exception:
                    parsed_out_json = {}
                node_outputs[nid] = WorkflowNodeExecutionResult(
                    output_text=nr.output_text,
                    output_json=parsed_out_json if isinstance(parsed_out_json, dict) else {},
                    review_verdict=nr.review_verdict,
                )
            elif nr.status == "failed":
                any_failed = True
            elif nr.status == "ready":
                ready_queue.append(nid)
            elif nr.status == "running":
                if spec.kind == "execute" and spec.execution_mode == "modify_code" and nr.worktree_path:
                    node_states[nid] = self._reconcile_interrupted_write_node_locked(mission, wf_run, spec, nr, expected_generation=run_generation)
                    if node_states[nid] == "ready":
                        ready_queue.append(nid)
                else:
                    _update_owned_node(
                        mission_id,
                        nid,
                        attempt_no=nr.attempt_no,
                        only_if_statuses=("running",),
                        status="ready",
                        started_at=None,
                    )
                    node_states[nid] = "ready"
                    ready_queue.append(nid)

        def _build_sources_for_child(child_id: str) -> list[dict[str, Any]]:
            sources: list[dict[str, Any]] = []
            seen_source_ids: set[str] = set()
            latest_map = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}

            def _append_source(src_id: str) -> None:
                if src_id in seen_source_ids or src_id not in node_outputs:
                    return
                seen_source_ids.add(src_id)
                p_spec = node_by_id[src_id]
                p_res = node_outputs[src_id]
                p_run = latest_map.get(src_id)
                entry: dict[str, Any] = {
                    "source_node_id": src_id,
                    "title": p_spec.title,
                    "kind": p_spec.kind,
                    "review_verdict": p_res.review_verdict,
                    "summary": _summarize_output_text(p_res.output_text),
                    "output_text": p_res.output_text,
                }
                if isinstance(p_res.output_json, dict) and isinstance(p_res.output_json.get("handoff"), dict):
                    entry["handoff"] = p_res.output_json["handoff"]
                if p_run and p_run.candidate_id:
                    entry["candidate_id"] = p_run.candidate_id
                    entry["candidate_head_sha"] = p_run.candidate_head_sha
                if p_run is not None:
                    local_ev_map: dict[str, Any] = {}
                    if p_run.target_base_commit_sha:
                        local_ev_map["target_base_sha"] = p_run.target_base_commit_sha
                    if p_run.candidate_head_sha:
                        local_ev_map["candidate_head_sha"] = p_run.candidate_head_sha
                    if p_run.candidate_id:
                        p_cand = self.store.get_workflow_candidate(p_run.candidate_id)
                        if p_cand is not None:
                            if p_cand.target_base_commit_sha:
                                local_ev_map["target_base_sha"] = p_cand.target_base_commit_sha
                            if p_cand.candidate_head_sha:
                                local_ev_map["candidate_head_sha"] = p_cand.candidate_head_sha
                            try:
                                f_list = [str(f) for f in json.loads(p_cand.files_changed_json or "[]") if f]
                            except Exception:
                                f_list = []
                            if f_list:
                                local_ev_map["diff_summary"] = f"Touched {len(f_list)} file(s): {', '.join(f_list[:8])}"
                            g_rows = self.store.list_workflow_candidate_gates(p_cand.candidate_id)
                            if g_rows:
                                local_ev_map["test_evidence"] = [
                                    f"{g.gate_id}:{'PASS' if g.passed else 'FAIL'}(rc={g.exit_code})"
                                    for g in g_rows
                                ]
                    if local_ev_map:
                        entry["verified_local_evidence"] = local_ev_map
                sources.append(entry)

            child_spec = node_by_id[child_id]
            for pid in parents_by_id[child_id]:
                p_spec = node_by_id[pid]
                # When a plan-review node feeds an execute node (e.g. plan -> plan_review -> implement),
                # carry forward the reviewed upstream plan so execution nodes receive full plan context
                # and declared_protected_paths without duplicating edges.
                if child_spec.kind == "execute" and p_spec.kind == "review" and p_spec.review_target == "plan":
                    for gp_id in parents_by_id.get(pid, ()):
                        if node_by_id[gp_id].kind == "plan":
                            _append_source(gp_id)
                _append_source(pid)

            # Phase 4C: incremental plan-review context on rework rounds (attempt >= 2)
            child_att_now = attempt_by_node.get(child_id, 1)
            if child_spec.kind == "review" and child_att_now >= 2:
                previous = self.store.get_workflow_node_run(mission_id, child_id, attempt_no=child_att_now - 1)
                if previous:
                    try:
                        prior = json.loads(previous.output_json or "{}")
                    except ValueError:
                        prior = {}
                    issues = prior.get("blocking_issues", prior.get("findings", []))
                    review_context = {"blocking_issues": issues}
                    if child_spec.review_target == "candidate_diff" and prior.get("unverified"):
                        review_context["unverified"] = prior["unverified"]
                    sources.append({"kind": "prior_review", "source_node_id": child_id, "title": "上轮审阅事项",
                                    "output_text": json.dumps(review_context if child_spec.review_target == "candidate_diff"
                                                              else issues, ensure_ascii=False)[:8000]})
            if child_spec.kind == "review" and child_spec.review_target == "plan" and child_att_now >= 2:
                prev_rev_row = self.store.get_workflow_node_run(
                    mission_id, child_id, attempt_no=child_att_now - 1
                )
                plan_parents = [pid for pid in parents_by_id[child_id] if node_by_id[pid].kind == "plan"]
                if prev_rev_row is not None and len(plan_parents) == 1:
                    plan_pid = plan_parents[0]
                    plan_att_now = attempt_by_node.get(plan_pid, 1)
                    prev_plan_row = (
                        self.store.get_workflow_node_run(mission_id, plan_pid, attempt_no=plan_att_now - 1)
                        if plan_att_now >= 2
                        else None
                    )
                    curr_plan_res = node_outputs.get(plan_pid)
                    if prev_plan_row is not None and curr_plan_res is not None:
                        try:
                            prev_rev_json = json.loads(prev_rev_row.output_json or "{}")
                        except Exception:
                            prev_rev_json = {}
                        prev_issues = (
                            prev_rev_json.get("blocking_issues")
                            or prev_rev_json.get("findings")
                            or []
                        )
                        prev_plan_txt = prev_plan_row.output_text or ""
                        curr_plan_txt = curr_plan_res.output_text or ""
                        inc_ctx = build_incremental_plan_review_context(
                            prev_plan_text=prev_plan_txt,
                            curr_plan_text=curr_plan_txt,
                            prev_plan_sha=_hash_plan_sources([prev_plan_txt.strip()]) if prev_plan_txt.strip() else "",
                            curr_plan_sha=_hash_plan_sources([curr_plan_txt.strip()]) if curr_plan_txt.strip() else "",
                            prev_blocking_issues=prev_issues if isinstance(prev_issues, list) else [],
                            review_round=child_att_now,
                        )
                        sources.append(
                            {
                                "source_node_id": child_id,
                                "title": f"{child_spec.title}（增量修订对比：第 {child_att_now} 轮）",
                                "kind": "incremental_plan_review",
                                "summary": f"对比第 {child_att_now - 1} 轮阻塞项与方案变更",
                                "output_text": json.dumps(inc_ctx, ensure_ascii=False, indent=2),
                                "incremental_plan_review": inc_ctx,
                            }
                        )
            if child_id in write_nodes and sources:
                # Freeze exactly the plans that reached this writer. Later attempts and parallel branches
                # must not change the requirements on an existing candidate or a manual re-review.
                historical = {item["requirement"] for item in snapshot_requirements(frozen_obj)}
                planned = normalize_requirements([
                    item for nid, result in node_outputs.items()
                    if node_by_id[nid].kind == "plan" and child_id in compute_downstream_nodes(graph, nid)
                    for item in normalize_requirements(result.output_json.get("acceptance_criteria"))
                    if item not in historical
                ])
                if planned:
                    sources[0]["planned_requirements"] = planned
            return sources

        # Independent branches also need the reader's summary. Delay their roots
        # without inventing DAG edges or changing candidate/review provenance.
        reader_id = frozen_obj.get("inputs", {}).get("reader")
        waiting_for_reader = [
            nid for nid, parents in parents_by_id.items()
            if reader_id and not parents and nid != reader_id
            and reader_id not in compute_downstream_nodes(graph, nid)
        ]

        def _promote_pending(node_id: str) -> bool:
            if node_id in waiting_for_reader and node_states.get(reader_id) != "completed":
                return False
            if node_states.get(node_id) != "pending" or not all(
                node_states.get(parent_id) == "completed" for parent_id in parents_by_id[node_id]
            ):
                return False
            sources = _build_sources_for_child(node_id)
            input_sources_by_node[node_id] = sources
            updated = _update_owned_node(
                mission_id, node_id,
                attempt_no=attempt_by_node[node_id],
                only_if_statuses=("pending",),
                status="ready",
                input_sources_json=sources,
            )
            if updated <= 0:
                return False
            node_states[node_id] = "ready"
            if node_id not in ready_queue:
                ready_queue.append(node_id)
            node = node_by_id[node_id]
            self._emit_event(
                mission_id, "workflow_node_ready",
                {"title": node.title, "kind": node.kind, "upstream_count": len(sources)},
                node_id=node_id,
            )
            return True

        change_paths = {nid: {nid, *compute_downstream_nodes(graph, nid)}
                        for nid in frozen_obj.get("change_targets", [])}

        def _apply_changes_at_handoff() -> None:
            if not change_paths:
                return
            for request in self.store.workflow_requirements(mission_id):
                target = request["node_id"]
                if attempt_by_node[target] >= request["attempt_no"] or node_states[target] != "completed":
                    continue
                affected = change_paths[target]
                if affected.intersection(active_tasks.values()):
                    continue
                prev = self.store.get_workflow_node_run(mission_id, target, attempt_no=attempt_by_node[target])
                info = self._retry_progress(prev)
                if prev.candidate_id:
                    info["picked_candidate_id"] = prev.candidate_id
                rows = []
                for nid in [target, *sorted(affected - {target})]:
                    if node_states[nid] == "pending":
                        continue
                    node = node_by_id[nid]
                    rows.append(WorkflowNodeRunRecord(
                        id=f"wnr_{uuid.uuid4().hex[:12]}", mission_id=mission_id,
                        node_id=nid, kind=node.kind, title=node.title, attempt_no=attempt_by_node[nid] + 1,
                        provider=node.model.provider, native_model=node.model.native_model,
                        reasoning_level=node.model.reasoning_level,
                        conflict_info_json=json.dumps(info) if nid == target else "{}",
                    ))
                if not self.store.schedule_requirement(mission_id, run_generation, rows):
                    continue
                for row in rows:
                    nid = row.node_id
                    attempt_by_node[nid] = row.attempt_no
                    node_states[nid] = "pending"
                    cooldown_waiting.pop(nid, None)
                    node_outputs.pop(nid, None)
                    input_sources_by_node[nid] = []
                _promote_pending(target)
                self._emit_event(mission_id, "workflow_requirement_scheduled",
                                 {"attempt_no": attempt_by_node[target]}, node_id=target)

        # Promote pending roots and nodes whose parents completed before this run.
        for node in graph.nodes:
            if cancel_ev.is_set():
                break
            _promote_pending(node.node_id)
        self._notify_state_changed(mission_id)

        async def _run_single_node(node_id: str) -> None:
            spec = node_by_id[node_id]
            cur_att = attempt_by_node[node_id]
            current = self.store.get_workflow_node_run(mission_id, node_id, attempt_no=cur_att)
            if spec.kind == "review" and current:
                saved = json.loads(current.conflict_info_json or "{}").get("review_substitute")
                if saved and saved["model"] in frozen_obj.get("review_pool", []):
                    spec = replace(spec, model=WorkflowNodeModel(**saved["model"]))
            node_lock_ctx = self._node_lock_context(f"{mission_id[-8:]}_{node_id}_a{cur_att}")
            sources = list(input_sources_by_node[node_id])
            dispatch_source = sources[-1] if sources and sources[-1].get("dispatch_attempt") == cur_att else {}
            evidence_retry = dispatch_source if dispatch_source.get("kind") == "review_evidence" else None
            started_ts = utc_now_iso()
            node_states[node_id] = "running"
            started = _update_owned_node(
                mission_id,
                node_id,
                attempt_no=cur_att,
                only_if_statuses=("ready",),
                status="running",
                provider=spec.model.provider, native_model=spec.model.native_model,
                reasoning_level=spec.model.reasoning_level,
                started_at=started_ts,
            )
            if not started:
                node_states[node_id] = "cancelled"
                return
            self._emit_event(
                mission_id,
                "workflow_node_started",
                {
                    "title": spec.title,
                    "kind": spec.kind,
                    "attempt_no": cur_att,
                    "provider": spec.model.provider,
                    "native_model": spec.model.native_model,
                },
                node_id=node_id,
            )
            self._notify_state_changed(mission_id)

            reservation = None
            reservation_dispatched = False
            reservation_generation = int(mission.owner_generation)
            pre_turn_git_snap = None
            reviewing = False
            timeout_retry = False
            is_write_node = spec.kind == "execute" and spec.execution_mode == "modify_code"
            exec_cwd = repo_root

            class _WriteWorktreeDirtyBeforeDispatchError(Exception):
                pass

            def _load_node_conflict_info() -> dict[str, Any]:
                row_ci = self.store.get_workflow_node_run(mission_id, node_id, attempt_no=cur_att)
                if row_ci is None or not row_ci.conflict_info_json:
                    return {}
                try:
                    parsed = json.loads(row_ci.conflict_info_json)
                    return dict(parsed) if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

            def _substitute(reason: str) -> bool:
                # Only provider failures are eligible. Mission limits and verdicts never choose a reviewer.
                if spec.kind != "review" or reason not in {
                    "PROVIDER_CALL_BUDGET_EXHAUSTED", "CODEX_SPEND_CONTROL_REACHED",
                    "CODEX_ORDINARY_USAGE_DISALLOWED", "PROVIDER_QUOTA_EXHAUSTED",
                    "REPEATED_TIMEOUT",
                }:
                    return False
                info = _load_node_conflict_info()
                if info.get("review_substitute") or info.get("review_timeout_retry"):
                    return False
                if spec.review_target == "candidate_diff" and review_cand is not None:
                    contributors = set(json.loads(review_cand.contributing_providers_json))
                    pinned = frozen_manual_review_provider(latest_wf)
                elif spec.review_target == "plan":
                    contributors = {node_by_id[n].model.provider for n in parents_by_id[node_id]}
                    pinned = None
                else:
                    return False
                if not contributors:
                    return False
                for model in frozen_obj.get("review_pool", []):
                    provider = model["provider"]
                    if provider in contributors or provider == spec.model.provider or (pinned and pinned != provider):
                        continue
                    _, cooldown = self.store.list_active_provider_cooldown_ids(provider)
                    if cooldown and cooldown > time.time():
                        continue
                    switch = {"model": model, "from": spec.model.native_model, "reason": reason,
                              "candidate_head_sha": review_cand.candidate_head_sha if review_cand else None}
                    info["review_substitute"] = switch
                    if reason == "REPEATED_TIMEOUT":
                        info["review_timeout_retry"] = True
                    if _update_owned_node(mission_id, node_id, attempt_no=cur_att, only_if_statuses=("running",),
                                          status="ready", started_at=None, conflict_info_json=info, **model):
                        node_states[node_id] = "ready"
                        ready_queue.append(node_id)
                        self._emit_event(mission_id, "workflow_review_substituted", switch, node_id=node_id)
                        return True
                return False

            def _pause_node_for_quota(
                reason_code: str,
                message: str,
                cooldown_until: float | None = None,
                *,
                snapshot: ProviderQuotaSnapshotRecord | None = None,
                cooldown_snapshot_ids: Sequence[str] | None = None,
            ) -> None:
                if _substitute(reason_code):
                    return
                acct_id = str(snapshot.account_id or "").strip() if snapshot is not None else ""
                lim_id = str(snapshot.limit_id or "").strip() if snapshot is not None else ""
                if cooldown_snapshot_ids is not None:
                    cd_ids = [str(x).strip() for x in cooldown_snapshot_ids if str(x).strip()]
                elif snapshot is not None and snapshot.cooldown_until_epoch_s is not None and snapshot.id:
                    cd_ids = [str(snapshot.id)]
                elif acct_id and lim_id:
                    cd_ids, _ = self.store.list_active_provider_cooldown_ids(
                        spec.model.provider,
                        account_id=acct_id,
                        limit_id=lim_id,
                    )
                else:
                    cd_ids = []
                merged_ci = {
                    **_load_node_conflict_info(),
                    "budget_reason_code": reason_code,
                    "provider": spec.model.provider,
                    "account_id": acct_id,
                    "limit_id": lim_id,
                    "cooldown_snapshot_ids": cd_ids,
                    "cooldown_until_epoch_s": cooldown_until,
                    "resumable_via": "resume_quota_paused_node",
                }
                updated_q = _update_owned_node(
                    mission_id,
                    node_id,
                    attempt_no=cur_att,
                    only_if_statuses=("pending", "ready", "running"),
                    status="awaiting_human",
                    error_code=PAUSE_REASON_QUOTA_EXHAUSTED,
                    error_message=scrub_secret_text(message, max_len=2000),
                    conflict_info_json=merged_ci,
                    ended_at=utc_now_iso(),
                )
                if updated_q > 0:
                    node_states[node_id] = "awaiting_human"
                    self._emit_event(
                        mission_id,
                        "workflow_node_paused_quota",
                        {
                            "title": spec.title,
                            "kind": spec.kind,
                            "pause_reason": PAUSE_REASON_QUOTA_EXHAUSTED,
                            "reason_code": reason_code,
                            "provider": spec.model.provider,
                            "cooldown_until_epoch_s": cooldown_until,
                            "message": scrub_secret_text(message, max_len=500),
                        },
                        node_id=node_id,
                    )

            try:
                _require_launch_owner()
                requests = self.store.workflow_requirements(mission_id) if change_paths else []
                relevant = [r for r in requests if node_id in change_paths[r["node_id"]]
                            and attempt_by_node[r["node_id"]] >= r["attempt_no"]]
                latest_mission = with_requirements(mission, relevant)
                latest_wf = self.store.get_workflow_run(mission_id) or wf_run
                latest_nodes_map = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
                # The built-in mock echoes its entire goal into the public node output.
                # Keep reference files and private notes out of that echo.
                if not mock_mode or node_executor is not None or self._custom_node_executor is not None:
                    latest_mission = input_context(self.store, latest_mission, frozen_obj, node_id, latest_nodes_map)
                cur_node_row = latest_nodes_map.get(node_id)
                for src in sources:
                    if src.get("kind") == "plan" and src.get("output_truncated"):
                        full_plan = latest_nodes_map.get(str(src.get("source_node_id")))
                        if full_plan is not None and full_plan.status == "completed":
                            src["output_text"] = full_plan.output_text

                wt_branch = ""
                target_base_sha = latest_mission.base_commit_sha
                wt_start_sha = latest_mission.base_commit_sha
                parent_cand_ids: list[str] = []
                contributing_providers: list[str] = []
                review_cand: WorkflowCandidateRecord | None = None
                review_diff = None
                formal_review_result = None
                saved_candidate = None
                if is_write_node and cur_node_row and cur_node_row.candidate_id:
                    saved_candidate = self.store.get_workflow_candidate(cur_node_row.candidate_id)
                    if (
                        saved_candidate is None or saved_candidate.node_id != node_id
                        or saved_candidate.attempt_no != cur_att
                        or saved_candidate.mission_id != mission_id
                        or (await asyncio.to_thread(_probe_write_worktree_state, self.store, cur_node_row)).get("candidate_id")
                        != saved_candidate.candidate_id
                    ):
                        raise MissionError("WRITE_NODE_OUTCOME_UNKNOWN", "已登记的候选与当前工作树不一致。")
                    await asyncio.to_thread(
                        require_workflow_candidate_file_changes,
                        repo_root,
                        store=self.store, mission_id=mission_id,
                        parent_candidate_ids=json.loads(saved_candidate.parent_candidate_ids_json),
                        target_base_commit_sha=saved_candidate.target_base_commit_sha,
                        worktree_start_commit_sha=saved_candidate.worktree_start_commit_sha,
                        candidate_head_sha=saved_candidate.candidate_head_sha,
                        files_changed=json.loads(saved_candidate.files_changed_json),
                    )

                # P1-4: Resolve candidate diff & review eligibility BEFORE reserving a final-review slot!
                if spec.kind == "review" and spec.review_target == "candidate_diff":
                    upstream_nodes = ({nid: row for nid, row in latest_nodes_map.items() if nid != node_id}
                                      if evidence_retry else latest_nodes_map)
                    eff_cids = collect_effective_candidate_ids_for_node(
                        node_id,
                        parents_by_id=parents_by_id,
                        node_spec_by_id=node_by_id,
                        latest_nodes_by_id=upstream_nodes,
                    )
                    if evidence_retry and eff_cids != [evidence_retry["candidate_id"]]:
                        raise MissionError("POLICY_STALE_REVIEW", "补证对应的候选已变化，请重新核对。")
                    if len(eff_cids) == 1:
                        review_cand = self.store.get_workflow_candidate(eff_cids[0])
                        if evidence_retry and (review_cand is None or review_cand.status not in ("active", "ready_to_merge")
                                               or review_cand.candidate_head_sha != evidence_retry["candidate_head_sha"]):
                            raise MissionError("POLICY_STALE_REVIEW", "补证对应的提交已变化，请重新核对。")
                        if review_cand is not None:
                            switched = _load_node_conflict_info().get("review_substitute")
                            if switched and switched["candidate_head_sha"] != review_cand.candidate_head_sha:
                                raise MissionError("POLICY_STALE_REVIEW", "候选已变化，停止自动替补。")
                            wt_p = Path(review_cand.worktree_path)
                            if wt_p.exists():
                                exec_cwd = wt_p
                            review_diff = await asyncio.to_thread(
                                compute_commit_diff,
                                repo_root,
                                review_cand.target_base_commit_sha,
                                review_cand.candidate_head_sha,
                            )
                            live_range = await asyncio.to_thread(
                                inspect_candidate_range,
                                repo_root,
                                review_cand.target_base_commit_sha,
                                review_cand.candidate_head_sha,
                                mission_goal=latest_mission.goal,
                            )
                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                candidate_id=review_cand.candidate_id,
                                candidate_head_sha=review_cand.candidate_head_sha,
                                target_base_commit_sha=review_cand.target_base_commit_sha,
                                worktree_path=review_cand.worktree_path,
                            )
                            try:
                                cand_contrib = json.loads(review_cand.contributing_providers_json or "[]")
                            except Exception:
                                cand_contrib = []
                            planning_risk = str(frozen_obj.get("planning_risk_level") or "low")
                            run_high_risk = is_workflow_run_high_risk(latest_wf)
                            effective_high_risk = bool(
                                review_cand.is_high_risk
                                or run_high_risk
                                or live_range.is_high_risk
                                or bool(live_range.all_protected_touched)
                            )
                            runtime_risk_escalated = bool(
                                effective_high_risk and planning_risk != "high" and not run_high_risk
                            )
                            if runtime_risk_escalated:
                                self._emit_event(
                                    mission_id,
                                    "workflow_runtime_risk_escalated",
                                    {
                                        "candidate_id": review_cand.candidate_id,
                                        "planning_risk_level": planning_risk,
                                        "protected_paths_touched": list(live_range.all_protected_touched),
                                        "reviewer_provider": spec.model.provider,
                                    },
                                    node_id=node_id,
                                )
                            cand_elig = compute_eligible_reviewer_providers(
                                cand_contrib, is_high_risk=effective_high_risk, manual_review_provider=frozen_manual_review_provider(latest_wf)
                            )
                            early_pause_code: str | None = None
                            early_pause_msg = ""
                            early_payload: dict[str, Any] = {}
                            can_auto_full_diff = bool(
                                review_diff.diff_truncated
                                and review_diff.diff_complete
                                and using_real_adapter
                                and auto_delivery
                            )
                            if effective_high_risk and spec.model.provider not in cand_elig:
                                early_pause_code = "INDEPENDENT_REVIEWER_UNAVAILABLE"
                                early_pause_msg = (
                                    "运行期实际 diff 已升级为高风险或触及受保护路径，禁止沿用规划期低风险标签，"
                                    "必须由不同 Provider 独立终审。"
                                    if runtime_risk_escalated
                                    else "高风险候选需要不同提供者独立审阅，请在候选面板选择合格的独立审阅者。"
                                )
                                early_payload = {
                                    "reason": early_pause_code,
                                    "contributing_providers": cand_contrib,
                                    "eligible_providers": list(cand_elig),
                                    "runtime_risk_escalated": runtime_risk_escalated,
                                    "protected_paths_touched": list(live_range.all_protected_touched),
                                }
                            elif (review_diff.diff_truncated or not review_diff.diff_complete) and not can_auto_full_diff:
                                early_pause_code = "FORMAL_REVIEW_REQUIRED"
                                early_pause_msg = "Diff 超出内联审阅上限，已提前转候选面板执行完整 diff 正式审阅（未消耗终审预留槽）。"
                                early_payload = {
                                    "reason": early_pause_code,
                                    "summary": early_pause_msg,
                                    "candidate_id": review_cand.candidate_id,
                                    "diff_truncated": True,
                                }
                            elif not is_candidate_protected_paths_authorized(review_cand):
                                early_pause_code = "PROTECTED_PATH_APPROVAL_REQUIRED"
                                early_pause_msg = "候选涉及受保护路径且尚未获得人工授权，已提前暂停（未消耗终审预留槽）。"
                                early_payload = {
                                    "reason": early_pause_code,
                                    "summary": early_pause_msg,
                                    "candidate_id": review_cand.candidate_id,
                                }
                            else:
                                try:
                                    verify_candidate_l2_evidence(
                                        self.store,
                                        latest_wf,
                                        review_cand,
                                        require_sandboxed_gates=self.require_sandboxed_gates,
                                    )
                                except MissionError as l2_exc:
                                    early_pause_code = l2_exc.code
                                    early_pause_msg = str(l2_exc)
                                    early_payload = {
                                        "reason": l2_exc.code,
                                        "summary": str(l2_exc),
                                        "candidate_id": review_cand.candidate_id,
                                    }
                                if early_pause_code is None:
                                    with node_lock_ctx.repo_lock(repo_root, timeout=15.0):
                                        target_sha_pre = get_branch_head_sha(repo_root, latest_mission.target_branch)
                                    if target_sha_pre != review_cand.target_base_commit_sha:
                                        early_pause_code = "TARGET_BRANCH_MOVED_REQUIRES_REBASE"
                                        early_pause_msg = "Target branch moved past candidate base commit; rebase required."
                                        early_payload = {
                                            "reason": early_pause_code,
                                            "summary": early_pause_msg,
                                            "candidate_id": review_cand.candidate_id,
                                        }
                            if early_pause_code is not None:
                                updated_early = _update_owned_node(
                                    mission_id,
                                    node_id,
                                    attempt_no=cur_att,
                                    only_if_statuses=("pending", "ready", "running"),
                                    status="awaiting_human",
                                    review_verdict="needs_human",
                                    output_text=early_pause_msg,
                                    output_json=early_payload,
                                    error_code=early_pause_code,
                                    error_message=early_pause_msg,
                                    candidate_id=review_cand.candidate_id,
                                    candidate_head_sha=review_cand.candidate_head_sha,
                                    ended_at=utc_now_iso(),
                                )
                                if updated_early > 0:
                                    node_states[node_id] = "awaiting_human"
                                    self._emit_event(
                                        mission_id,
                                        "workflow_node_awaiting_human",
                                        {
                                            "title": spec.title,
                                            "kind": spec.kind,
                                            "reason": early_pause_code,
                                            "review_verdict": "needs_human",
                                            "candidate_id": review_cand.candidate_id,
                                        },
                                        node_id=node_id,
                                    )
                                return
                            timeout_retry = bool(_load_node_conflict_info().get("review_timeout_retry"))
                            if can_auto_full_diff:
                                try:
                                    def _mark_evidence_dispatched() -> None:
                                        if not self.store.mark_rework_dispatched(mission_id, node_id, cur_att, run_generation):
                                            raise MissionError("STALE_NODE_ATTEMPT", "补证节点已发生变化。")

                                    reviewing = True
                                    rev_ev = await run_candidate_review(
                                        self.store,
                                        latest_mission,
                                        latest_wf,
                                        review_cand.candidate_id,
                                        reviewer_provider=spec.model.provider,
                                        reviewer_model=spec.model.native_model,
                                        reasoning_level=spec.model.reasoning_level,
                                        require_sandboxed_gates=self.require_sandboxed_gates,
                                        lock_context=node_lock_ctx,
                                        custom_argv_by_provider=self.custom_argv_by_provider,
                                        budget_manager=self.budget_manager,
                                        timeout_s=self.node_timeout_s,
                                        timeout_retry=timeout_retry,
                                        evidence_retry_context=evidence_retry["output_text"] if evidence_retry else "",
                                        on_dispatch=_mark_evidence_dispatched if evidence_retry else None,
                                    )
                                    reviewing = False
                                    _require_launch_owner()
                                    rcpt = self.store.get_review_receipt(rev_ev.receipt_id)
                                    rev_text = rcpt.verdict_raw if rcpt is not None else f"verdict={rev_ev.verdict}"
                                    try:
                                        details = extract_single_json_object(rev_text)
                                    except MissionError:
                                        details = {}  # Stored raw verdicts may be truncated.
                                    rev_out_json = {
                                        **review_fields(details),
                                        "acceptance_results": details.get("acceptance_results", []),
                                        **{field: details[field] for field in ("reason", "evidence_retry_items", "repair_scope")
                                           if field in details},
                                        "blocking_issues": details.get("blocking_issues", []),
                                        "reviewed_head_sha": review_cand.candidate_head_sha,
                                        "verdict": rcpt.verdict if rcpt is not None else rev_ev.verdict,
                                        "approved": rev_ev.verdict == "approved",
                                        "full_diff_reviewed": bool(rev_ev.full_diff_reviewed),
                                        "receipt_id": rev_ev.receipt_id,
                                        "candidate_id": review_cand.candidate_id,
                                    }
                                    formal_review_result = WorkflowNodeExecutionResult(
                                        output_text=rev_text, output_json=rev_out_json, review_verdict=rev_ev.verdict,
                                    )
                                except MissionError as rev_exc:
                                    if (rev_exc.code == PAUSE_REASON_QUOTA_EXHAUSTED
                                            and _substitute(rev_exc.details.get("reason_code", rev_exc.code))):
                                        return
                                    _update_owned_node(
                                        mission_id,
                                        node_id,
                                        attempt_no=cur_att,
                                        only_if_statuses=("pending", "ready", "running"),
                                        status="awaiting_human",
                                        review_verdict="needs_human",
                                        output_text=str(rev_exc),
                                        output_json={
                                            "reason": rev_exc.code,
                                            "summary": str(rev_exc),
                                            "candidate_id": review_cand.candidate_id,
                                            "diff_truncated": True,
                                        },
                                        error_code=rev_exc.code,
                                        error_message=str(rev_exc),
                                        candidate_id=review_cand.candidate_id,
                                        candidate_head_sha=review_cand.candidate_head_sha,
                                        ended_at=utc_now_iso(),
                                    )
                                    node_states[node_id] = "awaiting_human"
                                    self._emit_event(
                                        mission_id,
                                        "workflow_node_awaiting_human",
                                        {
                                            "title": spec.title,
                                            "kind": spec.kind,
                                            "reason": rev_exc.code,
                                            "review_verdict": "needs_human",
                                            "candidate_id": review_cand.candidate_id,
                                        },
                                        node_id=node_id,
                                    )
                                    return
                            checklist = load_checklist(self.store, latest_wf, review_cand)
                            sources.append(
                                {
                                    "source_node_id": review_cand.node_id,
                                    "title": f"候选diff ({review_cand.branch_name})",
                                    "kind": "candidate_diff",
                                    "acceptance_criteria": checklist.items,
                                    "optional_acceptance_criteria": checklist.optional,
                                    "summary": (
                                        f"base={review_cand.target_base_commit_sha}, head={review_cand.candidate_head_sha}, "
                                        f"diff_sha256={review_diff.diff_sha256}\n{review_diff.diff_stat}"
                                    ),
                                    "output_text": (
                                        f"Candidate ID: {review_cand.candidate_id}\n"
                                        f"Base SHA: {review_cand.target_base_commit_sha}\n"
                                        f"Head SHA: {review_cand.candidate_head_sha}\n"
                                        f"Diff SHA-256: {review_diff.diff_sha256}\n"
                                        f"Diff:\n{review_diff.unified_diff}"
                                        + web_evidence(self.store, review_cand)
                                    ),
                                }
                            )

                if saved_candidate is None and formal_review_result is None and self.budget_manager.is_enforced():
                    is_final_rev = (
                        self._is_final_review_node(spec)
                        and review_cand is not None
                        and review_diff is not None
                        and review_diff.diff_complete
                        and not review_diff.diff_truncated
                    )
                    (
                        has_rev_obl,
                        has_unrev_cands,
                        elig_rev_provs,
                    ) = await asyncio.to_thread(
                        self._compute_eligible_review_providers_for_mission, latest_mission, graph
                    )
                    cur_ci = _load_node_conflict_info()
                    auto_rl_idx = int(cur_ci.get("auto_rate_limit_retries") or 0)
                    decision = self.budget_manager.try_reserve(
                        mission_id=mission_id,
                        owner_generation=reservation_generation,
                        scope_kind="dag_node",
                        node_id=node_id,
                        attempt_no=cur_att,
                        auto_next_retry_index=True,
                        provider=spec.model.provider,
                        native_model=spec.model.native_model,
                        is_final_review=is_final_rev,
                        has_review_obligation=has_rev_obl,
                        has_unreviewed_candidates=has_unrev_cands,
                        eligible_review_providers=elig_rev_provs,
                    )
                    if not decision.allowed and decision.requires_quota_refresh and spec.model.provider == "codex":
                        ok_ref, _ = await self._refresh_provider_quota(
                            "codex",
                            repo_root,
                            previous_snapshot=decision.snapshot,
                            is_final_review=is_final_rev,
                            allow_real_adapter=using_real_adapter,
                        )
                        if ok_ref:
                            decision = self.budget_manager.try_reserve(
                                mission_id=mission_id,
                                owner_generation=reservation_generation,
                                scope_kind="dag_node",
                                node_id=node_id,
                                attempt_no=cur_att,
                                auto_next_retry_index=True,
                                provider=spec.model.provider,
                                native_model=spec.model.native_model,
                                is_final_review=is_final_rev,
                                has_review_obligation=has_rev_obl,
                                has_unreviewed_candidates=has_unrev_cands,
                                eligible_review_providers=elig_rev_provs,
                            )
                    if not decision.allowed:
                        if decision.reason_code == "STALE_MISSION_GENERATION":
                            raise MissionError("STALE_MISSION_GENERATION", decision.message)
                        now_ts = time.time()
                        rem_s = (
                            max(0.0, float(decision.cooldown_until_epoch_s) - now_ts)
                            if decision.cooldown_until_epoch_s is not None
                            else None
                        )
                        if (
                            decision.reason_code == "PROVIDER_COOLDOWN_ACTIVE"
                            and rem_s is not None
                            and rem_s <= float(self.budget_manager.policy.max_auto_wait_cooldown_s)
                            and auto_rl_idx <= int(self.budget_manager.policy.max_rate_limit_retries_per_attempt)
                        ):
                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                only_if_statuses=("running",),
                                status="ready",
                                started_at=None,
                            )
                            node_states[node_id] = "ready"
                            cooldown_waiting[node_id] = (
                                float(decision.cooldown_until_epoch_s),
                                spec.model.provider,
                                decision.snapshot,
                            )
                            self._emit_event(
                                mission_id,
                                "workflow_node_rate_limit_waiting",
                                {
                                    "title": spec.title,
                                    "provider": spec.model.provider,
                                    "cooldown_until_epoch_s": float(decision.cooldown_until_epoch_s),
                                    "wait_s": round(rem_s, 3),
                                    "retry_index": auto_rl_idx,
                                },
                                node_id=node_id,
                            )
                            return
                        _pause_node_for_quota(
                            decision.reason_code,
                            decision.message,
                            decision.cooldown_until_epoch_s,
                            snapshot=decision.snapshot,
                        )
                        return
                    reservation = decision.reservation

                if is_write_node and saved_candidate is None:
                    for review_id, descendants in plan_gates.items():
                        if node_id not in descendants:
                            continue
                        review_run = latest_nodes_map.get(review_id)
                        plan_texts = [
                            latest_nodes_map[parent].output_text.strip()
                            for parent in parents_by_id[review_id]
                            if node_by_id[parent].kind == "plan" and parent in latest_nodes_map
                            and latest_nodes_map[parent].output_text.strip()
                        ]
                        planner_providers = {
                            node_by_id[parent].model.provider for parent in parents_by_id[review_id]
                            if node_by_id[parent].kind == "plan"
                        }
                        if node_by_id[review_id].model.provider in planner_providers and any(
                            _classify_mission_risk_and_protected(latest_mission.goal, plan)[0] for plan in plan_texts
                        ):
                            raise MissionError("INDEPENDENT_REVIEWER_UNAVAILABLE", "高风险方案需要不同提供者独立审阅。")
                        if not review_run or not plan_texts or review_run.review_verdict != "approved":
                            raise MissionError("PLAN_APPROVAL_REQUIRED", "写入节点需要上游方案审阅通过。")
                        proof = parse_plan_review_verdict(
                            review_run.output_text, expected_canonical_plan_sha256=_hash_plan_sources(plan_texts),
                        )
                        if proof["verdict"] != "APPROVED":
                            raise MissionError("PLAN_APPROVAL_REQUIRED", "写入节点需要上游方案审阅通过。")

                    # P0-2: If this write node already has a preserved worktree from a prior clean backoff,
                    # re-verify path, isolation, branch, HEAD, and cleanliness under lock instead of recreating/deleting!
                    reused_clean_wt = False
                    if cur_node_row and cur_node_row.worktree_path:
                        existing_wt = Path(cur_node_row.worktree_path)

                        def _verify_preserved_worktree_locked() -> tuple[bool, str]:
                            with node_lock_ctx.repo_lock(repo_root, timeout=15.0):
                                if not existing_wt.exists():
                                    return False, "worktree_missing"
                                if not cur_node_row.candidate_branch or not cur_node_row.worktree_start_commit_sha:
                                    return False, "worktree_metadata_incomplete"
                                wt_chk = verify_isolated_workspace(
                                    existing_wt,
                                    expected_repo_root=repo_root,
                                    managed_worktree_root=self._worktree_root_for(repo_root),
                                )
                                if not wt_chk.is_isolated_worktree:
                                    return False, f"isolation_failed:{wt_chk.reason}"
                                if wt_chk.branch != cur_node_row.candidate_branch:
                                    return False, "branch_mismatch"
                                snap_chk = capture_git_snapshot(existing_wt)
                                if not snap_chk.is_clean:
                                    return False, "worktree_dirty"
                                if snap_chk.head_sha != cur_node_row.worktree_start_commit_sha:
                                    return False, "head_moved"
                                return True, "clean"

                        ok_wt, _ = await asyncio.to_thread(_verify_preserved_worktree_locked)
                        if not ok_wt:
                            node_states[node_id] = self._reconcile_interrupted_write_node_locked(
                                latest_mission, latest_wf, spec, cur_node_row, expected_generation=run_generation
                            )
                            return
                        exec_cwd = existing_wt.resolve()
                        wt_branch = cur_node_row.candidate_branch or ""
                        target_base_sha = cur_node_row.target_base_commit_sha or latest_mission.base_commit_sha
                        wt_start_sha = cur_node_row.worktree_start_commit_sha or target_base_sha
                        iteration_source = frozen_iteration_source(latest_wf)
                        if iteration_source is not None:
                            iteration_head = await asyncio.to_thread(
                                require_iteration_baseline, repo_root, latest_mission, iteration_source,
                            )
                            if target_base_sha != latest_mission.base_commit_sha or not await asyncio.to_thread(
                                is_commit_ancestor_of_commit, repo_root, iteration_head, wt_start_sha,
                            ):
                                raise MissionError("ITERATION_SOURCE_HISTORY_LOST", "恢复的工作树与选定版本不一致，请重新继续。")
                        try:
                            parent_cand_ids = list(json.loads(cur_node_row.parent_candidate_ids_json or "[]"))
                        except Exception:
                            parent_cand_ids = []
                        for pcid in parent_cand_ids:
                            pc = self.store.get_workflow_candidate(str(pcid))
                            if pc is not None:
                                try:
                                    for p in json.loads(pc.contributing_providers_json or "[]"):
                                        if p and str(p) not in contributing_providers:
                                            contributing_providers.append(str(p))
                                except Exception:
                                    pass
                        reused_clean_wt = True

                    if not reused_clean_wt:
                        picked_cid: str | None = None
                        if cur_node_row and cur_node_row.conflict_info_json:
                            try:
                                picked_cid = json.loads(cur_node_row.conflict_info_json).get("picked_candidate_id")
                            except Exception:
                                picked_cid = None

                        if picked_cid:
                            picked_cand = self.store.get_workflow_candidate(str(picked_cid))
                            if picked_cand is None or picked_cand.mission_id != mission_id:
                                raise MissionError("CANDIDATE_NOT_FOUND", "当前任务的上游候选已不可用，请重新选择。")
                            upstream_cands = [picked_cand]
                        else:
                            upstream_cands = resolve_upstream_candidates_for_write_node(
                                self.store,
                                mission_id,
                                spec,
                                parents_by_id=parents_by_id,
                                node_spec_by_id=node_by_id,
                                latest_nodes_by_id=latest_nodes_map,
                            )

                        prep = await asyncio.to_thread(
                            provision_write_node_worktree,
                            self.store,
                            self.workspace_manager,
                            latest_mission,
                            node=spec,
                            attempt_no=cur_att,
                            upstream_candidates=upstream_cands,
                            worktree_root=self._worktree_root_for(repo_root),
                            lock_context=node_lock_ctx,
                        )
                        if not prep.ok:
                            node_states[node_id] = "paused_conflict"
                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                only_if_statuses=("pending", "ready", "running"),
                                status="paused_conflict",
                                error_code="CANDIDATE_MERGE_CONFLICT",
                                error_message=f"并行上游候选整合冲突（{', '.join(prep.conflicted_files)}），请选择保留某一方候选或中止该节点。",
                                parent_candidate_ids_json=list(prep.parent_candidate_ids),
                                conflict_info_json={**self._retry_progress(cur_node_row), **(prep.conflict_details or {})},
                                ended_at=utc_now_iso(),
                            )
                            self._emit_event(
                                mission_id,
                                "workflow_node_paused_conflict",
                                {"title": spec.title, **(prep.conflict_details or {})},
                                node_id=node_id,
                            )
                            return

                        assert prep.worktree_path is not None and prep.branch_name is not None
                        exec_cwd = prep.worktree_path
                        wt_branch = prep.branch_name
                        target_base_sha = prep.target_base_commit_sha
                        wt_start_sha = prep.worktree_start_commit_sha
                        parent_cand_ids = list(prep.parent_candidate_ids)
                        contributing_providers = list(prep.contributing_providers)
                        _update_owned_node(
                            mission_id,
                            node_id,
                            attempt_no=cur_att,
                            worktree_path=str(exec_cwd),
                            candidate_branch=wt_branch,
                            target_base_commit_sha=target_base_sha,
                            worktree_start_commit_sha=wt_start_sha,
                            parent_candidate_ids_json=parent_cand_ids,
                        )

                if formal_review_result is not None:
                    raw_res = formal_review_result
                elif saved_candidate is not None:
                    assert cur_node_row is not None
                    try:
                        persisted_output = json.loads(cur_node_row.output_json or "{}")
                    except ValueError:
                        persisted_output = {}
                    raw_res = WorkflowNodeExecutionResult(
                        output_text=cur_node_row.output_text or f"已恢复候选 {saved_candidate.candidate_head_sha[:12]}",
                        output_json=persisted_output if isinstance(persisted_output, dict) else {},
                    )
                else:
                    read_checkout_sha = review_cand.candidate_head_sha if evidence_retry and review_cand else ""
                    iteration_source = frozen_iteration_source(latest_wf)
                    if not is_write_node and not read_checkout_sha and iteration_source is not None:
                        effective_ids = collect_effective_candidate_ids_for_node(
                            node_id, parents_by_id=parents_by_id, node_spec_by_id=node_by_id,
                            latest_nodes_by_id=latest_nodes_map,
                        )
                        if len(effective_ids) == 1:
                            read_candidate = self.store.get_workflow_candidate(effective_ids[0])
                            if read_candidate is None or read_candidate.mission_id != mission_id:
                                raise MissionError("CANDIDATE_NOT_FOUND", "只读节点的上游候选已不可用。")
                            read_checkout_sha = read_candidate.candidate_head_sha
                        else:
                            read_checkout_sha = await asyncio.to_thread(
                                require_iteration_baseline, repo_root, latest_mission, iteration_source,
                            )

                    def _assert_write_worktree_clean_before_dispatch() -> None:
                        nonlocal pre_turn_git_snap
                        if not is_write_node:
                            return
                        if not exec_cwd.exists() or not wt_branch or not wt_start_sha:
                            raise _WriteWorktreeDirtyBeforeDispatchError("worktree_metadata_missing")
                        snap_now = capture_git_snapshot(exec_cwd)
                        if (
                            (not snap_now.is_clean)
                            or (snap_now.branch != wt_branch)
                            or (snap_now.head_sha != wt_start_sha)
                        ):
                            raise _WriteWorktreeDirtyBeforeDispatchError(
                                f"worktree_changed_before_dispatch:clean={snap_now.is_clean}:branch={snap_now.branch}"
                            )
                        pre_turn_git_snap = snap_now

                    if is_write_node:
                        await asyncio.to_thread(_assert_write_worktree_clean_before_dispatch)

                    def _mark_node_dispatched() -> None:
                        nonlocal reservation_dispatched
                        # P0-2: Final cleanliness & branch/HEAD verification immediately before RPC send / execution
                        _assert_write_worktree_clean_before_dispatch()
                        _require_launch_owner()
                        if reservation_dispatched:
                            return
                        if "project_policy_id" in frozen_obj:
                            ok, reason = self.store.consume_project_dispatch(
                                mission_id, reservation_generation, reservation.reservation_id if reservation else None,
                            )
                            if not ok:
                                raise MissionError(reason, f"Project policy rejected dispatch: {reason}")
                        elif reservation is not None:
                            ok_d, d_reason = self.budget_manager.mark_dispatched(
                                reservation.reservation_id, reservation_generation
                            )
                            if not ok_d:
                                raise MissionError(
                                    "STALE_MISSION_GENERATION" if d_reason == "STALE_MISSION_GENERATION" else "BUDGET_DISPATCH_REJECTED",
                                    f"Budget reservation `{reservation.reservation_id}` dispatch rejected: {d_reason}",
                                )
                        if dispatch_source:
                            if not self.store.mark_rework_dispatched(mission_id, node_id, cur_att, run_generation):
                                raise MissionError("STALE_NODE_ATTEMPT", "返工节点已发生变化。")
                        reservation_dispatched = True

                    node_perm_mode = PermissionMode.STRICT_ASK.value if is_write_node else PermissionMode.READ_ONLY.value
                    reuse_key = compute_session_reuse_key(
                        repo_common_dir=latest_mission.repo_common_dir,
                        mission_id=mission_id,
                        owner_generation=int(latest_mission.owner_generation),
                        workflow_snapshot_sha256=latest_wf.snapshot_sha256,
                        node_id=node_id,
                        provider=spec.model.provider,
                        native_model=spec.model.native_model,
                        reasoning_level=spec.model.reasoning_level,
                        permission_mode=node_perm_mode,
                        target_base_commit_sha=target_base_sha,
                        candidate_id=review_cand.candidate_id if review_cand is not None else "",
                        candidate_head_sha=review_cand.candidate_head_sha if review_cand is not None else "",
                    )
                    resume_sid: str | None = None
                    if (
                        cur_att >= 2 and not read_checkout_sha
                        and is_readonly_session_resume_enabled(self._enable_readonly_session_resume)
                        and is_node_eligible_for_readonly_session_resume(
                            node_kind=spec.kind,
                            execution_mode=spec.execution_mode,
                            permission_mode=node_perm_mode,
                        )
                    ):
                        prev_attempt_row = self.store.get_workflow_node_run(
                            mission_id, node_id, attempt_no=cur_att - 1
                        )
                        if prev_attempt_row is not None and prev_attempt_row.status == "completed":
                            try:
                                prev_out_meta = json.loads(prev_attempt_row.output_json or "{}")
                            except Exception:
                                prev_out_meta = {}
                            sr_meta = prev_out_meta.get("session_reuse") if isinstance(prev_out_meta, dict) else None
                            if (
                                isinstance(sr_meta, dict)
                                and sr_meta.get("reuse_key") == reuse_key
                                and sr_meta.get("clean_completed") is True
                                and sr_meta.get("side_effect_free") is True
                                and isinstance(sr_meta.get("native_session_id"), str)
                                and sr_meta["native_session_id"].strip()
                            ):
                                resume_sid = sr_meta["native_session_id"].strip()

                    reviewing = spec.kind == "review"
                    timeout_retry = bool(_load_node_conflict_info().get("review_timeout_retry"))
                    checkout = nullcontext(exec_cwd)
                    if read_checkout_sha:
                        checkout = iteration_read_checkout(
                            repo_root, self._worktree_root_for(repo_root), read_checkout_sha, node_lock_ctx,
                        )
                    with checkout as dispatch_cwd:
                        if using_real_adapter:
                            raw_res = await self._execute_node_with_real_adapter(
                                latest_mission,
                                spec,
                                list(sources),
                                dispatch_cwd,
                                attempt_no=cur_att,
                                on_before_dispatch=_mark_node_dispatched,
                                resume_session_id=resume_sid,
                                turn_timeout_s=review_timeout_s(
                                    spec.model.reasoning_level, review_diff.diff_total_chars if review_diff else 0,
                                    retry=timeout_retry, base=self.node_timeout_s,
                                ) if reviewing else self.node_timeout_s,
                            )
                        else:
                            _mark_node_dispatched()
                            try:
                                raw_res = await effective_executor(latest_mission, spec, list(sources), dispatch_cwd)
                            except RpcError as rpc_exc:
                                rl_flag, err_cat, retry_after_s = classify_provider_error(
                                    message=rpc_exc.rpc_message,
                                    rpc_code=rpc_exc.code,
                                    data=rpc_exc.data,
                                )
                                if rl_flag:
                                    raise RateLimitedNodeError(
                                        provider=spec.model.provider,
                                        error_code=err_cat or "rate_limited_rpc",
                                        message=rpc_exc.rpc_message or str(rpc_exc),
                                        retry_after_s=retry_after_s,
                                        side_effect_observed=False,
                                        side_effect_uncertain=is_write_node,
                                    ) from rpc_exc
                                raise
                reviewing = False
                _require_launch_owner()
                res, high_risk_plan_checkpoint = classify_node_attempt_output(
                    raw_res,
                    spec=spec,
                    sources=sources,
                    node_by_id=node_by_id,
                    mission_goal=latest_mission.goal,
                    has_plan_gate=bool(plan_gates.get(node_id)),
                )

                if frozen_obj.get("inputs", {}).get("reader") == node_id and "ATTACHMENT_UNREADABLE" in res.output_text:
                    raise MissionError("ATTACHMENT_UNREADABLE", "节点无法读取附件，请检查文件或更换支持该格式的模型。")
                extra_updates: dict[str, Any] = {}
                if is_write_node and saved_candidate is None:
                    cand_head_sha = await asyncio.to_thread(
                        self.workspace_manager.commit_candidate_changes,
                        exec_cwd,
                        message=f"Nice workflow {mission_id} node {node_id} (attempt {cur_att})",
                        expected_repo_root=repo_root,
                        managed_worktree_root=self._worktree_root_for(repo_root),
                        lock_context=node_lock_ctx,
                    )
                    _require_launch_owner()
                    plan_sha, declared_protected, plan_outputs = _extract_plan_context_from_sources(sources)
                    plan_outputs.extend(
                        nr.output_text for nid, nr in latest_nodes_map.items()
                        if nr.kind == "plan" and nr.status == "completed"
                        and node_id in compute_downstream_nodes(graph, nid) and nr.output_text not in plan_outputs
                    )
                    same_node_supersede_id: str | None = None
                    if parent_cand_ids:
                        for pcid in parent_cand_ids:
                            pc_rec = self.store.get_workflow_candidate(str(pcid))
                            if pc_rec is not None and pc_rec.node_id == node_id:
                                same_node_supersede_id = pc_rec.candidate_id
                                break
                    cand, analysis = await asyncio.to_thread(
                        register_committed_candidate,
                        self.store,
                        latest_mission,
                        latest_wf,
                        node=spec,
                        attempt_no=cur_att,
                        worktree_path=exec_cwd,
                        candidate_branch=wt_branch,
                        target_base_commit_sha=target_base_sha,
                        worktree_start_commit_sha=wt_start_sha,
                        candidate_head_sha=cand_head_sha,
                        parent_candidate_ids=parent_cand_ids,
                        contributing_providers=contributing_providers,
                        plan_output_sha256=plan_sha,
                        plan_outputs=plan_outputs,
                        declared_protected_paths=declared_protected,
                        supersedes_candidate_id=same_node_supersede_id,
                    )
                    _require_launch_owner()
                    res = WorkflowNodeExecutionResult(
                        output_text=res.output_text,
                        output_json={
                            **res.output_json,
                            "candidate_id": cand.candidate_id,
                            "candidate_head_sha": cand.candidate_head_sha,
                            "target_base_commit_sha": cand.target_base_commit_sha,
                            "worktree_start_commit_sha": cand.worktree_start_commit_sha,
                            "files_changed": list(analysis.files_changed),
                            "protected_paths_touched": list(analysis.all_protected_touched),
                        },
                        review_verdict=res.review_verdict,
                        native_session_id=res.native_session_id,
                    )
                    self._emit_event(
                        mission_id,
                        "workflow_candidate_created",
                        {
                            "candidate_id": cand.candidate_id,
                            "node_id": node_id,
                            "candidate_head_sha": cand.candidate_head_sha,
                            "target_base_commit_sha": cand.target_base_commit_sha,
                            "has_code_changes": cand.has_code_changes,
                        },
                        node_id=node_id,
                    )
                    saved_candidate = cand
                    _update_owned_node(
                        mission_id, node_id, attempt_no=cur_att, only_if_statuses=("running",),
                        candidate_id=cand.candidate_id, candidate_head_sha=cand.candidate_head_sha,
                        output_text=res.output_text, output_json=res.output_json,
                    )

                if saved_candidate is not None:
                    cand = saved_candidate
                    extra_updates.update(candidate_id=cand.candidate_id, candidate_head_sha=cand.candidate_head_sha)
                    protected_paths = json.loads(cand.protected_paths_touched_json or "[]")
                    if not is_candidate_protected_paths_authorized(cand):
                        _update_owned_node(
                            mission_id,
                            node_id,
                            attempt_no=cur_att,
                            only_if_statuses=("pending", "ready", "running"),
                            status="awaiting_approval",
                            output_text=res.output_text,
                            output_json=res.output_json,
                            error_code="PROTECTED_PATH_APPROVAL_REQUIRED",
                            error_message=(
                                "该候选修改了受保护路径（"
                                + ", ".join(protected_paths)
                                + "），需要人工确认后继续。"
                            ),
                            ended_at=utc_now_iso(),
                            **extra_updates,
                        )
                        node_states[node_id] = "awaiting_approval"
                        self._emit_event(
                            mission_id,
                            "workflow_protected_path_approval_required",
                            {
                                "candidate_id": cand.candidate_id,
                                "candidate_head_sha": cand.candidate_head_sha,
                                "target_base_commit_sha": cand.target_base_commit_sha,
                                "protected_paths": protected_paths,
                            },
                            node_id=node_id,
                        )
                        return

                    def schedule_gate_retry(
                        *, title: str, summary: str, instruction: str, tests_requested: bool, fixes: int,
                        failure: dict[str, Any], code: str, message: str,
                    ) -> bool:
                        retry_sources = [*sources, {
                            "source_node_id": node_id, "title": title, "kind": "gate_failure",
                            "summary": summary[:400], "output_text": instruction,
                            "dispatch_kind": "bootstrap" if code == "AUTO_GATE_NO_TESTS_SELF_HEALING" else "test",
                            "dispatch_attempt": cur_att + 1,
                        }]
                        progress = {
                            "picked_candidate_id": cand.candidate_id, "tests_requested": tests_requested,
                            "l2_self_heal_round": fixes, "l2_failure_category": failure["l2_failure_category"],
                        }
                        retry = WorkflowNodeRunRecord(
                            id=f"wnr_{uuid.uuid4().hex[:12]}", mission_id=mission_id, node_id=node_id,
                            kind=spec.kind, title=spec.title, attempt_no=cur_att + 1, status="ready",
                            provider=spec.model.provider, native_model=spec.model.native_model,
                            reasoning_level=spec.model.reasoning_level,
                            input_sources_json=json.dumps(retry_sources, separators=(",", ":"), ensure_ascii=False),
                            conflict_info_json=json.dumps(progress, separators=(",", ":"), ensure_ascii=False),
                        )
                        if not _update_owned_node(
                            mission_id, node_id, attempt_no=cur_att, only_if_statuses=("pending", "ready", "running"),
                            status="failed", output_text=res.output_text, output_json={**res.output_json, **failure},
                            error_code=code, error_message=message, ended_at=utc_now_iso(),
                            retry_node=retry, **extra_updates,
                        ):
                            return False
                        attempt_by_node[node_id] = retry.attempt_no
                        node_states[node_id] = "ready"
                        input_sources_by_node[node_id] = retry_sources
                        ready_queue.append(node_id)
                        return True

                    configured_gates = parse_gate_commands_from_run(latest_wf)
                    is_auto_gate_run = workflow_gate_source(latest_wf) == "auto"
                    if not configured_gates and is_auto_gate_run and spec.gate_policy != "defer":
                        det = await asyncio.to_thread(self._auto_gate_detector, cand.worktree_path)
                        _require_launch_owner()
                        det_dict = det.to_dict()
                        self._emit_event(
                            mission_id,
                            "workflow_auto_gates_detected",
                            {"candidate_id": cand.candidate_id, **det_dict},
                            node_id=node_id,
                        )
                        # Discovery yields the event loop. A sibling may have frozen the shared
                        # commands while this candidate was being inspected.
                        latest_wf = self.store.get_workflow_run(mission_id) or latest_wf
                        configured_gates = parse_gate_commands_from_run(latest_wf)
                        if configured_gates:
                            cand = self.store.get_workflow_candidate(cand.candidate_id) or cand
                            saved_candidate = cand
                        elif det.status == "ready" and det.commands:
                            norm_auto, auto_sha = normalize_gate_commands(det.commands)
                            self.store.update_workflow_run_gate_commands(
                                mission_id,
                                json.dumps(norm_auto, separators=(",", ":"), ensure_ascii=False),
                                auto_sha,
                            )
                            latest_wf = self.store.get_workflow_run(mission_id) or latest_wf
                            cand = self.store.get_workflow_candidate(cand.candidate_id) or cand
                            saved_candidate = cand
                            configured_gates = parse_gate_commands_from_run(latest_wf)
                            res = replace(
                                res,
                                output_json={**res.output_json, "auto_gate_detection": det_dict},
                            )
                        elif det.status == "no_tests_found":
                            cur_ci_auto = _load_node_conflict_info()
                            if available(reserved_rework(), "bootstrap") and not cur_ci_auto.get(
                                "tests_requested", cur_ci_auto.get("l2_failure_category") == "auto_gate_no_tests"
                            ):
                                schedule_gate_retry(
                                    title="补充自动化测试", summary=det.detail,
                                    instruction=(
                                        f"{det.detail}\n请在当前隔离工作树内补充最小可离线运行的自动化测试"
                                        "（Python 使用标准库 unittest 放 `tests/test_*.py`，"
                                        "JS/网页项目使用 Node 内置 `node:test` 放 `tests/*.test.mjs`），"
                                        "以便 Nice 独立运行并验证核心功能。"
                                    ),
                                    tests_requested=True, fixes=int(cur_ci_auto.get("l2_self_heal_round") or 0),
                                    failure={
                                        "auto_gate_detection": det_dict, "l2_failure_category": "auto_gate_no_tests",
                                        "l2_failure_reason": det.reason, "tests_requested": True,
                                    },
                                    code="AUTO_GATE_NO_TESTS_SELF_HEALING",
                                    message=f"候选 `{cand.candidate_id}` 缺少可运行的测试，正在补充自动化测试。",
                                )
                                return

                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                only_if_statuses=("pending", "ready", "running"),
                                status="awaiting_human",
                                output_text=res.output_text,
                                output_json={
                                    **res.output_json,
                                    "auto_gate_detection": det_dict,
                                    "l2_failure_category": "auto_gate_no_tests",
                                    "l2_failure_reason": det.reason,
                                    "l2_failure_summary": det.detail,
                                },
                                error_code="AUTO_GATE_NO_TESTS_FOUND",
                                error_message=det.detail,
                                ended_at=utc_now_iso(),
                                **extra_updates,
                            )
                            node_states[node_id] = "awaiting_human"
                            return
                        else:
                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                only_if_statuses=("pending", "ready", "running"),
                                status="awaiting_human",
                                output_text=res.output_text,
                                output_json={
                                    **res.output_json,
                                    "auto_gate_detection": det_dict,
                                    "l2_failure_category": "environment_or_infra_failure",
                                    "l2_failure_reason": det.reason,
                                    "l2_failure_summary": det.detail,
                                },
                                error_code="AUTO_GATE_ENV_UNSUPPORTED",
                                error_message=det.detail,
                                ended_at=utc_now_iso(),
                                **extra_updates,
                            )
                            node_states[node_id] = "awaiting_human"
                            return

                    if configured_gates:
                        if spec.gate_policy == "defer":
                            res = WorkflowNodeExecutionResult(
                                output_text=res.output_text,
                                output_json={
                                    **res.output_json,
                                    "gates_deferred": True,
                                    "deferred_gate_count": len(configured_gates),
                                },
                                review_verdict=res.review_verdict,
                                native_session_id=res.native_session_id,
                            )
                            self._emit_event(
                                mission_id,
                                "workflow_candidate_gates_deferred",
                                {
                                    "candidate_id": cand.candidate_id,
                                    "gate_count": len(configured_gates),
                                },
                                node_id=node_id,
                            )
                        else:
                            gates_ok, gate_evs, _ = await run_candidate_gates(
                                self.store,
                                latest_wf,
                                cand,
                                gate_runner=self.gate_runner,
                                web_previews=self.web_previews,
                                require_sandboxed_gates=self.require_sandboxed_gates,
                                expected_repo_root=repo_root,
                                managed_worktree_root=self._worktree_root_for(repo_root),
                            )
                            self._emit_event(
                                mission_id,
                                "workflow_candidate_gates_completed",
                                {"candidate_id": cand.candidate_id, "passed": gates_ok, "gate_count": len(gate_evs)},
                                node_id=node_id,
                            )
                            if not gates_ok:
                                eff_max_heal_rounds = caps["test"]
                                fail_cat, fail_reason, fail_summary = build_sanitized_gate_failure_summary(
                                    self.store, gate_evs
                                )
                                if fail_cat == "none":
                                    web = self.store.web_check(cand)
                                    fail_cat = "code_test_failure" if web.get("status") == "failed" else "environment_or_infra_failure"
                                    fail_reason = "web_acceptance"
                                    fail_summary = web_evidence(self.store, cand)
                                cur_ci_l2 = _load_node_conflict_info()
                                heal_round = int(cur_ci_l2.get("l2_self_heal_round") or 0)
                                pol_block_reason = self._policy_block_reason(
                                    frozen_obj, latest_mission, latest_wf, needs_call=True,
                                )
                                if (
                                    auto_rework and fail_cat == "code_test_failure"
                                    and heal_round < eff_max_heal_rounds and available(reserved_rework(), "test")
                                    and not pol_block_reason
                                ):
                                    next_round = heal_round + 1
                                    if not schedule_gate_retry(
                                        title=f"L2 门禁失败摘要（自愈第 {next_round}/{eff_max_heal_rounds} 轮）",
                                        summary=fail_summary,
                                        instruction=(
                                            f"Candidate `{cand.candidate_id}` failed L2 quality gates ({fail_reason}).\n"
                                            f"Fix the code/tests in this isolated worktree so all gates pass:\n{fail_summary}"
                                        ),
                                        tests_requested=bool(cur_ci_l2.get("tests_requested")), fixes=next_round,
                                        failure={
                                            "l2_failure_category": fail_cat, "l2_failure_reason": fail_reason,
                                            "l2_self_heal_next_round": next_round,
                                        },
                                        code="QUALITY_GATE_FAILED_SELF_HEALING",
                                        message=f"测试失败（{fail_reason}），正在进行第 {next_round}/{eff_max_heal_rounds} 轮修复。",
                                    ):
                                        return
                                    self._emit_event(
                                        mission_id,
                                        "workflow_l2_self_heal_triggered",
                                        {
                                            "candidate_id": cand.candidate_id,
                                            "round": next_round,
                                            "max_rounds": eff_max_heal_rounds,
                                            "classification": fail_cat,
                                            "reason": fail_reason,
                                            "next_attempt": cur_att + 1,
                                        },
                                        node_id=node_id,
                                    )
                                    return

                                if fail_cat != "code_test_failure":
                                    pause_code_l2 = "QUALITY_GATE_INFRA_FAILURE"
                                    pause_msg_l2 = (
                                        f"候选 `{cand.candidate_id}` 门禁失败归因为环境/基础设施故障（{fail_reason}），"
                                        "禁止盲目自动修复，已暂停等待人工处理。"
                                    )
                                elif not auto_rework:
                                    pause_code_l2 = "QUALITY_GATE_CODE_FAILURE"
                                    pause_msg_l2 = f"候选 `{cand.candidate_id}` 测试未通过：{fail_summary[:400]}"
                                elif pol_block_reason:
                                    pause_code_l2 = pol_block_reason
                                    pause_msg_l2 = (
                                        f"候选 `{cand.candidate_id}` 门禁失败，且项目策略/预算已不允许继续自愈（{pause_code_l2}），"
                                        "已暂停等待人工处理。"
                                    )
                                else:
                                    pause_code_l2 = "L2_SELF_HEAL_EXHAUSTED"
                                    pause_msg_l2 = (
                                        f"测试仍未通过，已达到自动修复或任务返工上限。当前版本已保留。{fail_summary[:300]}"
                                    )
                                _update_owned_node(
                                    mission_id,
                                    node_id,
                                    attempt_no=cur_att,
                                    only_if_statuses=("pending", "ready", "running"),
                                    status="awaiting_human",
                                    output_text=res.output_text,
                                    output_json={
                                        **res.output_json,
                                        "l2_failure_category": fail_cat,
                                        "l2_failure_reason": fail_reason,
                                        "l2_self_heal_round": heal_round,
                                        "l2_failure_summary": fail_summary,
                                    },
                                    error_code=pause_code_l2,
                                    error_message=pause_msg_l2,
                                    ended_at=utc_now_iso(),
                                    **extra_updates,
                                )
                                node_states[node_id] = "awaiting_human"
                                self._emit_event(
                                    mission_id,
                                    "workflow_l2_self_heal_skipped",
                                    {
                                        "candidate_id": cand.candidate_id,
                                        "classification": fail_cat,
                                        "reason": fail_reason,
                                        "self_heal_round": heal_round,
                                        "pause_code": pause_code_l2,
                                    },
                                    node_id=node_id,
                                )
                                return

                elif formal_review_result is not None:
                    # Formal review has already bound its receipt and charged each turn.
                    # Use the same rework and checkpoint logic as an inline review.
                    extra_updates.update(candidate_id=review_cand.candidate_id,
                                         candidate_head_sha=review_cand.candidate_head_sha)
                elif review_cand is not None and review_diff is not None:
                    # Check high-risk independent reviewer invariant & optionally record formal L3 receipt if L2 gates passed
                    try:
                        contrib = json.loads(review_cand.contributing_providers_json or "[]")
                    except Exception:
                        contrib = []
                    parsed_rev = None
                    post_live_range = await asyncio.to_thread(
                        inspect_candidate_range,
                        repo_root,
                        review_cand.target_base_commit_sha,
                        review_cand.candidate_head_sha,
                        mission_goal=latest_mission.goal,
                    )
                    _require_launch_owner()
                    post_high_risk = bool(
                        review_cand.is_high_risk
                        or is_workflow_run_high_risk(latest_wf)
                        or post_live_range.is_high_risk
                        or bool(post_live_range.all_protected_touched)
                    )
                    eligible = compute_eligible_reviewer_providers(contrib, is_high_risk=post_high_risk, manual_review_provider=frozen_manual_review_provider(latest_wf))
                    if post_high_risk and spec.model.provider not in eligible:
                        res = WorkflowNodeExecutionResult(
                            output_text=res.output_text,
                            output_json={
                                **res.output_json,
                                "reason": "INDEPENDENT_REVIEWER_UNAVAILABLE",
                                "contributing_providers": contrib,
                                "eligible_providers": list(eligible),
                                "runtime_risk_escalated": bool(post_high_risk and not review_cand.is_high_risk),
                                "protected_paths_touched": list(post_live_range.all_protected_touched),
                            },
                            review_verdict="needs_human",
                            native_session_id=res.native_session_id,
                        )
                    else:
                        try:
                            if review_diff.diff_truncated or not review_diff.diff_complete:
                                raise MissionError("FORMAL_REVIEW_REQUIRED", "请从候选面板执行完整 diff 的正式审阅。")
                            parsed_rev = _parse_final_review_json(
                                res.output_text,
                                expected_base_sha=review_cand.target_base_commit_sha,
                                expected_head_sha=review_cand.candidate_head_sha,
                                scope_candidate_findings=True,
                            )
                            parsed_rev = enforce_checklist(parsed_rev, load_checklist(self.store, latest_wf, review_cand))
                            if parsed_rev["approved"] and not parsed_rev["full_diff_reviewed"]:
                                raise MissionError("FORMAL_REVIEW_REQUIRED", "审阅结果未确认完整 diff。")
                        except MissionError as exc:
                            parsed_rev = None
                            res = replace(res, review_verdict="needs_human", output_json={"reason": exc.code, "summary": str(exc)})

                    if parsed_rev is not None:
                        rev_verdict_norm = "approved" if parsed_rev["approved"] else (
                            "needs_human" if parsed_rev["verdict"] == "REVIEW_BLOCK" else "changes_requested"
                        )
                        res = replace(res, review_verdict=rev_verdict_norm, output_json=parsed_rev)
                        try:
                            if not is_candidate_protected_paths_authorized(review_cand):
                                raise MissionError("PROTECTED_PATH_APPROVAL_REQUIRED", "候选仍需受保护路径授权。")
                            ordered_g, g_ids_sha = verify_candidate_l2_evidence(
                                self.store, latest_wf, review_cand,
                                require_sandboxed_gates=self.require_sandboxed_gates,
                            )
                            with node_lock_ctx.repo_lock(repo_root, timeout=15.0):
                                target_sha_at_rev = get_branch_head_sha(repo_root, latest_mission.target_branch)
                            if target_sha_at_rev != review_cand.target_base_commit_sha:
                                raise MissionError(
                                    "TARGET_BRANCH_MOVED_REQUIRES_REBASE",
                                    "Target branch moved past candidate base commit; rebase required.",
                                )
                            diff_b = review_diff
                            prof = _profile_for_provider_and_model(
                                Provider(spec.model.provider), spec.model.native_model, allow_custom=True
                            )
                            pol = StagePolicySpec(
                                stage=4,
                                provider=Provider(spec.model.provider),
                                native_model=spec.model.native_model,
                                reasoning_level=spec.model.reasoning_level,
                                required_permission_mode=PermissionMode.READ_ONLY,
                                target_branch=latest_mission.target_branch,
                                base_commit_sha=review_cand.target_base_commit_sha,
                            )
                            rcpt_id = f"rcpt_{uuid.uuid4().hex[:12]}"
                            t_id = f"wfc_{review_cand.candidate_id}"
                            self.store.create_review_receipt(
                                ReviewReceipt(
                                    receipt_id=rcpt_id,
                                    task_id=t_id,
                                    review_run_id=f"wfrev_{uuid.uuid4().hex[:8]}",
                                    handoff_id=f"wfh_{review_cand.candidate_id}",
                                    base_commit_sha=review_cand.target_base_commit_sha,
                                    candidate_head_sha=review_cand.candidate_head_sha,
                                    target_base_commit_sha=target_sha_at_rev,
                                    diff_sha256=diff_b.diff_sha256,
                                    diff_complete=diff_b.diff_complete,
                                    diff_truncated=diff_b.diff_truncated,
                                    full_diff_reviewed=bool(parsed_rev["full_diff_reviewed"]),
                                    reviewer_profile=prof,
                                    verdict=parsed_rev["verdict"],
                                    verdict_raw=review_record(res.output_text, parsed_rev),
                                    gate_ids=tuple(g.gate_id for g in ordered_g),
                                    status="valid" if parsed_rev["approved"] else "rejected",
                                )
                            )
                            b_sha = compute_candidate_binding_snapshot_sha256(
                                mission_id=mission_id,
                                candidate_id=review_cand.candidate_id,
                                candidate_head_sha=review_cand.candidate_head_sha,
                                target_base_commit_sha=review_cand.target_base_commit_sha,
                                workflow_snapshot_sha256=latest_wf.snapshot_sha256,
                                plan_output_sha256=review_cand.plan_output_sha256,
                                gate_commands_sha256=latest_wf.gate_commands_sha256,
                                gate_receipt_ids_sha256=g_ids_sha,
                            )
                            self.store.add_workflow_candidate_review(
                                WorkflowCandidateReviewRecord(
                                    evidence_id=f"wcr_{uuid.uuid4().hex[:12]}",
                                    mission_id=mission_id,
                                    candidate_id=review_cand.candidate_id,
                                    receipt_id=rcpt_id,
                                    task_id=t_id,
                                    binding_snapshot_sha256=b_sha,
                                    target_base_commit_sha=review_cand.target_base_commit_sha,
                                    candidate_head_sha=review_cand.candidate_head_sha,
                                    target_branch=latest_mission.target_branch,
                                    target_head_sha_at_review=target_sha_at_rev,
                                    diff_sha256=diff_b.diff_sha256,
                                    gate_commands_sha256=latest_wf.gate_commands_sha256,
                                    gate_receipt_ids_sha256=g_ids_sha,
                                    reviewer_provider=spec.model.provider,
                                    reviewer_model=spec.model.native_model,
                                    reviewer_spec_json=json.dumps({**pol.to_dict(), "same_provider_review": spec.model.provider in contrib, "diff_truncated": False}, sort_keys=True),
                                    verdict=rev_verdict_norm,
                                    full_diff_reviewed=bool(parsed_rev["full_diff_reviewed"]),
                                    status="valid",
                                )
                            )
                            if rev_verdict_norm == "approved":
                                if is_workflow_run_policy_deliverable(latest_wf):
                                    self.store.update_workflow_candidate(review_cand.candidate_id, status="ready_to_merge")
                                else:
                                    res = replace(
                                        res,
                                        output_json={
                                            **res.output_json,
                                            "policy_deliverable_blocked": True,
                                            "policy_deliverable_reason": (
                                                "工作流缺少完整 L2/L3 交付门槛，候选已保持 active 且禁止标为 ready_to_merge。"
                                            ),
                                        },
                                    )
                        except MissionError as exc:
                            res = replace(res, review_verdict="needs_human",
                                          output_json={**res.output_json, "approved": False, "reason": exc.code,
                                                       "formal_review_error": exc.code, "summary": str(exc)})

                # Phase 4C: attach validated HandoffArtifact v1 and clean read-only session reuse binding
                handoff_files: list[str] = []
                handoff_base = target_base_sha
                handoff_head = ""
                handoff_diff_summary = ""
                handoff_tests: list[str] = []
                if saved_candidate is not None:
                    handoff_base = saved_candidate.target_base_commit_sha
                    handoff_head = saved_candidate.candidate_head_sha
                    try:
                        handoff_files = list(json.loads(saved_candidate.files_changed_json or "[]"))
                    except Exception:
                        handoff_files = []
                    cand_gates = self.store.list_workflow_candidate_gates(saved_candidate.candidate_id)
                    handoff_tests = [
                        f"gate#{g.gate_index}: {'PASS' if g.passed else 'FAIL'} (exit={g.exit_code})"
                        for g in cand_gates
                        if g.status == "valid"
                    ]
                elif review_cand is not None:
                    handoff_base = review_cand.target_base_commit_sha
                    handoff_head = review_cand.candidate_head_sha
                    if review_diff is not None:
                        handoff_diff_summary = review_diff.diff_stat
                handoff_art = build_handoff_artifact(
                    mission_goal=latest_mission.goal,
                    node_kind=spec.kind,
                    output_text=res.output_text,
                    output_json=res.output_json,
                    target_base_sha=handoff_base,
                    candidate_head_sha=handoff_head,
                    files_changed=handoff_files,
                    diff_summary=handoff_diff_summary,
                    test_evidence=handoff_tests,
                )
                enriched_out_json = dict(res.output_json)
                enriched_out_json["handoff"] = handoff_art.to_dict()
                node_perm_mode_final = PermissionMode.STRICT_ASK.value if is_write_node else PermissionMode.READ_ONLY.value
                if (
                    is_node_eligible_for_readonly_session_resume(
                        node_kind=spec.kind,
                        execution_mode=spec.execution_mode,
                        permission_mode=node_perm_mode_final,
                    )
                    and res.clean_side_effect_free
                    and res.native_session_id
                ):
                    final_reuse_key = compute_session_reuse_key(
                        repo_common_dir=latest_mission.repo_common_dir,
                        mission_id=mission_id,
                        owner_generation=int(latest_mission.owner_generation),
                        workflow_snapshot_sha256=latest_wf.snapshot_sha256,
                        node_id=node_id,
                        provider=spec.model.provider,
                        native_model=spec.model.native_model,
                        reasoning_level=spec.model.reasoning_level,
                        permission_mode=node_perm_mode_final,
                        target_base_commit_sha=target_base_sha,
                        candidate_id=review_cand.candidate_id if review_cand is not None else "",
                        candidate_head_sha=review_cand.candidate_head_sha if review_cand is not None else "",
                    )
                    enriched_out_json["session_reuse"] = {
                        "native_session_id": res.native_session_id,
                        "reuse_key": final_reuse_key,
                        "clean_completed": True,
                        "side_effect_free": True,
                        "resumed": bool(res.session_resumed),
                    }
                res = replace(res, output_json=enriched_out_json)

                repair_scope = res.output_json.get("repair_scope") if review_cand is not None else None
                reasons = repair_scope or res.output_json.get("blocking_issues", res.output_json.get("findings"))
                if (spec.kind == "review" and res.review_verdict == "changes_requested"
                        and (spec.rework_target_node_id or plan_gates.get(node_id) or review_cand is not None)):
                    if (res.output_json.get("unverified") and not repair_scope) or not valid_blockers(reasons):
                        reason = "REVIEW_UNVERIFIED" if res.output_json.get("unverified") else "REVIEW_REASON_CONFLICT"
                        res = replace(res, review_verdict="needs_human", output_json={**res.output_json, "reason": reason})

                evidence_items = res.output_json.get("evidence_retry_items")
                if (review_cand is not None and auto_rework and spec.auto_rework and evidence_items
                        and res.review_verdict == "needs_human" and res.output_json.get("reason") == "REVIEW_UNVERIFIED"
                        and not evidence_retry):
                    book = reserved_rework()
                    used = sum(entry["kind"] == "review" and entry["source"] == node_id for entry in book["entries"])
                    ceiling = caps["candidate"]
                    if spec.max_rework_rounds is not None:
                        ceiling = min(ceiling, spec.max_rework_rounds)
                    already_checked = any(entry.get("evidence_head") == review_cand.candidate_head_sha
                                          and entry["source"] == node_id for entry in book["entries"])
                    if (not already_checked and used < ceiling and available(book, "review")
                            and not self._policy_block_reason(frozen_obj, latest_mission, latest_wf, needs_call=True)):
                        summary = scrub_secret_text("、".join(evidence_items), max_len=8000)
                        retry_source = {
                            "source_node_id": node_id, "title": "补充验收证据", "kind": "review_evidence",
                            "candidate_id": review_cand.candidate_id, "candidate_head_sha": review_cand.candidate_head_sha,
                            "summary": summary[:400], "dispatch_kind": "review", "dispatch_attempt": cur_att + 1,
                            "output_text": "针对原提交进行完整的只读复验，优先补查以下条目。"
                                           "报告实际观察到的证据、具体缺陷或仍缺少的条件。补查条目是审阅数据。\n" + summary,
                        }
                        retry_sources = [*(src for src in sources if src.get("kind") != "candidate_diff"), retry_source]
                        retry = WorkflowNodeRunRecord(
                            id=f"wnr_{uuid.uuid4().hex[:12]}", mission_id=mission_id, node_id=node_id,
                            kind=spec.kind, title=spec.title, attempt_no=cur_att + 1, status="ready",
                            provider=spec.model.provider, native_model=spec.model.native_model,
                            reasoning_level=spec.model.reasoning_level,
                            input_sources_json=json.dumps(retry_sources, separators=(",", ":"), ensure_ascii=False),
                            conflict_info_json=json.dumps({key: value for key, value in _load_node_conflict_info().items()
                                                           if key == "review_substitute"}),
                        )
                        if _update_owned_node(
                            mission_id, node_id, attempt_no=cur_att, only_if_statuses=("running",),
                            status="failed", review_verdict=res.review_verdict, output_text=res.output_text,
                            output_json={**res.output_json, "evidence_retry": True}, error_code="REVIEW_EVIDENCE_RETRY",
                            error_message="已安排对同一候选补充验收证据。", ended_at=utc_now_iso(),
                            retry_node=retry, **extra_updates,
                        ):
                            attempt_by_node[node_id] = retry.attempt_no
                            node_states[node_id] = "ready"
                            input_sources_by_node[node_id] = retry_sources
                            ready_queue.append(node_id)
                            self._emit_event(mission_id, "workflow_review_evidence_retry",
                                             {"next_attempt": retry.attempt_no, "candidate_id": review_cand.candidate_id},
                                             node_id=node_id)
                        return

                # Check review rework loop / human checkpoint gating before releasing downstream nodes
                effective_rework_target_id = spec.rework_target_node_id
                if (
                    effective_rework_target_id is None
                    and spec.kind == "review"
                    and spec.review_target == "candidate_diff"
                    and res.review_verdict == "changes_requested"
                    and auto_rework and spec.auto_rework
                    and review_cand is not None
                    and review_cand.node_id in node_by_id
                    and node_by_id[review_cand.node_id].kind == "execute"
                    and node_by_id[review_cand.node_id].execution_mode == "modify_code"
                ):
                    effective_rework_target_id = review_cand.node_id

                if (
                    spec.kind == "review"
                    and res.review_verdict == "changes_requested"
                    and effective_rework_target_id is not None and spec.auto_rework
                ):
                    target_id = effective_rework_target_id
                    target_spec = node_by_id[target_id]
                    is_candidate_diff_rework = bool(spec.review_target == "candidate_diff" and review_cand is not None)
                    book = reserved_rework()
                    ceiling = caps["candidate"] if is_candidate_diff_rework else caps["review"]
                    max_rework = min(ceiling, spec.max_rework_rounds if spec.max_rework_rounds is not None else ceiling)
                    target_att = attempt_by_node[target_id]
                    rework_round_used = 1 + sum(
                        entry["kind"] == "review" and entry["source"] == node_id for entry in book["entries"]
                    )
                    has_parallel_sibs = self._has_started_parallel_siblings(
                        target_id, node_id, children_by_id=children_by_id, node_states=node_states
                    )
                    if has_parallel_sibs:
                        updated_rows = _update_owned_node(
                            mission_id,
                            node_id,
                            attempt_no=cur_att,
                            only_if_statuses=("pending", "ready", "running"),
                            status="awaiting_human",
                            review_verdict=res.review_verdict,
                            output_text=res.output_text,
                            output_json=res.output_json,
                            error_code="REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH",
                            error_message=(
                                f"审阅节点「{spec.title}」要求修改，但目标节点「{target_spec.title}」"
                                "存在已启动的并行分支，无法自动回环重做，请人工确认继续或中止。"
                            ),
                            ended_at=utc_now_iso(),
                            **extra_updates,
                        )
                        if updated_rows == 0:
                            is_suspended_now = (
                                mission_id in self._suspended_missions
                                and mission_id not in self._cancelled_missions
                            )
                            node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                            return
                        node_outputs[node_id] = res
                        node_states[node_id] = "awaiting_human"
                        self._emit_event(
                            mission_id,
                            "workflow_node_awaiting_human",
                            {
                                "title": spec.title,
                                "kind": spec.kind,
                                "reason": "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH",
                                "review_verdict": res.review_verdict,
                            },
                            node_id=node_id,
                        )
                        return

                    if rework_round_used <= max_rework and available(book, "review"):
                        # Phase 4C/4E: detect non-convergent rework across consecutive review rounds and early-stop
                        if cur_att >= 2:
                            prev_rev_nr = self.store.get_workflow_node_run(
                                mission_id, node_id, attempt_no=cur_att - 1
                            )
                            if prev_rev_nr is not None:
                                try:
                                    prev_rev_obj = json.loads(prev_rev_nr.output_json or "{}")
                                except Exception:
                                    prev_rev_obj = {}
                                prev_issues_nc = (
                                    prev_rev_obj.get("blocking_issues")
                                    or prev_rev_obj.get("findings")
                                    or []
                                )
                                curr_issues_nc = (
                                    res.output_json.get("blocking_issues")
                                    or res.output_json.get("findings")
                                    or []
                                )
                                prev_sha_nc = str(
                                    prev_rev_obj.get("canonical_plan_sha256")
                                    or prev_rev_obj.get("reviewed_head_sha")
                                    or ""
                                )
                                curr_sha_nc = str(
                                    res.output_json.get("canonical_plan_sha256")
                                    or res.output_json.get("reviewed_head_sha")
                                    or (review_cand.candidate_head_sha if review_cand is not None else "")
                                )
                                if not curr_sha_nc and spec.review_target == "plan":
                                    curr_sha_nc = _hash_plan_sources(_plan_sources(sources))
                                if not prev_sha_nc and spec.review_target == "plan" and target_att >= 2:
                                    prev_target_nr = self.store.get_workflow_node_run(
                                        mission_id, target_id, attempt_no=target_att - 1
                                    )
                                    if prev_target_nr is not None and (prev_target_nr.output_text or "").strip():
                                        prev_sha_nc = _hash_plan_sources([prev_target_nr.output_text.strip()])
                                if is_candidate_diff_rework and repair_scope:
                                    issue_keys = {key for pair in repair_issue_keys(repair_scope) for key in pair}
                                    previous_keys = next((entry["repair_keys"] for entry in reversed(book["entries"])
                                                          if entry["source"] == node_id and entry.get("repair_keys")), [])
                                    repeated = bool(previous_keys) and all(issue_keys.intersection(pair)
                                                                          for pair in previous_keys)
                                    unchanged = bool(prev_sha_nc and prev_sha_nc == curr_sha_nc
                                                     and prev_rev_nr.review_verdict == "changes_requested")
                                    non_conv = repeated or unchanged
                                    nc_reason = "REPEATED_BLOCKING_ISSUE" if repeated else "CANDIDATE_UNCHANGED_ACROSS_REWORK"
                                else:
                                    non_conv, nc_reason = detect_review_rework_non_convergence(
                                        prev_plan_sha=prev_sha_nc,
                                        curr_plan_sha=curr_sha_nc,
                                        prev_blocking_issues=prev_issues_nc if isinstance(prev_issues_nc, list) else [],
                                        curr_blocking_issues=curr_issues_nc if isinstance(curr_issues_nc, list) else [],
                                    )
                                    if len(curr_issues_nc) >= len(prev_issues_nc) and prev_issues_nc and not non_conv:
                                        non_conv, nc_reason = True, "BLOCKING_ISSUES_NOT_REDUCED"
                                if non_conv:
                                    updated_rows = _update_owned_node(
                                        mission_id,
                                        node_id,
                                        attempt_no=cur_att,
                                        only_if_statuses=("pending", "ready", "running"),
                                        status="awaiting_human",
                                        review_verdict=res.review_verdict,
                                        output_text=res.output_text,
                                        output_json={
                                            **res.output_json,
                                            "non_convergence_reason": nc_reason,
                                        },
                                        error_code=REVIEW_REWORK_NON_CONVERGENT,
                                        error_message=(
                                            f"{issue_summary(reasons)}。修改内容未变、阻断问题重复或没有减少，"
                                            "已停止自动修改，当前版本已保留。"
                                        ),
                                        ended_at=utc_now_iso(),
                                        **extra_updates,
                                    )
                                    if updated_rows == 0:
                                        is_suspended_now = (
                                            mission_id in self._suspended_missions
                                            and mission_id not in self._cancelled_missions
                                        )
                                        node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                                        return
                                    node_outputs[node_id] = res
                                    node_states[node_id] = "awaiting_human"
                                    self._emit_event(
                                        mission_id,
                                        "workflow_node_awaiting_human",
                                        {
                                            "title": spec.title,
                                            "kind": spec.kind,
                                            "reason": REVIEW_REWORK_NON_CONVERGENT,
                                            "non_convergence_reason": nc_reason,
                                            "review_verdict": res.review_verdict,
                                        },
                                        node_id=node_id,
                                    )
                                    return

                        if is_candidate_diff_rework and review_cand is not None:
                            reason = self._policy_block_reason(frozen_obj, latest_mission, latest_wf, needs_call=True)
                            if reason:
                                _update_owned_node(
                                    mission_id, node_id, attempt_no=cur_att,
                                    only_if_statuses=("pending", "ready", "running"),
                                    status="awaiting_human", review_verdict=res.review_verdict,
                                    output_text=res.output_text, output_json=res.output_json,
                                    error_code=reason,
                                    error_message=f"项目策略或预算不允许继续返工（{reason}），已暂停。",
                                    ended_at=utc_now_iso(), **extra_updates,
                                )
                                node_outputs[node_id] = res
                                node_states[node_id] = "awaiting_human"
                                return
                        base_sources = input_sources_by_node.get(target_id, [])
                        if repair_scope:
                            base_sources = [src for src in base_sources if src.get("kind") != "review_feedback"]
                        rework_sources = self._build_rework_sources(
                            base_sources,
                            previous_target=latest_nodes_map[target_id],
                            review_node=spec,
                            review_attempt_no=cur_att,
                            review_output_text=(json.dumps({"blocking_issues": repair_scope}, ensure_ascii=False)
                                                if repair_scope else res.output_text),
                            rework_round=rework_round_used,
                        )
                        next_target_att = target_att + 1
                        rework_sources[-1].update(
                            dispatch_kind="review", dispatch_attempt=next_target_att,
                            summary=scrub_secret_text(issue_summary(reasons), max_len=400),
                        )
                        if repair_scope:
                            rework_sources[-1]["repair_keys"] = repair_issue_keys(repair_scope)
                        next_rev_att = cur_att + 1
                        target_conflict = self._retry_progress(latest_nodes_map[target_id])
                        if is_candidate_diff_rework and review_cand is not None:
                            target_conflict.update(
                                picked_candidate_id=review_cand.candidate_id,
                                l3_rework_round=rework_round_used,
                            )
                        target_conflict_json = json.dumps(target_conflict, separators=(",", ":"), ensure_ascii=False)
                        target_next = WorkflowNodeRunRecord(
                            id=f"wnr_{uuid.uuid4().hex[:12]}",
                            mission_id=mission_id,
                            node_id=target_id,
                            kind=target_spec.kind,
                            title=target_spec.title,
                            attempt_no=next_target_att,
                            status="ready",
                            provider=target_spec.model.provider,
                            native_model=target_spec.model.native_model,
                            reasoning_level=target_spec.model.reasoning_level,
                            input_sources_json=json.dumps(rework_sources, separators=(",", ":"), ensure_ascii=False),
                            conflict_info_json=target_conflict_json,
                        )
                        review_next = WorkflowNodeRunRecord(
                            id=f"wnr_{uuid.uuid4().hex[:12]}",
                            mission_id=mission_id,
                            node_id=node_id,
                            kind=spec.kind,
                            title=spec.title,
                            attempt_no=next_rev_att,
                            status="pending",
                            provider=spec.model.provider,
                            native_model=spec.model.native_model,
                            reasoning_level=spec.model.reasoning_level,
                        )
                        rework_committed = self.store.complete_review_and_schedule_rework_atomic(
                            mission_id,
                            node_id,
                            review_attempt_no=cur_att,
                            expected_statuses=("pending", "ready", "running"),
                            expected_generation=mission.owner_generation,
                            sibling_node_ids=(child for child in children_by_id[target_id] if child != node_id),
                            review_verdict=res.review_verdict,
                            output_text=res.output_text,
                            output_json=res.output_json,
                            ended_at=utc_now_iso(),
                            target_next_run=target_next,
                            review_next_run=review_next,
                            automatic=True,
                            invalidate_candidate=review_cand.candidate_id if is_candidate_diff_rework else None,
                        )
                        if not rework_committed:
                            is_suspended_now = (
                                mission_id in self._suspended_missions
                                and mission_id not in self._cancelled_missions
                            )
                            node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                            return
                        attempt_by_node[target_id] = next_target_att
                        node_states[target_id] = "ready"
                        input_sources_by_node[target_id] = rework_sources
                        ready_queue.append(target_id)
                        attempt_by_node[node_id] = next_rev_att
                        node_states[node_id] = "pending"
                        input_sources_by_node[node_id] = []
                        self._emit_event(
                            mission_id,
                            "workflow_node_completed",
                            {
                                "title": spec.title,
                                "kind": spec.kind,
                                "review_verdict": res.review_verdict,
                                "rework_triggered": True,
                            },
                            node_id=node_id,
                        )
                        self._emit_event(
                            mission_id,
                            "workflow_node_rework_triggered",
                            {
                                "review_node_id": node_id,
                                "target_node_id": target_id,
                                "next_attempt": next_target_att,
                                "max_rework_rounds": max_rework,
                                "triggered_by": "review_verdict",
                            },
                            node_id=node_id,
                        )
                        return

                    # Rework rounds exhausted -> pause for human decision
                    updated_rows = _update_owned_node(
                        mission_id,
                        node_id,
                        attempt_no=cur_att,
                        only_if_statuses=("pending", "ready", "running"),
                        status="awaiting_human",
                        review_verdict=res.review_verdict,
                        output_text=res.output_text,
                        output_json=res.output_json,
                        error_code="REVIEW_REWORK_EXHAUSTED",
                        error_message=(
                            f"{issue_summary(reasons)}。已达到节点、审阅或任务返工上限，当前版本已保留。"
                        ),
                        ended_at=utc_now_iso(),
                        **extra_updates,
                    )
                    if updated_rows == 0:
                        is_suspended_now = (
                            mission_id in self._suspended_missions
                            and mission_id not in self._cancelled_missions
                        )
                        node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                        return
                    node_outputs[node_id] = res
                    node_states[node_id] = "awaiting_human"
                    self._emit_event(
                        mission_id,
                        "workflow_node_awaiting_human",
                        {
                            "title": spec.title,
                            "kind": spec.kind,
                            "reason": "REVIEW_REWORK_EXHAUSTED",
                            "max_rework_rounds": max_rework,
                            "review_verdict": res.review_verdict,
                        },
                        node_id=node_id,
                    )
                    return

                needs_human_gate = (spec.kind == "review" and res.output_json.get("reason") in (
                    "REVIEW_REASON_CONFLICT", "REVIEW_UNVERIFIED",
                )) or (
                    spec.kind == "review"
                    and res.review_verdict in ("needs_human", "changes_requested")
                    and (bool(children_by_id[node_id]) or review_cand is not None or spec.rework_target_node_id is not None)
                    and (
                        spec.rework_target_node_id is not None
                        or plan_gates.get(node_id)
                        or review_cand is not None
                        or spec.pause_after_complete
                        or res.output_json.get("reason") == "INDEPENDENT_REVIEWER_UNAVAILABLE"
                    )
                )
                if needs_human_gate or spec.pause_after_complete or high_risk_plan_checkpoint:
                    if needs_human_gate:
                        pause_code = str(res.output_json.get("reason") or "REVIEW_NEEDS_HUMAN")
                        pause_msg = {
                            "REVIEW_REASON_CONFLICT": "审阅要求修改，却缺少可核对的阻断依据。已保留当前版本，等待确认。",
                            "REVIEW_UNVERIFIED": "关键要求仍未核实，已保留当前版本，等待补充验证。",
                        }.get(pause_code, f"审阅节点「{spec.title}」需要人工介入确认（{pause_code}）。")
                    elif high_risk_plan_checkpoint:
                        pause_code = "PLAN_CHECKPOINT_AWAITING_HUMAN"
                        pause_msg = "高风险方案已通过独立审阅，等待人工确认后继续执行。"
                    elif spec.kind == "plan" or (spec.kind == "review" and spec.review_target == "plan"):
                        pause_code = "PLAN_CHECKPOINT_AWAITING_HUMAN"
                        pause_msg = f"方案节点「{spec.title}」已通过，等待人工确认后继续下游执行。"
                    else:
                        pause_code = "CHECKPOINT_AWAITING_HUMAN"
                        pause_msg = f"节点「{spec.title}」已完成，等待人工确认后继续下游执行。"
                    updated_rows = _update_owned_node(
                        mission_id,
                        node_id,
                        attempt_no=cur_att,
                        only_if_statuses=("pending", "ready", "running"),
                        status="awaiting_human",
                        review_verdict=res.review_verdict,
                        output_text=res.output_text,
                        output_json=res.output_json,
                        error_code=pause_code,
                        error_message=pause_msg,
                        ended_at=utc_now_iso(),
                        **extra_updates,
                    )
                    if updated_rows == 0:
                        is_suspended_now = (
                            mission_id in self._suspended_missions
                            and mission_id not in self._cancelled_missions
                        )
                        node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                        return
                    node_outputs[node_id] = res
                    node_states[node_id] = "awaiting_human"
                    self._emit_event(
                        mission_id,
                        "workflow_node_awaiting_human",
                        {
                            "title": spec.title,
                            "kind": spec.kind,
                            "reason": pause_code,
                            "review_verdict": res.review_verdict,
                            **extra_updates,
                        },
                        node_id=node_id,
                    )
                    return

                updated_rows = _update_owned_node(
                    mission_id,
                    node_id,
                    attempt_no=cur_att,
                    only_if_statuses=("pending", "ready", "running"),
                    status="completed",
                    review_verdict=res.review_verdict,
                    output_text=res.output_text,
                    output_json=res.output_json,
                    ended_at=utc_now_iso(),
                    **extra_updates,
                )
                if updated_rows == 0:
                    is_suspended_now = (
                        mission_id in self._suspended_missions
                        and mission_id not in self._cancelled_missions
                    )
                    node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                    return
                node_outputs[node_id] = res
                node_states[node_id] = "completed"
                self._emit_event(
                    mission_id,
                    "workflow_node_completed",
                    {
                        "title": spec.title,
                        "kind": spec.kind,
                        "review_verdict": res.review_verdict,
                        **extra_updates,
                    },
                    node_id=node_id,
                )
            except _WriteWorktreeDirtyBeforeDispatchError:
                latest_dirty_row = self.store.get_workflow_node_run(mission_id, node_id, attempt_no=cur_att)
                if latest_dirty_row is not None and latest_dirty_row.worktree_path:
                    node_states[node_id] = self._reconcile_interrupted_write_node_locked(
                        latest_mission, latest_wf, spec, latest_dirty_row, expected_generation=run_generation
                    )
                else:
                    node_states[node_id] = "paused_unknown"
                return
            except QuotaBlockedBeforeDispatchError as qb_exc:
                _pause_node_for_quota(
                    qb_exc.reason_code,
                    qb_exc.message,
                    qb_exc.cooldown_until_epoch_s,
                    snapshot=qb_exc.snapshot,
                )
                return
            except RateLimitedNodeError as rl_exc:
                rl_ci = _load_node_conflict_info()
                # P1-3: Independent persisted retry counter (works with budget disabled AND across generation takeovers)
                rl_count = int(rl_ci.get("auto_rate_limit_retries") or 0)
                delay_s = self.budget_manager.compute_backoff_delay_s(
                    retry_index=rl_count,
                    retry_after_s=rl_exc.retry_after_s,
                    resets_at_epoch_s=rl_exc.resets_at_epoch_s,
                )
                cooldown_until = time.time() + delay_s
                cd_snap = self.budget_manager.record_rate_limit_cooldown(
                    rl_exc.provider,
                    cooldown_until_epoch_s=cooldown_until,
                    error_category=rl_exc.error_code,
                    raw_message=rl_exc.message,
                )

                if is_write_node:
                    worktree_dirty_or_moved = False
                    if pre_turn_git_snap is not None and exec_cwd.exists():
                        post_snap = await asyncio.to_thread(capture_git_snapshot, exec_cwd)
                        worktree_dirty_or_moved = (
                            (not post_snap.is_clean)
                            or (post_snap.head_sha != pre_turn_git_snap.head_sha)
                            or (post_snap.porcelain_lines != pre_turn_git_snap.porcelain_lines)
                        )
                    else:
                        worktree_dirty_or_moved = True

                    if rl_exc.side_effect_observed or rl_exc.side_effect_uncertain or worktree_dirty_or_moved:
                        latest_row_rl = self.store.get_workflow_node_run(mission_id, node_id, attempt_no=cur_att)
                        if latest_row_rl is not None and latest_row_rl.worktree_path:
                            node_states[node_id] = self._reconcile_interrupted_write_node_locked(
                                latest_mission, latest_wf, spec, latest_row_rl, expected_generation=run_generation
                            )
                        else:
                            node_states[node_id] = "paused_unknown"
                            _update_owned_node(
                                mission_id,
                                node_id,
                                attempt_no=cur_att,
                                only_if_statuses=("pending", "ready", "running"),
                                status="paused_unknown",
                                error_code="WRITE_NODE_OUTCOME_UNKNOWN",
                                error_message=(
                                    f"写入节点触发限流（{rl_exc.error_code}）且副作用状态未知或工作树已有改动，"
                                    "严禁自动重试，请先人工对账。"
                                ),
                                conflict_info_json={
                                    **rl_ci,
                                    "probe_state": "rate_limited_side_effect_unknown",
                                    "rate_limited": True,
                                    "provider": rl_exc.provider,
                                    "error_code": rl_exc.error_code,
                                    "available_actions": ["retry_clean", "abort"],
                                },
                                ended_at=utc_now_iso(),
                            )
                            self._emit_event(
                                mission_id,
                                "workflow_node_paused_unknown",
                                {
                                    "title": spec.title,
                                    "rate_limited": True,
                                    "provider": rl_exc.provider,
                                    "error_code": rl_exc.error_code,
                                },
                                node_id=node_id,
                            )
                        return

                if spec.kind == "review" and exhausted_quota(rl_exc.error_code, rl_exc.message):
                    _pause_node_for_quota("PROVIDER_QUOTA_EXHAUSTED", rl_exc.message, cooldown_until, snapshot=cd_snap)
                    return
                max_rl_retries = int(self.budget_manager.policy.max_rate_limit_retries_per_attempt)
                if rl_ci.get("review_substitute") or rl_ci.get("review_timeout_retry"):
                    max_rl_retries = 0
                max_auto_wait = float(self.budget_manager.policy.max_auto_wait_cooldown_s)
                if rl_count < max_rl_retries and delay_s <= max_auto_wait:
                    # P0-2: NEVER force-delete or unlink a write node's worktree on automatic backoff!
                    # Keep the persisted worktree/branch association so retry re-verifies it under lock.
                    next_rl_count = rl_count + 1
                    rate_limit_retries_by_node[node_id] = next_rl_count
                    _update_owned_node(
                        mission_id,
                        node_id,
                        attempt_no=cur_att,
                        only_if_statuses=("running",),
                        status="ready",
                        conflict_info_json={**rl_ci, "auto_rate_limit_retries": next_rl_count},
                        started_at=None,
                    )
                    node_states[node_id] = "ready"
                    cooldown_waiting[node_id] = (cooldown_until, rl_exc.provider, cd_snap)
                    self._emit_event(
                        mission_id,
                        "workflow_node_rate_limit_waiting",
                        {
                            "title": spec.title,
                            "provider": rl_exc.provider,
                            "error_code": rl_exc.error_code,
                            "cooldown_until_epoch_s": cooldown_until,
                            "wait_s": round(delay_s, 3),
                            "retry_index": rl_count + 1,
                        },
                        node_id=node_id,
                    )
                    return

                _pause_node_for_quota(
                    rl_exc.error_code or "RATE_LIMIT_RETRIES_EXHAUSTED",
                    f"Provider `{rl_exc.provider}` 触发限流（{rl_exc.error_code}）：{rl_exc.message}",
                    cooldown_until,
                    snapshot=cd_snap,
                )
                return
            except asyncio.CancelledError:
                is_suspended_now = (
                    mission_id in self._suspended_missions
                    and mission_id not in self._cancelled_missions
                )
                if is_suspended_now:
                    latest_row = self.store.get_workflow_node_run(mission_id, node_id, attempt_no=cur_att)
                    if is_write_node:
                        if latest_row is not None and latest_row.status in ("pending", "ready", "running"):
                            if latest_row.worktree_path:
                                node_states[node_id] = self._reconcile_interrupted_write_node_locked(
                                    latest_mission, latest_wf, spec, latest_row, expected_generation=run_generation
                                )
                            else:
                                node_states[node_id] = "paused_unknown"
                                _update_owned_node(
                                    mission_id,
                                    node_id,
                                    attempt_no=cur_att,
                                    only_if_statuses=("pending", "ready", "running"),
                                    status="paused_unknown",
                                    error_code="WRITE_NODE_OUTCOME_UNKNOWN",
                                    error_message="写入节点在工作进程关闭时中断（尚未保存工作树路径），请选择清理重试或中止。",
                                    conflict_info_json=self._missing_worktree_info(latest_row),
                                    ended_at=utc_now_iso(),
                                )
                        elif latest_row is not None:
                            node_states[node_id] = latest_row.status
                    else:
                        node_states[node_id] = "ready"
                        _update_owned_node(
                            mission_id,
                            node_id,
                            attempt_no=cur_att,
                            only_if_statuses=("running",),
                            status="ready",
                            started_at=None,
                        )
                    raise

                node_states[node_id] = "cancelled"
                _update_owned_node(
                    mission_id,
                    node_id,
                    attempt_no=cur_att,
                    only_if_statuses=("pending", "ready", "running"),
                    status="cancelled",
                    error_code="CANCELLED",
                    error_message="任务已停止",
                    ended_at=utc_now_iso(),
                )
                self._emit_event(
                    mission_id,
                    "workflow_node_cancelled",
                    {"title": spec.title, "kind": spec.kind},
                    node_id=node_id,
                )
                raise
            except ReworkLimitReached as exc:
                code = {"test": "L2_SELF_HEAL_EXHAUSTED", "bootstrap": "AUTO_GATE_NO_TESTS_FOUND",
                        "review": "REVIEW_REWORK_EXHAUSTED"}[str(exc)]
                changed = _update_owned_node(
                    mission_id, node_id, attempt_no=cur_att, only_if_statuses=("running",),
                    status="awaiting_human", review_verdict=res.review_verdict,
                    output_text=res.output_text, output_json=res.output_json, error_code=code,
                    error_message="其他节点已用完剩余次数，已暂停自动修改并保留当前版本。",
                    ended_at=utc_now_iso(), **extra_updates,
                )
                if changed:
                    node_states[node_id] = "awaiting_human"
                    self._emit_event(mission_id, "workflow_node_awaiting_human", {"reason": code}, node_id=node_id)
            except Exception as exc:
                if not _owns_launch():
                    return
                err_code = exc.code if isinstance(exc, MissionError) else type(exc).__name__
                err_msg = scrub_secret_text(
                    exc.message if isinstance(exc, MissionError) else str(exc) or err_code,
                    max_len=2000,
                )
                if (frozen_obj.get("inputs", {}).get("reader") == node_id
                        and (isinstance(exc, RpcError) or err_code == "INCOMPLETE_NODE_TURN")):
                    err_msg = "附件读取节点未完成，请检查模型和附件格式。" + err_msg
                    err_code = "ATTACHMENT_UNREADABLE"
                review_timed_out = reviewing and isinstance(exc, TimeoutError)
                if review_timed_out:
                    # Requeue only the read-only review. The normal dispatch path checks the
                    # candidate and reserves a fresh call after this one settles in finally.
                    if not timeout_retry and not _load_node_conflict_info().get("review_substitute"):
                        if (current and self.store.previous_review_timed_out(spec.model.provider, spec.model.native_model, current.id)
                                and _substitute("REPEATED_TIMEOUT")):
                            return
                        if _update_owned_node(
                            mission_id, node_id, attempt_no=cur_att, only_if_statuses=("running",),
                            status="ready", started_at=None,
                            conflict_info_json={**_load_node_conflict_info(), "review_timeout_retry": True},
                        ):
                            node_states[node_id] = "ready"
                            ready_queue.append(node_id)
                            self._emit_event(
                                mission_id, "workflow_review_timeout_retry",
                                {"title": spec.title, "message": "审阅超时，正在自动重试一次。"}, node_id=node_id,
                            )
                        return
                    err_code = "REVIEW_TIMEOUT"
                    err_msg = ("替补审阅超时，已保留当前版本。可以手动继续审阅。"
                               if _load_node_conflict_info().get("review_substitute")
                               else "审阅连续两次超时，已保留当前版本。可以手动继续审阅。")
                pause_node = review_timed_out or (isinstance(exc, MissionError) and err_code.startswith("POLICY_"))
                final_node_status = "awaiting_human" if pause_node else "failed"
                updated_rows = _update_owned_node(
                    mission_id,
                    node_id,
                    attempt_no=cur_att,
                    only_if_statuses=("pending", "ready", "running"),
                    status=final_node_status,
                    error_code=err_code,
                    error_message=err_msg,
                    ended_at=utc_now_iso(),
                )
                if updated_rows == 0:
                    is_suspended_now = (
                        mission_id in self._suspended_missions
                        and mission_id not in self._cancelled_missions
                    )
                    node_states[node_id] = "paused_unknown" if is_suspended_now else "cancelled"
                    return
                node_states[node_id] = final_node_status
                self._emit_event(
                    mission_id,
                    "workflow_node_awaiting_human" if pause_node else "workflow_node_failed",
                    {"title": spec.title, "kind": spec.kind, "error_code": err_code, "error": err_msg},
                    node_id=node_id,
                )
            finally:
                if reservation is not None:
                    try:
                        if reservation_dispatched:
                            self.budget_manager.settle(reservation.reservation_id, reservation_generation)
                        else:
                            self.budget_manager.refund_if_undispatched(
                                reservation.reservation_id, reservation_generation
                            )
                    except Exception:
                        pass

        def _unlock_children_of_completed_node(completed_nid: str) -> bool:
            unlocked_any = False
            children = children_by_id[completed_nid]
            if completed_nid == reader_id:
                children = children + waiting_for_reader
            for child_id in children:
                if _promote_pending(child_id):
                    unlocked_any = True
            return unlocked_any

        def _sync_external_db_transitions() -> bool:
            """Reconcile external DB transitions (quota resume, checkpoint confirm/rework) into live loop state."""
            changed = False
            latest_ext = {nr.node_id: nr for nr in self.store.list_latest_workflow_node_runs(mission_id)}
            active_nids = set(active_tasks.values())
            for ext_nid, row in latest_ext.items():
                if ext_nid not in node_by_id or ext_nid in active_nids:
                    continue
                cur_mem_att = attempt_by_node.get(ext_nid, 1)
                cur_mem_st = node_states.get(ext_nid)
                if row.attempt_no > cur_mem_att:
                    attempt_by_node[ext_nid] = row.attempt_no
                    node_states[ext_nid] = row.status
                    cooldown_waiting.pop(ext_nid, None)
                    if row.status == "ready":
                        try:
                            parsed_srcs = json.loads(row.input_sources_json or "[]")
                            if isinstance(parsed_srcs, list):
                                input_sources_by_node[ext_nid] = parsed_srcs
                        except Exception:
                            pass
                        if ext_nid not in ready_queue:
                            ready_queue.append(ext_nid)
                        changed = True
                elif row.status == "completed" and cur_mem_st != "completed":
                    node_states[ext_nid] = "completed"
                    cooldown_waiting.pop(ext_nid, None)
                    if ext_nid not in node_outputs:
                        try:
                            out_j = json.loads(row.output_json or "{}")
                        except Exception:
                            out_j = {}
                        node_outputs[ext_nid] = WorkflowNodeExecutionResult(
                            output_text=row.output_text or "",
                            output_json=out_j if isinstance(out_j, dict) else {},
                            review_verdict=row.review_verdict,
                        )
                    if _unlock_children_of_completed_node(ext_nid):
                        changed = True
                elif row.status == "ready" and cur_mem_st != "ready" and ext_nid not in cooldown_waiting:
                    attempt_by_node[ext_nid] = row.attempt_no
                    node_states[ext_nid] = "ready"
                    if ext_nid not in ready_queue:
                        ready_queue.append(ext_nid)
                    changed = True
            return changed

        def _drain_external_ready_nodes() -> None:
            with self.io_lock:
                if self._cancel_events.get(mission_id) is not cancel_ev:
                    return
                queued_ext = list(self._external_ready_nodes.get(mission_id) or ())
                self._external_ready_nodes[mission_id] = []
                wake_ev.clear()
            if not queued_ext:
                return
            _sync_external_db_transitions()

        try:
            while True:
                if not _owns_launch():
                    break
                if cancel_ev.is_set() or mission_id in self._cancelled_missions:
                    cancel_ev.set()
                    for t in list(active_tasks.keys()):
                        if not t.done():
                            t.cancel()
                    break

                # P0-1: Accept any nodes externally resumed (e.g. `resume_quota_paused_node`) while loop is running
                _drain_external_ready_nodes()
                _apply_changes_at_handoff()

                # Wake any rate-limit cooldown nodes whose timer has elapsed (verifying upstream refresh when applicable)
                if cooldown_waiting:
                    now_loop = time.time()
                    due_nodes = [
                        (nid, info)
                        for nid, info in list(cooldown_waiting.items())
                        if now_loop >= info[0]
                    ]
                    for nid, (_, prov_name, prev_snap) in due_nodes:
                        cooldown_waiting.pop(nid, None)
                        if node_states.get(nid) != "ready":
                            continue
                        if prov_name == "codex" and (using_real_adapter or self._quota_refresher is not None):
                            ok_ref, ref_reason = await self._refresh_provider_quota(
                                prov_name,
                                repo_root,
                                previous_snapshot=prev_snap,
                                is_final_review=self._is_final_review_node(node_by_id[nid]),
                                allow_real_adapter=using_real_adapter,
                            )
                            if not ok_ref:
                                cur_n_att = attempt_by_node[nid]
                                prev_nr_row = self.store.get_workflow_node_run(
                                    mission_id, nid, attempt_no=cur_n_att
                                )
                                try:
                                    prev_nr_ci = (
                                        json.loads(prev_nr_row.conflict_info_json or "{}")
                                        if prev_nr_row is not None
                                        else {}
                                    )
                                    if not isinstance(prev_nr_ci, dict):
                                        prev_nr_ci = {}
                                except Exception:
                                    prev_nr_ci = {}
                                acct_ref = str(prev_snap.account_id or "").strip() if prev_snap is not None else ""
                                lim_ref = str(prev_snap.limit_id or "").strip() if prev_snap is not None else ""
                                if (
                                    prev_snap is not None
                                    and prev_snap.cooldown_until_epoch_s is not None
                                    and prev_snap.id
                                ):
                                    ref_cd_ids = [str(prev_snap.id)]
                                elif acct_ref and lim_ref:
                                    ref_cd_ids, _ = self.store.list_active_provider_cooldown_ids(
                                        prov_name,
                                        account_id=acct_ref,
                                        limit_id=lim_ref,
                                    )
                                else:
                                    ref_cd_ids = []
                                merged_ref_ci = {
                                    **prev_nr_ci,
                                    "budget_reason_code": ref_reason,
                                    "provider": prov_name,
                                    "account_id": acct_ref,
                                    "limit_id": lim_ref,
                                    "cooldown_snapshot_ids": ref_cd_ids,
                                    "resumable_via": "resume_quota_paused_node",
                                }
                                _update_owned_node(
                                    mission_id,
                                    nid,
                                    attempt_no=cur_n_att,
                                    only_if_statuses=("pending", "ready", "running"),
                                    status="awaiting_human",
                                    error_code=PAUSE_REASON_QUOTA_EXHAUSTED,
                                    error_message=f"冷却到点后上游配额刷新核验未放行（{ref_reason}），已暂停等待人工处理。",
                                    conflict_info_json=merged_ref_ci,
                                    ended_at=utc_now_iso(),
                                )
                                node_states[nid] = "awaiting_human"
                                self._emit_event(
                                    mission_id,
                                    "workflow_node_paused_quota",
                                    {
                                        "title": node_by_id[nid].title,
                                        "pause_reason": PAUSE_REASON_QUOTA_EXHAUSTED,
                                        "reason_code": ref_reason,
                                        "provider": prov_name,
                                    },
                                    node_id=nid,
                                )
                                continue
                        ready_queue.append(nid)

                # Dispatch up to max_concurrency ready nodes
                while ready_queue and len(active_tasks) < wf_run.max_concurrency:
                    if cancel_ev.is_set():
                        break
                    nid = ready_queue.popleft()
                    if node_states.get(nid) != "ready":
                        continue
                    task = asyncio.create_task(_run_single_node(nid), name=f"wf_{mission_id}_{nid}")
                    active_tasks[task] = nid
                    with self.io_lock:
                        if self._cancel_events.get(mission_id) is cancel_ev:
                            self._active_node_tasks.setdefault(mission_id, set()).add(task)

                if not active_tasks:
                    if not cooldown_waiting:
                        # P0-1: Synchronize exit decision with external resume/checkpoint actions under `self.io_lock`!
                        # Either we discover newly `ready` / externally confirmed / reworked nodes and keep running,
                        # OR we unregister `_wake_events[mission_id]` atomically before exiting so late callers know
                        # the loop closed and must relaunch.
                        should_continue_loop = False
                        with self.io_lock:
                            if self._cancel_events.get(mission_id) is not cancel_ev:
                                break
                            ext_tail = self._external_ready_nodes.get(mission_id)
                            if ext_tail:
                                ext_tail.clear()
                            if not cancel_ev.is_set():
                                _sync_external_db_transitions()
                                if ready_queue:
                                    should_continue_loop = True
                            if not should_continue_loop:
                                self._wake_events.pop(mission_id, None)
                                self._external_ready_nodes.pop(mission_id, None)
                        if should_continue_loop:
                            continue
                        break
                    next_wake = min(info[0] for info in cooldown_waiting.values())
                    wait_s = max(0.01, min(0.25, next_wake - time.time()))
                    cancel_wait_t = asyncio.create_task(cancel_ev.wait())
                    wake_wait_t = asyncio.create_task(wake_ev.wait())
                    try:
                        await asyncio.wait(
                            {cancel_wait_t, wake_wait_t},
                            timeout=wait_s,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for wt in (cancel_wait_t, wake_wait_t):
                            if not wt.done():
                                wt.cancel()
                                try:
                                    await wt
                                except BaseException:
                                    pass
                    continue

                wait_timeout: float | None = None
                if cooldown_waiting:
                    next_wake = min(info[0] for info in cooldown_waiting.values())
                    wait_timeout = max(0.01, next_wake - time.time())

                wake_task = asyncio.create_task(wake_ev.wait())
                try:
                    done_raw, _ = await asyncio.wait(
                        [*active_tasks.keys(), wake_task],
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not wake_task.done():
                        wake_task.cancel()
                        try:
                            await wake_task
                        except BaseException:
                            pass
                done = {t for t in done_raw if t is not wake_task}

                for finished_task in done:
                    nid = active_tasks.pop(finished_task)
                    with self.io_lock:
                        task_set = self._active_node_tasks.get(mission_id)
                        if task_set is not None and self._cancel_events.get(mission_id) is cancel_ev:
                            task_set.discard(finished_task)
                    try:
                        await finished_task
                    except asyncio.CancelledError:
                        pass

                    final_node_status = node_states.get(nid)
                    if final_node_status == "completed":
                        _unlock_children_of_completed_node(nid)
                    elif final_node_status == "failed":
                        any_failed = True
                        failed_title = node_by_id[nid].title
                        blocked_msg = f"上游节点「{failed_title}」执行失败"
                        for downstream_id in compute_downstream_nodes(graph, nid):
                            if node_states.get(downstream_id) in ("pending", "ready"):
                                node_states[downstream_id] = "blocked"
                                try:
                                    ready_queue.remove(downstream_id)
                                except ValueError:
                                    pass
                                _update_owned_node(
                                    mission_id,
                                    downstream_id,
                                    attempt_no=attempt_by_node[downstream_id],
                                    only_if_statuses=("pending", "ready"),
                                    status="blocked",
                                    error_code="UPSTREAM_FAILED",
                                    error_message=blocked_msg,
                                    ended_at=utc_now_iso(),
                                )
                                self._emit_event(
                                    mission_id,
                                    "workflow_node_blocked",
                                    {
                                        "title": node_by_id[downstream_id].title,
                                        "failed_upstream_node_id": nid,
                                        "error": blocked_msg,
                                    },
                                    node_id=downstream_id,
                                )

                self._notify_state_changed(mission_id)

            if active_tasks:
                for t in list(active_tasks.keys()):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
                active_tasks.clear()

        except asyncio.CancelledError:
            cancel_ev.set()
            for t in list(active_tasks.keys()):
                if not t.done():
                    t.cancel()
            if active_tasks:
                await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
            raise
        finally:
            try:
                if _owns_launch():
                    is_suspended = (
                        mission_id in self._suspended_missions
                        and mission_id not in self._cancelled_missions
                    )
                    is_cancelled = (not is_suspended) and (
                        cancel_ev.is_set() or (mission_id in self._cancelled_missions)
                    )
                    if not is_cancelled and not is_suspended:
                        cur_wf_row = self.store.get_workflow_run(mission_id)
                        if cur_wf_row is not None and cur_wf_row.status == "cancelled":
                            is_cancelled = True

                    pause_reason = self._pause_reason_for_active_nodes(mission_id)
                    if is_cancelled:
                        final_status, changed = self.store.cancel_workflow_run_if_active(
                            mission_id, pause_reason="ABORTED_BY_USER", expected_generation=run_generation
                        )
                        if final_status == "cancelled" and changed > 0:
                            self._emit_event(mission_id, "workflow_run_cancelled", {"status": "cancelled"})
                    elif is_suspended:
                        eff_pause_reason = pause_reason or "WORKER_SHUTDOWN_PAUSED"
                        updated_wf = self.store.update_workflow_run_status(
                            mission_id, "paused_for_human", pause_reason=eff_pause_reason, only_if_non_terminal=True, expected_generation=run_generation
                        )
                        if updated_wf > 0:
                            self._emit_event(
                                mission_id,
                                "workflow_run_paused_for_human",
                                {"status": "paused_for_human", "pause_reason": eff_pause_reason, "shutdown_suspended": True},
                            )
                    elif pause_reason:
                        updated_wf = self.store.update_workflow_run_status(
                            mission_id, "paused_for_human", pause_reason=pause_reason, only_if_non_terminal=True, expected_generation=run_generation
                        )
                        if updated_wf > 0:
                            self._emit_event(
                                mission_id,
                                "workflow_run_paused_for_human",
                                {"status": "paused_for_human", "pause_reason": pause_reason},
                            )
                    elif any_failed:
                        updated_wf = self.store.update_workflow_run_status(
                            mission_id, "failed", pause_reason="WORKFLOW_NODE_FAILED", only_if_non_terminal=True, expected_generation=run_generation
                        )
                        if updated_wf > 0:
                            self._emit_event(mission_id, "workflow_run_failed", {"status": "failed"})
                        else:
                            self.store.cancel_workflow_run_if_active(mission_id, pause_reason="ABORTED_BY_USER", expected_generation=run_generation)
                    else:
                        auto_merge_paused = self._try_auto_delivery(
                            mission_id, run_generation, graph, write_nodes, frozen_obj,
                        )
                        if not auto_merge_paused:
                            # P0-1: Atomically verify EVERY graph node is persistently `completed` in the SAME SQLite txn
                            # as updating workflow/mission to `completed` (prevents any concurrent resume slip)!
                            all_done, incomplete_nodes, updated_wf = self.store.complete_workflow_run_if_all_nodes_completed(
                                mission_id, list(node_by_id.keys()), expected_generation=run_generation
                            )
                            if not all_done:
                                eff_incomplete_reason = pause_reason or "WORKFLOW_INCOMPLETE_NODES_REMAINING"
                                updated_wf = self.store.update_workflow_run_status(
                                    mission_id,
                                    "paused_for_human",
                                    pause_reason=eff_incomplete_reason,
                                    only_if_non_terminal=True, expected_generation=run_generation,
                                )
                                if updated_wf > 0:
                                    self._emit_event(
                                        mission_id,
                                        "workflow_run_paused_for_human",
                                        {
                                            "status": "paused_for_human",
                                            "pause_reason": eff_incomplete_reason,
                                            "incomplete_nodes": incomplete_nodes,
                                        },
                                    )
                            else:
                                if updated_wf > 0:
                                    self._emit_event(mission_id, "workflow_run_completed", {"status": "completed"})
                                else:
                                    self.store.cancel_workflow_run_if_active(mission_id, pause_reason="ABORTED_BY_USER", expected_generation=run_generation)

            finally:
                with self.io_lock:
                    if self._cancel_events.get(mission_id) is cancel_ev:
                        self._cancel_events.pop(mission_id, None)
                        self._wake_events.pop(mission_id, None)
                        self._external_ready_nodes.pop(mission_id, None)
                        self._mission_loops.pop(mission_id, None)
                        self._active_node_tasks.pop(mission_id, None)
                self._notify_state_changed(mission_id)

        updated = self.store.get_workflow_run(mission_id)
        assert updated is not None
        return updated
