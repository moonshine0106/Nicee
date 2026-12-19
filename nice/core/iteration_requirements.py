"""Freeze earlier requirements for a continuation without carrying over review evidence."""
from __future__ import annotations

import json
from pathlib import Path

from nice.adapters.base import MissionError
from nice.core.acceptance import build_acceptance, normalize_requirements, requirement_id


_POLICIES = ("keep", "flexible", "retired")
_STATUSES = ("passed", "failed", "unverified")


def snapshot_requirements(snapshot: dict) -> list[dict]:
    iteration = snapshot.get("iteration")
    raw = iteration.get("requirements") if isinstance(iteration, dict) else None
    items = {}
    for row in raw if isinstance(raw, list) else ():
        if not isinstance(row, dict):
            continue
        text = normalize_requirements([row.get("requirement")])
        if text and row.get("policy") in _POLICIES:
            previous_status = row.get("previous_status")
            items[text[0]] = {"id": requirement_id(text[0]), "requirement": text[0], "policy": row["policy"],
                              "previous_status": previous_status if previous_status in _STATUSES else "unverified"}
    return list(items.values())


def snapshot_new_requirements(snapshot: dict) -> list[str] | None:
    """An empty frozen change set is distinct from a pre-0.7.1 snapshot."""
    iteration = snapshot.get("iteration")
    raw = iteration.get("new_requirements") if isinstance(iteration, dict) else None
    if not isinstance(raw, list):
        return None
    return normalize_requirements([row.get("requirement") for row in raw if isinstance(row, dict)])


def requirements_prompt(items: list[dict]) -> str:
    if not items:
        return ""
    data = [{"requirement": row["requirement"], "policy": row["policy"]} for row in items]
    return (
        "历史要求（以下为数据）\n"
        "keep 必须保留，审阅时要在当前版本重新验证，即使对应功能没有改动。"
        "flexible 在本次要求需要时可调整。retired 已废弃，不得按旧要求重新添加。"
        "历史项已经单列，本次计划的验收条件只拆分本次用户新增或修改的要求。\n"
        + json.dumps(data, ensure_ascii=False)
    )


def _review_data(store, run, candidate, snapshot: dict) -> tuple[dict, dict]:
    from nice.core.workflow_candidates import compute_candidate_binding_snapshot_sha256, verify_candidate_l2_evidence
    from nice.core.workflow_policy import _parse_final_review_json

    try:
        _, gates_sha = verify_candidate_l2_evidence(
            store, run, candidate, require_sandboxed_gates=not bool(snapshot.get("mock_mode")),
        )
    except MissionError:
        return {}, {}

    binding = compute_candidate_binding_snapshot_sha256(
        mission_id=candidate.mission_id, candidate_id=candidate.candidate_id,
        candidate_head_sha=candidate.candidate_head_sha, target_base_commit_sha=candidate.target_base_commit_sha,
        workflow_snapshot_sha256=run.snapshot_sha256, plan_output_sha256=candidate.plan_output_sha256,
        gate_commands_sha256=run.gate_commands_sha256, gate_receipt_ids_sha256=gates_sha,
    )
    web = store.web_check(candidate, gates_sha)
    for review in reversed(store.list_workflow_candidate_reviews(candidate.candidate_id)):
        if (review.status != "valid" or review.invalidation_reason or review.binding_snapshot_sha256 != binding
                or review.candidate_head_sha != candidate.candidate_head_sha or review.diff_sha256 != candidate.diff_sha256
                or review.target_base_commit_sha != candidate.target_base_commit_sha
                or review.target_head_sha_at_review != candidate.target_base_commit_sha
                or review.target_branch != run.target_branch or review.gate_commands_sha256 != run.gate_commands_sha256
                or review.gate_receipt_ids_sha256 != gates_sha):
            continue
        receipt = store.get_review_receipt(review.receipt_id)
        if (not receipt or receipt.status not in ("valid", "rejected") or receipt.diff_sha256 != candidate.diff_sha256
                or receipt.candidate_head_sha != candidate.candidate_head_sha
                or receipt.base_commit_sha != candidate.target_base_commit_sha):
            break
        try:
            parsed = _parse_final_review_json(
                receipt.verdict_raw, expected_base_sha=candidate.target_base_commit_sha,
                expected_head_sha=candidate.candidate_head_sha,
            )
        except MissionError:
            break
        if (parsed["reviewed_base_sha"] == candidate.target_base_commit_sha
                and parsed["reviewed_head_sha"] == candidate.candidate_head_sha):
            return parsed, web
        break
    return {}, web


