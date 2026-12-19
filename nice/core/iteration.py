"""Preview a continuation locally, then re-resolve the exact inputs at launch."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from nice.adapters.base import MissionError
from nice.core.iteration_base import validate_iteration_source
from nice.core.iteration_changes import recommend_changes
from nice.core.iteration_requirements import iteration_requirements, requirements_prompt
from nice.core.iteration_routes import iteration_graph, iteration_options
from nice.core.workflow_candidates import parse_gate_commands_from_run
from nice.core.workspace import get_branch_head_sha


def iteration_summary(snapshot: dict) -> dict:
    """Only export lineage and the short user request, never the embedded template."""
    parent = snapshot.get("parent_mission_id")
    if not parent:
        return {}
    source = (snapshot.get("iteration") or {}).get("source") or {}
    return {
        "parent_mission_id": parent,
        **({"goal": snapshot["wish_text"]} if snapshot.get("wish_text") else {}),
        **({"source_version": source["version_no"], "source_node": source["node_id"],
            "source_sha": source["candidate_head_sha"]} if source else {}),
    }


def prepare_iteration(store, root: Path, mid: str, generation: int, request: str,
                      choice: dict, catalog, *, preview: bool):
    """The renderer supplies a selection, not a Git ref, prompt, graph or approval."""
    if not isinstance(choice, dict) or set(choice) - {"source", "policies", "route", "token"}:
        raise MissionError("INVALID_ARGS", "续改设置无效，请重新选择版本。")
    parent = store.get_mission(mid)
    run = store.get_workflow_run(mid)
    if (not parent or not run or Path(parent.repo_root).resolve() != root.resolve()
            or parent.owner_generation != generation):
        raise MissionError("INVALID_PARENT_MISSION", "原任务已变化，请重新打开。")
    snapshot = json.loads(run.snapshot_json)
    snapshot["gate_commands"] = parse_gate_commands_from_run(run)
    ref = choice.get("source")
    source = None
    if ref is not None:
        if (not isinstance(ref, dict) or set(ref) != {"candidate_id", "candidate_head_sha"}
                or not all(isinstance(v, str) and 0 < len(v) <= 128 for v in ref.values())):
            raise MissionError("INVALID_ARGS", "请选择一个有效的候选版本。")
        source = validate_iteration_source(store, root, mid, **ref)
    elif run.status != "completed":
        raise MissionError("INVALID_PARENT_MISSION", "从目标分支继续需要先完成原任务。")
    if any(a.status in ("executing_git", "ref_landed") for a in store.list_workflow_merge_authorizations(mid)):
        raise MissionError("ITERATION_MERGE_PENDING", "上次合并还在处理中，请稍后继续。")
    policies = choice.get("policies", {})
    if (not isinstance(policies, dict) or len(policies) > 128
            or any(not isinstance(k, str) or len(k) > 128 or v not in ("keep", "flexible", "retired")
                   for k, v in policies.items())):
        raise MissionError("INVALID_ARGS", "历史需求设置无效。")
    history = iteration_requirements(store, mid, source["candidate_id"] if source else None)
    items, new_requirements, effective_request = recommend_changes(history, request, policies)
    if set(policies) - {item["id"] for item in items}:
        raise MissionError("ITERATION_CHANGED", "历史需求已变化，请刷新后再试。")
    tip = source["current_target_commit_sha"] if source else get_branch_head_sha(root, run.target_branch)
    origin = (f"从所选版本 {source['candidate_head_sha']} 继续修改，保留该版本的无关改动。"
              if source else "基于目标分支最新版本修改，保留无关改动。")
    modifications = f"本次修改要求：{effective_request}\n" if effective_request else ""
    prompt = f"{modifications}{origin}\n{requirements_prompt(items)}".strip()
    context = {**(source or {}), "goal": prompt, "models_catalog": catalog or []}
    routes = iteration_options(snapshot, effective_request, context)
    proposal = {"source": source, "target_branch": run.target_branch, "target_sha": tip,
                "requirements": items, "new_requirements": new_requirements, **routes}
    # A delayed preview, a rebased version or a concurrent policy change must never start a different job.
    payload = json.dumps([mid, generation, run.snapshot_sha256, run.gate_commands_sha256,
                          request, proposal, catalog or []], sort_keys=True, ensure_ascii=False)
    token = hashlib.sha256(payload.encode()).hexdigest()
    if preview:
        return {**proposal, "token": token}
    if choice.get("token") != token:
        raise MissionError("ITERATION_CHANGED", "版本、需求或路线已变化，请刷新预览后再启动。")
    route = choice.get("route", "auto")
    if route == "auto":
        route = routes["recommended"]
    option = next((item for item in routes["options"] if item["id"] == route), None)
    if not option:
        raise MissionError("INVALID_ARGS", "该任务不支持所选流程。")
    graph = iteration_graph(snapshot, effective_request, context, route)
    frozen = {
        "source": source, "requirements": items, "new_requirements": new_requirements,
        "route": route, "label": option["label"],
        "calls": option["calls"], "target_sha": tip,
        "high_risk": snapshot.get("planning_risk_level") == "high" or bool(source and source.get("is_high_risk")),
        "template": (snapshot.get("iteration") or {}).get("template") or snapshot["workflow"],
    }
    return {
        "repo_path": str(root), "prompt": prompt, "title": request[:72],
        "parent_mission_id": mid, "wish_text": request, "target_branch": run.target_branch,
        "workflow": graph, "workflow_source": snapshot.get("workflow_source", "manual"),
        "allow_write": snapshot.get("allow_write", True), "max_concurrency": run.max_concurrency,
        "enforce_generated_policy": snapshot.get("enforce_generated_policy", False),
        "declared_protected_paths": snapshot.get("declared_protected_paths", []),
        "gate_mode": snapshot.get("gate_mode", "local"),
        "gate_commands": snapshot["gate_commands"], "gate_source": snapshot.get("gate_source", "auto"),
        **({"project_policy_id": snapshot["project_policy_id"]} if snapshot.get("project_policy_id") else {}),
    }, frozen
