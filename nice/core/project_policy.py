"""Phase 4E project-level pre-authorization policy engine (pure Python 3.13 stdlib).

Security invariants (hard fail-closed, non-negotiable):
1. `DEFAULT_PROTECTED_PATH_PATTERNS`, path traversal (`..`), symlink/junction escapes outside the
   isolated worktree, `.git`, Git common dir, and Nice DB/lock files are ALWAYS hard-rejected or
   escalated to explicit human confirmation — NEVER auto-allowed regardless of `allowed_write_globs`.
2. `allow_network` is hard-enforced `False` (`0`) in Phase 4E.
3. No model/agent API may create, modify, or revoke policies; policies are signed strictly by
   human confirmation through the Electron trusted main process native OS dialog.
4. Canonical `policy_version_sha256` binds all policy parameters and is re-verified live on every
   consumption point (tool approval dispatch and local dual-SHA CAS auto-merge).
"""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Sequence
import uuid

from nice.adapters.base import AdapterApprovalRequest, MissionError, QualityGateError
from nice.config import DEFAULT_PROTECTED_PATH_PATTERNS
from nice.core.models import ProjectPolicyRecord, utc_now_iso
from nice.core.quality_gate import normalize_gate_commands
from nice.core.workspace import (
    is_path_within,
    list_commit_diff_changes_nul,
    resolve_git_common_dir,
)

MAX_POLICY_WRITE_GLOBS = 64
MAX_POLICY_COMMAND_PREFIXES = 32
MAX_POLICY_CALLS_PER_MISSION = 64
MAX_POLICY_CONCURRENCY = 4

_SHELL_METACHAR_RE = re.compile(r"(\|\||&&|[|;&<>`\r\n]|\$\()")
_FORBIDDEN_COMMAND_HEADS = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "curl",
        "wget",
        "irm",
        "invoke-webrequest",
        "invoke-restmethod",
        "ssh",
        "scp",
        "sftp",
        "nc",
        "ncat",
        "rm",
        "del",
        "rmdir",
        "remove-item",
        "format",
        "diskpart",
        "shutdown",
        "reg",
        "sudo",
        "su",
        "chmod",
        "chown",
    }
)
_FORBIDDEN_GIT_SUBCOMMANDS = frozenset(
    {
        "push",
        "remote",
        "fetch",
        "pull",
        "clone",
        "config",
        "reset",
        "clean",
        "rebase",
        "checkout",
        "switch",
        "branch",
        "merge",
        "cherry-pick",
        "filter-branch",
        "gc",
        "prune",
        "submodule",
        "worktree",
    }
)
_FILE_WRITE_CATEGORIES = frozenset(
    {
        "file_change",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "create_file",
        "delete_file",
        "apply_patch",
    }
)
def _strip_dot_slash(path_str: str) -> str:
    s = path_str.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


_EXTRA_POLICY_PROTECTED_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "nice/core/project_policy.py",
    "nice/core/workflow_merge.py",
)
_EFFECTIVE_POLICY_PROTECTED_PATTERNS: tuple[str, ...] = (
    *DEFAULT_PROTECTED_PATH_PATTERNS,
    *_EXTRA_POLICY_PROTECTED_PATTERNS,
)


def _matches_protected_pattern(
    rel_posix: str, patterns: Sequence[str] = _EFFECTIVE_POLICY_PROTECTED_PATTERNS
) -> str | None:
    norm = _strip_dot_slash(rel_posix)
    norm_low = norm.lower()
    name_low = Path(norm).name.lower()
    for pat in patterns:
        p = _strip_dot_slash(pat)
        p_low = p.lower()
        if p_low.endswith("/**"):
            prefix = p_low[:-2]
            if norm_low == p_low[:-3] or norm_low.startswith(prefix):
                return pat
        elif p_low.endswith("/"):
            if norm_low == p_low[:-1] or norm_low.startswith(p_low) or f"/{p_low}" in f"/{norm_low}":
                return pat
        elif fnmatch.fnmatch(norm_low, p_low) or fnmatch.fnmatch(name_low, p_low):
            return pat
    return None


