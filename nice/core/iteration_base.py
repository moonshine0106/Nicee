"""Validate the exact candidate commit selected as a new workflow's starting point."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
from typing import Any, Iterator
import uuid

from nice.adapters.base import MissionError
from nice.adapters.registry import ACTIVE_PROVIDERS
from nice.core.models import MissionRecord, WorkflowRunRecord
from nice.core.store import NiceStore
from nice.core.workspace import (
    LockContext,
    _run_git_raw,
    is_commit_ancestor_of_commit,
    resolve_git_common_dir,
    verify_safe_git_context,
)


def _require_commit(root: Path, sha: str) -> None:
    if isinstance(sha, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        rc, out, _ = _run_git_raw(root, "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}")
        if rc == 0 and out.strip() == sha:
            return
    raise MissionError("ITERATION_SOURCE_COMMIT_MISSING", "选定版本的提交已不可用，请重新选择候选版本。")


def _target_head(root: Path, branch: str) -> str:
    rc, out, _ = _run_git_raw(root, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}^{{commit}}")
    if rc != 0 or not out.strip():
        raise MissionError("ITERATION_SOURCE_TARGET_MISSING", f"目标分支 `{branch}` 已不可用，请更新基线后重试。")
    return out.strip()


def validate_iteration_source(
    store: NiceStore, root: Path, mid: str, candidate_id: str, candidate_head_sha: str,
) -> dict[str, Any]:
    """Resolve a user-selected, same-project candidate by its immutable identity."""
    root = root.resolve()
    mission = store.get_mission(mid)
    run = store.get_workflow_run(mid)
    candidate = store.get_workflow_candidate(candidate_id)
    if (
        mission is None or run is None or candidate is None or candidate.mission_id != mid
        or Path(mission.repo_root).resolve() != root
    ):
        raise MissionError("ITERATION_SOURCE_NOT_FOUND", "当前项目中找不到选定的任务版本。")
    if Path(mission.repo_common_dir).resolve() != resolve_git_common_dir(root).resolve():
        raise MissionError("ITERATION_SOURCE_NOT_FOUND", "选定版本所属的 Git 仓库已变化。")
    if run.status not in ("completed", "paused_for_human"):
        raise MissionError("ITERATION_SOURCE_NOT_READY", "来源任务仍未完成或暂停，请在任务停下来后重试。")
    if candidate.status not in ("active", "ready_to_merge", "superseded"):
        raise MissionError("ITERATION_SOURCE_UNAVAILABLE", "选定的未合并版本已不可用，请重新选择。")
    if candidate_head_sha != candidate.candidate_head_sha:
        raise MissionError("ITERATION_SOURCE_STALE", "选定版本的提交号与记录不一致，请刷新后重新选择。")

    _require_commit(root, candidate_head_sha)
    original_base = candidate.target_base_commit_sha
    _require_commit(root, original_base)
    target = _target_head(root, mission.target_branch)
    if not (
        is_commit_ancestor_of_commit(root, original_base, target)
        and is_commit_ancestor_of_commit(root, target, candidate_head_sha)
    ):
        raise MissionError("ITERATION_SOURCE_BASE_CHANGED", "目标分支与选中版本已经分叉。请先为该候选更新基线（Rebase），再从新版本继续。")
    if target == candidate_head_sha:
        raise MissionError("ITERATION_SOURCE_UNAVAILABLE", "目标分支已经包含选定版本，请从当前项目版本开始。")

    try:
        providers = json.loads(candidate.contributing_providers_json)
    except (TypeError, ValueError):
        providers = None
    if (
        not isinstance(providers, list) or not providers
        or any(not isinstance(provider, str) or provider not in ACTIVE_PROVIDERS for provider in providers)
    ):
        raise MissionError("MISSING_CANDIDATE_PROVENANCE", "无法确认选中版本的代码贡献者，请重新选择可审阅的版本。")

    return {
        "mission_id": mid,
        "candidate_id": candidate_id,
        "candidate_head_sha": candidate_head_sha,
        "node_id": candidate.node_id,
        "version_no": candidate.version_no,
        "target_base_commit_sha": original_base,
        "target_branch": mission.target_branch,
        "current_target_commit_sha": target,
        "contributing_providers": providers,
        "is_high_risk": candidate.is_high_risk,
    }


def frozen_iteration_source(run: WorkflowRunRecord | None) -> dict[str, Any] | None:
    if run is None:
        return None
    iteration = json.loads(run.snapshot_json or "{}").get("iteration") or {}
    return iteration.get("source")


def require_iteration_baseline(repo: Path, mission: MissionRecord, source: dict[str, Any]) -> str:
    """Return the selected commit only while the new mission's target binding is current."""
    sha = source["candidate_head_sha"]
    _require_commit(repo, sha)
    target = _target_head(repo, mission.target_branch)
    if (
        source["target_branch"] != mission.target_branch
        or target != source["current_target_commit_sha"]
        or target != mission.base_commit_sha
        or not is_commit_ancestor_of_commit(repo, target, sha)
    ):
        raise MissionError("ITERATION_SOURCE_BASE_CHANGED", "新任务的目标分支已变化。请先更新候选基线，再从可用版本继续。")
    return sha


@contextmanager
def iteration_read_checkout(repo: Path, root: Path, sha: str, lock: LockContext) -> Iterator[Path]:
    """Use an exact, disposable detached checkout without borrowing a candidate worktree."""
    path = root / f"iteration-read-{uuid.uuid4().hex[:12]}"
    with lock.repo_lock(repo, timeout=15.0):
        _require_commit(repo, sha)
        args = verify_safe_git_context(repo, trees_to_scan=(sha,), lock_context=lock)
        root.mkdir(parents=True, exist_ok=True)
        rc, _, _ = _run_git_raw(repo, "worktree", "add", "--detach", str(path), sha, safe_prefix_extra=args)
        if rc != 0:
            raise MissionError("ITERATION_READ_CHECKOUT_FAILED", "无法为选定提交建立只读工作树。")
    try:
        yield path
    finally:
        with lock.worktree_lock(path, timeout=15.0), lock.repo_lock(repo, timeout=15.0):
            args = verify_safe_git_context(repo, lock_context=lock)
            rc, _, _ = _run_git_raw(repo, "worktree", "remove", str(path), safe_prefix_extra=args)
            if rc != 0:
                raise MissionError("ITERATION_READ_CHECKOUT_CHANGED", "只读工作树无法清理，已保留其中的改动。")
