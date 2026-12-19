"""Read a file-level diff between two immutable candidate commits without a checkout."""
from pathlib import Path

from nice.adapters.base import MissionError
from nice.core.iteration_base import _require_commit
from nice.core.store import NiceStore
from nice.core.workspace import _run_git_raw_bytes, resolve_git_common_dir


def version_file_changes(store: NiceStore, root: Path, left: dict, right: dict) -> dict:
    common = resolve_git_common_dir(root).resolve()
    commits = []
    branches = set()
    with store.read_snapshot():
        for ref in (left, right):
            if not isinstance(ref, dict) or not isinstance(ref.get("candidate_id"), str):
                raise MissionError("INVALID_ARGS", "请选择需要比较的两个版本。")
            candidate = store.get_workflow_candidate(ref["candidate_id"])
            if (not candidate or candidate.mission_id != ref.get("mission_id")
                    or candidate.candidate_head_sha != ref.get("candidate_head_sha")):
                raise MissionError("STALE_VERSION", "版本已变化，请重新选择。")
            mission = store.get_mission(candidate.mission_id)
            if (not mission or Path(mission.repo_root).resolve() != root.resolve()
                    or Path(mission.repo_common_dir).resolve() != common):
                raise MissionError("WORKSPACE_MISMATCH", "请从当前项目中选择版本。")
            commits.append(candidate.candidate_head_sha)
            branches.add(mission.target_branch)
    if len(branches) != 1:
        raise MissionError("BRANCH_MISMATCH", "仅可比较同一目标分支的版本。")
    for sha in commits:
        _require_commit(root, sha)
    code, data, _ = _run_git_raw_bytes(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status",
        "-z", *commits, "--", timeout=12,
    )
    if code:
        raise MissionError("DIFF_UNAVAILABLE", "无法读取这两个提交之间的文件变化。")
    fields = data.split(b"\0")
    changes = []
    # Bound the reply by both file count and encoded size. Paths can contain tabs or newlines.
    size = 0
    for index in range(0, len(fields) - 1, 2):
        name = fields[index + 1]
        size += len(name)
        if len(changes) >= 500 or size > 128_000:
            return {"changes": changes, "truncated": True}
        changes.append({"status": fields[index].decode("ascii"), "path": name.decode("utf-8", "replace")})
    return {"changes": changes, "truncated": False}