def _resolve_strict_in_worktree(raw_target: str, worktree_root: Path) -> tuple[Path | None, str | None]:
    """Resolve `raw_target` via `realpath` strictly inside `worktree_root`; reject NUL, wildcards, escapes."""
    if not isinstance(raw_target, str) or not raw_target.strip():
        return None, "Empty or missing target path."
    cleaned = raw_target.strip()
    if any(ch in cleaned for ch in ("*", "?", "\x00", "\r", "\n")):
        return None, f"Ambiguous wildcard or control character in target path `{cleaned}`."
    # Check raw segments for `..` traversal before realpath resolution as defense-in-depth
    raw_parts = cleaned.replace("\\", "/").split("/")
    if ".." in raw_parts:
        return None, f"Path traversal (`..`) rejected in target path `{cleaned}`."
    wt_real = Path(os.path.realpath(str(worktree_root)))
    cand = Path(cleaned)
    if not cand.is_absolute():
        cand = wt_real / cand
    resolved = Path(os.path.realpath(str(cand)))
    try:
        resolved.relative_to(wt_real)
    except ValueError:
        return None, f"Target path `{cleaned}` resolves outside isolated worktree `{wt_real}` (`{resolved}`)."
    return resolved, None


def compute_repo_common_dir_sha256(repo_root_or_common_dir: Path | str, *, is_common_dir: bool = False) -> str:
    """Compute canonical SHA-256 of `<git-common-dir>` matching Worker `derive_authoritative_db_path`."""
    common_dir = (
        Path(repo_root_or_common_dir).resolve()
        if is_common_dir
        else resolve_git_common_dir(repo_root_or_common_dir)
    )
    return hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string and normalize to timezone-aware UTC `datetime`."""
    if not isinstance(value, str) or not value.strip():
        raise MissionError("INVALID_POLICY_TIMESTAMP", "Policy timestamp must be a non-empty ISO-8601 string.")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise MissionError("INVALID_POLICY_TIMESTAMP", f"Invalid ISO-8601 timestamp `{value}`: {exc}") from exc
    if dt.tzinfo is None:
        raise MissionError("INVALID_POLICY_TIMESTAMP", "Project policy timestamps require an explicit UTC offset.")
    return dt.astimezone(timezone.utc)


def normalize_policy_globs(raw_globs: Sequence[str]) -> tuple[str, ...]:
    """Validate and canonicalize project policy write glob patterns."""
    if not isinstance(raw_globs, (list, tuple)):
        raise MissionError("INVALID_PROJECT_POLICY", "`allowed_write_globs` must be a list of glob strings.")
    if len(raw_globs) > MAX_POLICY_WRITE_GLOBS:
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            f"`allowed_write_globs` exceeds maximum of {MAX_POLICY_WRITE_GLOBS} entries.",
        )
    out: list[str] = []
    for idx, item in enumerate(raw_globs):
        if not isinstance(item, str) or not item.strip():
            raise MissionError("INVALID_PROJECT_POLICY", f"`allowed_write_globs[{idx}]` must be a non-empty string.")
        s = item.strip().replace("\\", "/")
        if len(s) > 256 or any(ch in s for ch in ("\x00", "\r", "\n")):
            raise MissionError("INVALID_PROJECT_POLICY", f"Invalid characters or length in glob `{item}`.")
        if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
            raise MissionError("INVALID_PROJECT_POLICY", f"Absolute glob path `{item}` is forbidden.")
        while s.startswith("./"):
            s = s[2:]
        parts = [p for p in s.split("/") if p]
        if not parts or any(p in ("..", ".") for p in parts):
            raise MissionError("INVALID_PROJECT_POLICY", f"Relative traversal in glob `{item}` is forbidden.")
        norm = "/".join(parts)
        if norm not in out:
            out.append(norm)
    return tuple(out)


def normalize_policy_command_prefixes(raw_prefixes: Sequence[Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    """Validate and canonicalize allowed argv command prefixes (rejecting shell metachars & dangerous heads)."""
    if not isinstance(raw_prefixes, (list, tuple)):
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            "`allowed_command_prefixes` must be a list of argv token arrays.",
        )
    if len(raw_prefixes) > MAX_POLICY_COMMAND_PREFIXES:
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            f"`allowed_command_prefixes` exceeds maximum of {MAX_POLICY_COMMAND_PREFIXES} entries.",
        )
    out: list[tuple[str, ...]] = []
    for idx, entry in enumerate(raw_prefixes):
        if not isinstance(entry, (list, tuple)) or not entry:
            raise MissionError(
                "INVALID_PROJECT_POLICY",
                f"`allowed_command_prefixes[{idx}]` must be a non-empty argv array.",
            )
        if len(entry) > 16:
            raise MissionError(
                "INVALID_PROJECT_POLICY",
                f"`allowed_command_prefixes[{idx}]` exceeds max 16 argv tokens.",
            )
        tokens: list[str] = []
        for tok in entry:
            if not isinstance(tok, str) or not tok.strip() or len(tok) > 128:
                raise MissionError("INVALID_PROJECT_POLICY", f"Invalid token in command prefix #{idx}.")
            t = tok.strip()
            if "\x00" in t or _SHELL_METACHAR_RE.search(t):
                raise MissionError(
                    "INVALID_PROJECT_POLICY",
                    f"Shell metacharacter forbidden in command prefix `{t}`.",
                )
            tokens.append(t)
        head_base = Path(tokens[0]).name.lower()
        if head_base in _FORBIDDEN_COMMAND_HEADS:
            raise MissionError(
                "INVALID_PROJECT_POLICY",
                f"Command executable `{tokens[0]}` is forbidden in project pre-authorization policies.",
            )
        if head_base in ("git", "git.exe"):
            if len(tokens) < 2 or tokens[1].lower() in _FORBIDDEN_GIT_SUBCOMMANDS:
                raise MissionError(
                    "INVALID_PROJECT_POLICY",
                    f"Git command prefix `{' '.join(tokens)}` is forbidden in project pre-authorization policies.",
                )
        tup = tuple(tokens)
        if tup not in out:
            out.append(tup)
    return tuple(out)


def compute_policy_version_sha256(
    *,
    repo_common_dir_sha256: str,
    target_branch: str,
    allowed_write_globs_json: str,
    allowed_command_prefixes_json: str,
    frozen_gate_commands_sha256: str,
    max_calls_per_mission: int,
    max_concurrency: int,
    allow_network: bool,
    auto_merge_local: bool,
    expires_at: str,
) -> str:
    """Compute canonical SHA-256 fingerprint binding all immutable policy terms."""
    payload = {
        "schema": "nice.project_policy.v1",
        "repo_common_dir_sha256": str(repo_common_dir_sha256),
        "target_branch": str(target_branch),
        "allowed_write_globs_json": str(allowed_write_globs_json),
        "allowed_command_prefixes_json": str(allowed_command_prefixes_json),
        "frozen_gate_commands_sha256": str(frozen_gate_commands_sha256),
        "max_calls_per_mission": int(max_calls_per_mission),
        "max_concurrency": int(max_concurrency),
        "allow_network": bool(allow_network),
        "auto_merge_local": bool(auto_merge_local),
        "expires_at": str(expires_at),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_signed_project_policy(
    *,
    repo_common_dir_sha256: str,
    target_branch: str,
    allowed_write_globs: Sequence[str],
    allowed_command_prefixes: Sequence[Sequence[str]] = (),
    gate_commands: Sequence[Any] = (),
    max_calls_per_mission: int = 16,
    max_concurrency: int = 2,
    allow_network: bool = False,
    auto_merge_local: bool = False,
    expires_at: str,
    signed_by_human: bool = True,
    signed_at: str | None = None,
    policy_id: str | None = None,
) -> ProjectPolicyRecord:
    """Validate inputs and construct a canonically hashed, human-signed `ProjectPolicyRecord`."""
    if not signed_by_human:
        raise MissionError(
            "POLICY_HUMAN_SIGNATURE_REQUIRED",
            "Project pre-authorization policies MUST be explicitly signed by a human.",
        )
    if allow_network:
        raise MissionError(
            "POLICY_NETWORK_FORBIDDEN",
            "Phase 4E strictly enforces `allow_network=False`; network pre-authorization is forbidden.",
        )
    repo_sha = str(repo_common_dir_sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", repo_sha):
        raise MissionError("INVALID_PROJECT_POLICY", "`repo_common_dir_sha256` must be a 64-hex SHA-256.")
    branch = str(target_branch or "").strip()
    if not branch or len(branch) > 200 or any(ch in branch for ch in ("\x00", "\r", "\n", " ")):
        raise MissionError("INVALID_PROJECT_POLICY", "`target_branch` must be a valid branch name.")
    if isinstance(max_calls_per_mission, bool) or not isinstance(max_calls_per_mission, int) or not (1 <= max_calls_per_mission <= MAX_POLICY_CALLS_PER_MISSION):
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            f"`max_calls_per_mission` must be an integer between 1 and {MAX_POLICY_CALLS_PER_MISSION}.",
        )
    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or not (1 <= max_concurrency <= MAX_POLICY_CONCURRENCY):
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            f"`max_concurrency` must be an integer between 1 and {MAX_POLICY_CONCURRENCY}.",
        )

    globs = normalize_policy_globs(allowed_write_globs)
    if not globs:
        raise MissionError("INVALID_PROJECT_POLICY", "`allowed_write_globs` must contain at least one pattern.")
    cmd_prefixes = normalize_policy_command_prefixes(allowed_command_prefixes)

    norm_gates, gates_sha = normalize_gate_commands(gate_commands)
    gates_json = json.dumps(norm_gates, ensure_ascii=False, separators=(",", ":"))
    if auto_merge_local and not norm_gates:
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            "`auto_merge_local=True` requires frozen L2 `gate_commands` to be configured in the policy.",
        )

    eff_signed_at = signed_at or utc_now_iso()
    signed_dt = parse_utc_iso(eff_signed_at)
    expires_dt = parse_utc_iso(expires_at)
    if expires_dt <= signed_dt:
        raise MissionError(
            "INVALID_PROJECT_POLICY",
            "`expires_at` must be strictly later than `signed_at`.",
        )

    globs_json = json.dumps(list(globs), ensure_ascii=False, separators=(",", ":"))
    cmds_json = json.dumps([list(p) for p in cmd_prefixes], ensure_ascii=False, separators=(",", ":"))
    eff_expires_iso = expires_dt.isoformat()
    version_sha = compute_policy_version_sha256(
        repo_common_dir_sha256=repo_sha,
        target_branch=branch,
        allowed_write_globs_json=globs_json,
        allowed_command_prefixes_json=cmds_json,
        frozen_gate_commands_sha256=gates_sha,
        max_calls_per_mission=max_calls_per_mission,
        max_concurrency=max_concurrency,
        allow_network=False,
        auto_merge_local=bool(auto_merge_local),
        expires_at=eff_expires_iso,
    )
    return ProjectPolicyRecord(
        policy_id=policy_id or f"pol_{uuid.uuid4().hex[:14]}",
        repo_common_dir_sha256=repo_sha,
        policy_version_sha256=version_sha,
        target_branch=branch,
        allowed_write_globs_json=globs_json,
        allowed_command_prefixes_json=cmds_json,
        frozen_gate_commands_json=gates_json,
        frozen_gate_commands_sha256=gates_sha,
        max_calls_per_mission=max_calls_per_mission,
        max_concurrency=max_concurrency,
        allow_network=False,
        auto_merge_local=bool(auto_merge_local),
        signed_by_human=True,
        signed_at=signed_dt.isoformat(),
        expires_at=eff_expires_iso,
        revoked_at=None,
        revoke_reason="",
    )


def is_policy_currently_valid(
    policy: ProjectPolicyRecord | None,
    *,
    now_iso: str | None = None,
    expected_repo_common_dir_sha256: str | None = None,
    expected_policy_version_sha256: str | None = None,
    expected_target_branch: str | None = None,
    expected_gate_commands_sha256: str | None = None,
    require_auto_merge_local: bool = False,
) -> tuple[bool, str]:
    """Fail-closed live validity & tamper verification for a persisted `ProjectPolicyRecord`."""
    if policy is None:
        return False, "POLICY_NOT_FOUND"
    if not policy.signed_by_human:
        return False, "POLICY_NOT_HUMAN_SIGNED"
    if policy.allow_network:
        return False, "POLICY_NETWORK_FORBIDDEN"
    if policy.revoked_at is not None and str(policy.revoked_at).strip():
        return False, "POLICY_REVOKED"

    try:
        stored_gates = json.loads(policy.frozen_gate_commands_json)
        if not isinstance(stored_gates, list):
            return False, "POLICY_VERSION_TAMPERED"
        canonical, actual_sha = normalize_gate_commands(stored_gates)
        if canonical != stored_gates or actual_sha != policy.frozen_gate_commands_sha256:
            return False, "POLICY_VERSION_TAMPERED"
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, QualityGateError):
        return False, "POLICY_VERSION_TAMPERED"

    recomputed = compute_policy_version_sha256(
        repo_common_dir_sha256=policy.repo_common_dir_sha256,
        target_branch=policy.target_branch,
        allowed_write_globs_json=policy.allowed_write_globs_json,
        allowed_command_prefixes_json=policy.allowed_command_prefixes_json,
        frozen_gate_commands_sha256=policy.frozen_gate_commands_sha256,
        max_calls_per_mission=policy.max_calls_per_mission,
        max_concurrency=policy.max_concurrency,
        allow_network=policy.allow_network,
        auto_merge_local=policy.auto_merge_local,
        expires_at=policy.expires_at,
    )
    if recomputed != policy.policy_version_sha256:
        return False, "POLICY_VERSION_TAMPERED"

    if expected_policy_version_sha256 is not None and policy.policy_version_sha256 != expected_policy_version_sha256:
        return False, "POLICY_VERSION_MISMATCH"
    if expected_repo_common_dir_sha256 is not None and policy.repo_common_dir_sha256 != expected_repo_common_dir_sha256:
        return False, "POLICY_REPO_MISMATCH"
    if expected_target_branch is not None and policy.target_branch != expected_target_branch:
        return False, "POLICY_TARGET_BRANCH_MISMATCH"
    if expected_gate_commands_sha256 is not None and policy.frozen_gate_commands_sha256:
        if policy.frozen_gate_commands_sha256 != expected_gate_commands_sha256:
            return False, "POLICY_GATE_COMMANDS_MISMATCH"
    if require_auto_merge_local and not policy.auto_merge_local:
        return False, "POLICY_AUTO_MERGE_DISABLED"

    try:
        now_dt = parse_utc_iso(now_iso or utc_now_iso())
        exp_dt = parse_utc_iso(policy.expires_at)
    except MissionError:
        return False, "POLICY_INVALID_EXPIRY"
    if exp_dt <= now_dt:
        return False, "POLICY_EXPIRED"

    return True, "OK"


def _glob_matches_rel_path(rel_posix: str, pattern: str) -> bool:
    """Segment-aware glob matcher (`**` crosses dirs, single `*` stays within one path segment)."""
    norm = _strip_dot_slash(rel_posix)
    pat = _strip_dot_slash(pattern)
    if not norm or not pat:
        return False
    # Build anchored regex from glob segments so `*` never crosses `/` while `**` matches 0+ segments
    p_segs = pat.split("/")
    regex_parts: list[str] = ["^"]
    for idx, seg in enumerate(p_segs):
        is_last = idx == len(p_segs) - 1
        if seg == "**":
            if is_last:
                regex_parts.append(".*")
            else:
                regex_parts.append("(?:.+/)?")
        else:
            seg_re = "".join(
                "[^/]*" if ch == "*" else ("[^/]" if ch == "?" else re.escape(ch))
                for ch in seg
            )
            regex_parts.append(seg_re)
            if not is_last:
                regex_parts.append("/")
    regex_parts.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.match("".join(regex_parts), norm, flags=flags) is not None


def _load_policy_globs(policy: ProjectPolicyRecord) -> tuple[str, ...]:
    try:
        raw = json.loads(policy.allowed_write_globs_json or "[]")
    except Exception:
        return ()
    if not isinstance(raw, list):
        return ()
    try:
        return normalize_policy_globs(raw)
    except MissionError:
        return ()


def evaluate_policy_path(
    raw_target: str,
    *,
    worktree_root: Path | str,
    policy: ProjectPolicyRecord,
    forbidden_roots: Sequence[Path | str] = (),
    protected_path_patterns: Sequence[str] = _EFFECTIVE_POLICY_PROTECTED_PATTERNS,
) -> tuple[str, str]:
    """Evaluate a target path against hard security boundaries + project policy globs.

    Returns `(action, reason)` where `action` in `('allow', 'prompt_human', 'deny')`.
    """
    wt_real = Path(os.path.realpath(str(worktree_root)))
    resolved, err = _resolve_strict_in_worktree(raw_target, wt_real)
    if err is not None or resolved is None:
        return "deny", f"Hard-denied by policy path guard: {err}"

    forbidden: list[Path] = [Path(os.path.realpath(str(wt_real / ".git")))]
    try:
        common_git = resolve_git_common_dir(wt_real)
        forbidden.append(Path(os.path.realpath(str(common_git))))
    except Exception:
        pass
    for root in forbidden_roots:
        if root:
            forbidden.append(Path(os.path.realpath(str(root))))

    for froot in forbidden:
        try:
            resolved.relative_to(froot)
            return "deny", f"Hard-denied: target `{resolved}` touches forbidden root `{froot}`."
        except ValueError:
            pass

    rel_posix = resolved.relative_to(wt_real).as_posix()
    # Hard red line: `DEFAULT_PROTECTED_PATH_PATTERNS` ALWAYS escalates to human, regardless of `allowed_write_globs`!
    prot_hit = _matches_protected_pattern(rel_posix, protected_path_patterns)
    if prot_hit is not None:
        return (
            "prompt_human",
            f"Protected path `{rel_posix}` (pattern `{prot_hit}`) cannot be pre-authorized by project policy; human confirmation required.",
        )

    globs = _load_policy_globs(policy)
    if any(_glob_matches_rel_path(rel_posix, g) for g in globs):
        return "allow", f"Path `{rel_posix}` authorized by signed project policy `{policy.policy_id}`."

    return (
        "prompt_human",
        f"Path `{rel_posix}` is outside project policy `allowed_write_globs`; human confirmation required.",
    )


def evaluate_policy_command(
    command: str | None,
    *,
    policy: ProjectPolicyRecord,
    protected_path_patterns: Sequence[str] = _EFFECTIVE_POLICY_PROTECTED_PATTERNS,
) -> tuple[str, str]:
    """A textual command prefix is not an enforced filesystem or network sandbox."""
    return "prompt_human", "Project policies never authorize shell commands; explicit human approval required."


def evaluate_policy_approval_request(
    req: AdapterApprovalRequest,
    *,
    worktree_root: Path | str,
    policy: ProjectPolicyRecord,
    forbidden_roots: Sequence[Path | str] = (),
) -> tuple[str, str]:
    """Evaluate a full `AdapterApprovalRequest` under a signed `ProjectPolicyRecord`.

    Returns `(action, reason)` in `('allow', 'prompt_human', 'deny')`.
    """
    wt_real = Path(os.path.realpath(str(worktree_root)))
    if req.cwd and not is_path_within(req.cwd, wt_real):
        return "deny", f"Hard-denied: request cwd `{req.cwd}` escapes isolated worktree `{wt_real}`."

    for scope in req.granted_scope:
        if not scope:
            continue
        if scope == "network:enabled" or scope.startswith("special:") or scope.startswith("glob:"):
            return "deny", f"Hard-denied: scope `{scope}` is forbidden under project policy."
        if not is_path_within(scope, wt_real):
            return "deny", f"Hard-denied: granted scope `{scope}` escapes isolated worktree `{wt_real}`."

    if req.category in ("network", "elevated_permission", "mcp", "permissions"):
        return (
            "prompt_human",
            f"Approval category `{req.category}` cannot be auto-allowed by project policy; human confirmation required.",
        )

    is_command = req.category == "command_execution" or bool(req.command)
    is_file_op = not is_command and req.category in _FILE_WRITE_CATEGORIES

    if is_file_op:
        if not req.target_paths:
            return "deny", "Hard-denied: file write request omitted `target_paths`."
        # A directory grant is a broader permission than an individual file edit.
        if req.granted_scope:
            return "prompt_human", "A filesystem scope grant requires explicit human approval."
        for raw_t in req.target_paths:
            act, reason = evaluate_policy_path(
                raw_t,
                worktree_root=wt_real,
                policy=policy,
                forbidden_roots=forbidden_roots,
            )
            if act != "allow":
                return act, reason
        if (req.cwd and Path(req.cwd).resolve() != wt_real
                and any(not Path(target).is_absolute() for target in req.target_paths)):
            return "prompt_human", "Relative file effects outside the session root require human confirmation."
        if not req.project_file_paths or set(req.project_file_paths) != set(req.target_paths):
            return "prompt_human", "File operation effects are incomplete or unsupported; human confirmation required."
        return "allow", f"File write targets authorized by signed project policy `{policy.policy_id}`."

    if is_command:
        for raw_t in req.target_paths:
            act, reason = evaluate_policy_path(
                raw_t,
                worktree_root=wt_real,
                policy=policy,
                forbidden_roots=forbidden_roots,
            )
            if act != "allow":
                return act, reason
        return evaluate_policy_command(req.command, policy=policy)

    return "prompt_human", f"Unhandled approval category `{req.category}` requires human confirmation."


def verify_policy_allows_commit_diff_paths(
    repo_root: Path | str,
    base_sha: str,
    head_sha: str,
    *,
    policy: ProjectPolicyRecord,
    protected_path_patterns: Sequence[str] = _EFFECTIVE_POLICY_PROTECTED_PATTERNS,
) -> tuple[bool, str, list[str]]:
    """Verify under fixed SHAs via `list_commit_diff_changes_nul` that ALL changed paths satisfy policy & red lines."""
    changes = list_commit_diff_changes_nul(repo_root, base_sha, head_sha)
    if not changes:
        return False, "POLICY_AUTO_MERGE_EMPTY_DIFF", []

    globs = _load_policy_globs(policy)
    all_paths: list[str] = []
    for _status, paths in changes:
        for raw_p in paths:
            if "\x00" in raw_p or raw_p.startswith("/") or re.match(r"^[A-Za-z]:", raw_p):
                return False, f"POLICY_AUTO_MERGE_INVALID_PATH:{raw_p}", all_paths
            norm = _strip_dot_slash(raw_p)
            segs = [s for s in norm.split("/") if s]
            if not segs or any(s in ("..", ".") for s in segs) or segs[0].lower() == ".git":
                return False, f"POLICY_AUTO_MERGE_FORBIDDEN_PATH:{norm}", all_paths
            if norm not in all_paths:
                all_paths.append(norm)
            prot_hit = _matches_protected_pattern(norm, protected_path_patterns)
            if prot_hit is not None:
                return (
                    False,
                    f"POLICY_AUTO_MERGE_PROTECTED_PATH:{norm} ({prot_hit})",
                    all_paths,
                )
            if not any(_glob_matches_rel_path(norm, g) for g in globs):
                return (
                    False,
                    f"POLICY_AUTO_MERGE_PATH_OUT_OF_SCOPE:{norm}",
                    all_paths,
                )

    return True, "OK", all_paths


def serialize_project_policy(policy: ProjectPolicyRecord, *, now_iso: str | None = None) -> dict[str, Any]:
    """Serialize `ProjectPolicyRecord` for Desktop IPC/UI display."""
    valid, validity_reason = is_policy_currently_valid(policy, now_iso=now_iso)
    try:
        globs = json.loads(policy.allowed_write_globs_json or "[]")
    except Exception:
        globs = []
    try:
        cmd_prefixes = json.loads(policy.allowed_command_prefixes_json or "[]")
    except Exception:
        cmd_prefixes = []
    try:
        gates = json.loads(policy.frozen_gate_commands_json or "[]")
    except Exception:
        gates = []
    return {
        "policy_id": policy.policy_id,
        "repo_common_dir_sha256": policy.repo_common_dir_sha256,
        "policy_version_sha256": policy.policy_version_sha256,
        "target_branch": policy.target_branch,
        "allowed_write_globs": globs if isinstance(globs, list) else [],
        "allowed_command_prefixes": cmd_prefixes if isinstance(cmd_prefixes, list) else [],
        "frozen_gate_commands": gates if isinstance(gates, list) else [],
        "frozen_gate_commands_sha256": policy.frozen_gate_commands_sha256,
        "max_calls_per_mission": int(policy.max_calls_per_mission),
        "max_concurrency": int(policy.max_concurrency),
        "allow_network": False,
        "auto_merge_local": bool(policy.auto_merge_local),
        "signed_by_human": bool(policy.signed_by_human),
        "signed_at": policy.signed_at,
        "expires_at": policy.expires_at,
        "revoked_at": policy.revoked_at,
        "revoke_reason": policy.revoke_reason,
        "currently_valid": bool(valid),
        "validity_reason": validity_reason,
    }