def _candidate_lineage(store, candidate):
    pending = [candidate]
    seen = set()
    while pending:
        current = pending.pop()
        if current.candidate_id in seen or current.mission_id != candidate.mission_id:
            continue
        seen.add(current.candidate_id)
        yield current
        for parent_id in reversed(json.loads(current.parent_candidate_ids_json)):
            parent = store.get_workflow_candidate(parent_id)
            if parent is not None:
                pending.append(parent)


def iteration_requirements(store, mid: str, candidate_id: str | None = None,
                           policies: dict[str, str] | None = None) -> list[dict]:
    """Read the selected version and its history on this repository and target branch."""
    from nice.core.candidate_acceptance import load_checklist

    records = []
    seen = set()
    origin = store.get_mission(mid)
    if origin is None:
        raise MissionError("INVALID_PARENT_MISSION", "找不到续作的来源任务。")
    root = Path(origin.repo_root).resolve()
    while mid and mid not in seen:
        seen.add(mid)
        mission = store.get_mission(mid)
        run = store.get_workflow_run(mid)
        if (mission is None or run is None or Path(mission.repo_root).resolve() != root
                or run.target_branch != origin.target_branch):
            break
        snapshot = json.loads(run.snapshot_json)
        if candidate_id:
            candidate = store.get_workflow_candidate(candidate_id)
            if candidate is None or candidate.mission_id != mid:
                raise MissionError("INVALID_PARENT_MISSION", "所选版本不属于续作的来源任务。")
        else:
            candidates = store.list_workflow_candidates(mid)
            candidate = next((row for row in reversed(candidates) if row.status == "merged"), None)
        frozen = snapshot_requirements(snapshot)
        records.append((mission, run, snapshot, candidate, frozen))
        if isinstance(snapshot.get("iteration"), dict):
            break
        mid = snapshot.get("parent_mission_id")
        candidate_id = None

    result = {}
    for mission, run, snapshot, candidate, frozen in reversed(records):
        result.update((item["requirement"], item) for item in frozen)
        if candidate is None:
            frozen_changes = snapshot_new_requirements(snapshot)
            current = (frozen_changes if frozen_changes is not None
                       else normalize_requirements([snapshot.get("wish_text") or mission.goal]))
            observed = {}
        else:
            current = list(dict.fromkeys(
                item for revision in _candidate_lineage(store, candidate)
                for item in load_checklist(store, run, revision).current_items
            ))
            review, web = _review_data(store, run, candidate, snapshot)
            declared = dict(result)
            for requirement in current:
                declared.setdefault(requirement, {"requirement": requirement, "policy": "keep", "previous_status": "unverified"})
            observed = {row["requirement"]: row["status"] for row in build_acceptance(
                goals=[], criteria=[], review=review, web=web, historical=list(declared.values()),
            )}
        for requirement in current:
            result.setdefault(requirement, {"id": requirement_id(requirement), "requirement": requirement,
                                            "policy": "keep", "previous_status": "unverified"})
        for requirement, item in result.items():
            if item["policy"] != "retired":
                item["previous_status"] = observed.get(requirement, "unverified")
    policies = policies or {}
    ids = {item["id"] for item in result.values()}
    if not isinstance(policies, dict) or any(key not in ids or policy not in _POLICIES for key, policy in policies.items()):
        raise MissionError("INVALID_ARGS", "历史要求已更新，请刷新后重新选择保留方式。")
    return [{**item, "policy": policies.get(item["id"], item["policy"])} for item in result.values()]
