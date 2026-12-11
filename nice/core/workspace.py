"""Strict workspace isolation verification and path boundary enforcement.

Hardened verification chain (fail-closed):
1. Target directory must exist and be the root of a Git working tree (`rev-parse --show-toplevel`).
2. `git worktree list --porcelain` must explicitly list this exact path as a *linked* worktree
   (NOT the primary worktree entry, and NOT a Git submodule).
3. `git rev-parse --git-dir` must resolve strictly inside `<git-common-dir>/worktrees/`.
4. `git symbolic-ref --quiet --short HEAD` must succeed (rejects detached HEAD) and the branch
   must NOT be a protected branch (`main`, `master`).
5. If `expected_repo_root` is provided, its common Git dir must match this worktree's common dir.
6. If any step cannot be confirmed, `is_isolated_worktree` MUST be False (fallback to strict mode).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Sequence
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from nice.adapters.base import LockContendedError, MergeOutcomeUnknownError, MergePreconditionError, WorkspaceIsolationError
from nice.core.models import CommitDiffBundle, GitSnapshot, ManagedWorktreeRecord, TaskStatus

_HOOKS_NULL = "NUL" if os.name == "nt" else "/dev/null"
_SANDBOX_INIT_LOCK = threading.Lock()
_SAFE_GIT_SANDBOX_CACHE: dict[int, tuple[Path, Path, Path]] = {}


def _ensure_safe_git_sandbox() -> tuple[Path, Path, Path]:
    """Return `(safe_home_dir, empty_gitconfig, empty_gitattributes)` isolated from user/system files."""
    pid = os.getpid()
    cached = _SAFE_GIT_SANDBOX_CACHE.get(pid)
    if cached is not None and all(p.exists() for p in cached):
        return cached
    with _SANDBOX_INIT_LOCK:
        cached = _SAFE_GIT_SANDBOX_CACHE.get(pid)
        if cached is not None and all(p.exists() for p in cached):
            return cached
        safe_dir = Path(tempfile.gettempdir()) / f"nice-safe-git-{pid}"
        safe_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(safe_dir, 0o700)
        except OSError:
            pass
        empty_cfg = safe_dir / "empty_gitconfig"
        if not empty_cfg.exists():
            empty_cfg.write_bytes(b"")
        empty_attr = safe_dir / "empty_gitattributes"
        if not empty_attr.exists():
            empty_attr.write_bytes(b"")
        res = (safe_dir, empty_cfg, empty_attr)
        _SAFE_GIT_SANDBOX_CACHE[pid] = res
        return res


def _build_safe_git_prefix() -> tuple[str, ...]:
    _, _, empty_attr = _ensure_safe_git_sandbox()
    return (
        "-c",
        f"core.hooksPath={_HOOKS_NULL}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.sshCommand=false",
        "-c",
        "core.pager=cat",
        "-c",
        "diff.external=",
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "credential.helper=",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "safe.bareRepository=explicit",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.quotePath=false",
        "-c",
        f"core.attributesFile={empty_attr}",
        "-c",
        "filter.lfs.process=",
        "-c",
        "filter.lfs.clean=",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.required=false",
        "-c",
        "uploadpack.packObjectsHook=",
    )


# Exported baseline frozen `-c` overrides (expanded dynamically per host repo via `verify_safe_git_context`).
_SAFE_GIT_PREFIX = _build_safe_git_prefix()

_ENV_ALLOWLIST = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "PATHEXT",
    "WINDIR",
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
)

_HOSTILE_GIT_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_SUPER_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_EXTERNAL_DIFF",
    "GIT_ATTR_NOSYSTEM",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_EXEC_PATH",
)


@dataclass(frozen=True)
class WorkspaceVerification:
    cwd: Path
    is_git_repo: bool
    is_isolated_worktree: bool
    branch: str | None
    repo_common_dir: Path | None
    reason: str


def is_path_within(candidate: Path | str, workspace_root: Path | str) -> bool:
    """Return True if `candidate` resolves inside (or equal to) `workspace_root`."""
    root = Path(workspace_root).resolve()
    cand_path = Path(candidate)
    if not cand_path.is_absolute():
        cand_path = root / cand_path
    resolved = cand_path.resolve()
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _clean_git_env() -> dict[str, str]:
    """Return minimal allowlisted environment isolated from host Git/HOME config files."""
    safe_dir, empty_cfg, _ = _ensure_safe_git_sandbox()
    env: dict[str, str] = {}
    for key in _ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["HOME"] = str(safe_dir)
    env["USERPROFILE"] = str(safe_dir)
    env["XDG_CONFIG_HOME"] = str(safe_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(empty_cfg)
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = "false"
    env["GIT_PAGER"] = "cat"
    return env


def _hash_optional_file(path: Path) -> str:
    if not path.is_file():
        return "MISSING"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "UNREADABLE"


def _read_and_hash_optional_file(path: Path) -> tuple[bytes | None, str]:
    if path.is_symlink() and not path.is_file():
        raise WorkspaceIsolationError(f"Broken or invalid symlink at `{path}`.")
    if not path.exists():
        return None, "MISSING"
    if not path.is_file():
        raise WorkspaceIsolationError(f"Expected regular file at `{path}`.")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise WorkspaceIsolationError(f"Unable to read `{path}`: {exc}") from exc
    return raw, hashlib.sha256(raw).hexdigest()


class FrozenGitContext(tuple):
    """Frozen `-c` prefix tuple bound to SHA-256 snapshots of verified config & attributes files."""

    common_dir: Path
    git_dir: Path
    config_digest: str
    info_attrs_digest: str
    allowed_wt_attr_hashes: frozenset[str]
    require_worktree_attrs_verified: bool

    def __new__(
        cls,
        args: Sequence[str],
        *,
        common_dir: Path,
        git_dir: Path,
        config_digest: str,
        info_attrs_digest: str,
        allowed_wt_attr_hashes: frozenset[str],
        require_worktree_attrs_verified: bool,
    ) -> "FrozenGitContext":
        inst = super().__new__(cls, args)
        inst.common_dir = common_dir
        inst.git_dir = git_dir
        inst.config_digest = config_digest
        inst.info_attrs_digest = info_attrs_digest
        inst.allowed_wt_attr_hashes = allowed_wt_attr_hashes
        inst.require_worktree_attrs_verified = require_worktree_attrs_verified
        return inst

    @staticmethod
    def compute_config_digest(common_dir: Path, git_dir: Path, empty_cfg: Path) -> str:
        parts = [
            _hash_optional_file(common_dir / "config"),
            _hash_optional_file(git_dir / "config.worktree"),
            _hash_optional_file(empty_cfg),
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    def compute_info_attrs_digest(common_dir: Path, git_dir: Path, empty_attr: Path) -> str:
        parts = [
            _hash_optional_file(common_dir / "info" / "attributes"),
            _hash_optional_file(git_dir / "info" / "attributes"),
            _hash_optional_file(empty_attr),
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

    def assert_valid(self, cwd: Path | str) -> None:
        _, empty_cfg, empty_attr = _ensure_safe_git_sandbox()
        live_cfg = self.compute_config_digest(self.common_dir, self.git_dir, empty_cfg)
        if live_cfg != self.config_digest:
            raise WorkspaceIsolationError(
                "Frozen Git context invalidated: active repo config changed after verification."
            )
        live_info = self.compute_info_attrs_digest(self.common_dir, self.git_dir, empty_attr)
        if live_info != self.info_attrs_digest:
            raise WorkspaceIsolationError(
                "Frozen Git context invalidated: `<git-dir>/info/attributes` changed after verification."
            )
        if self.require_worktree_attrs_verified:
            root = Path(cwd).resolve()
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d != ".git"]
                if ".gitattributes" in filenames:
                    attr_path = Path(dirpath) / ".gitattributes"
                    h = _hash_optional_file(attr_path)
                    if h not in self.allowed_wt_attr_hashes:
                        raise WorkspaceIsolationError(
                            f"Frozen Git context invalidated: unverified `.gitattributes` detected at `{attr_path}`."
                        )


def _run_git_raw(
    cwd: Path,
    *args: str,
    timeout: float = 15.0,
    extra_env: dict[str, str] | None = None,
    safe_prefix_extra: Sequence[str] = (),
) -> tuple[int, str, str]:
    if isinstance(safe_prefix_extra, FrozenGitContext):
        safe_prefix_extra.assert_valid(cwd)
    try:
        env = _clean_git_env()
        if extra_env:
            for k, v in extra_env.items():
                if k not in _HOSTILE_GIT_ENV_KEYS:
                    env[k] = v
        prefix = _build_safe_git_prefix()
        res = subprocess.run(
            ["git", *prefix, *safe_prefix_extra, *args],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout, res.stderr
    except Exception as exc:
        return 1, "", str(exc)


def _run_git_raw_bytes(
    cwd: Path,
    *args: str,
    input_bytes: bytes | None = None,
    timeout: float = 15.0,
    extra_env: dict[str, str] | None = None,
    safe_prefix_extra: Sequence[str] = (),
) -> tuple[int, bytes, bytes]:
    if isinstance(safe_prefix_extra, FrozenGitContext):
        safe_prefix_extra.assert_valid(cwd)
    try:
        env = _clean_git_env()
        if extra_env:
            for k, v in extra_env.items():
                if k not in _HOSTILE_GIT_ENV_KEYS:
                    env[k] = v
        prefix = _build_safe_git_prefix()
        res = subprocess.run(
            ["git", *prefix, *safe_prefix_extra, *args],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout or b"", res.stderr or b""
    except Exception as exc:
        return 1, b"", str(exc).encode("utf-8", errors="replace")


def _run_git_bytes_outcome(
    cwd: Path,
    *args: str,
    input_bytes: bytes | None = None,
    timeout: float = 15.0,
    extra_env: dict[str, str] | None = None,
    safe_prefix_extra: Sequence[str] = (),
) -> tuple[int, str, str, bool]:
    """Run Git distinguishing an explicit child exit code from timeout/OS/transport indeterminacy (`outcome_unknown`)."""
    if isinstance(safe_prefix_extra, FrozenGitContext):
        safe_prefix_extra.assert_valid(cwd)
    env = _clean_git_env()
    if extra_env:
        for k, v in extra_env.items():
            if k not in _HOSTILE_GIT_ENV_KEYS:
                env[k] = v
    prefix = _build_safe_git_prefix()
    try:
        res = subprocess.run(
            ["git", *prefix, *safe_prefix_extra, *args],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return (
            res.returncode,
            (res.stdout or b"").decode("utf-8", errors="replace"),
            (res.stderr or b"").decode("utf-8", errors="replace"),
            False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return -1, "", str(exc), True


def _run_git_bytes(
    cwd: Path,
    *args: str,
    input_bytes: bytes | None = None,
    timeout: float = 15.0,
    extra_env: dict[str, str] | None = None,
    safe_prefix_extra: Sequence[str] = (),
) -> tuple[int, str, str]:
    """Run Git with raw LF bytes on stdin (required on Windows for `git update-ref --stdin`)."""
    rc, out_b, err_b = _run_git_raw_bytes(
        cwd,
        *args,
        input_bytes=input_bytes,
        timeout=timeout,
        extra_env=extra_env,
        safe_prefix_extra=safe_prefix_extra,
    )
    return (
        rc,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _run_git(cwd: Path, *args: str) -> tuple[int, str]:
    rc, out, _ = _run_git_raw(cwd, *args)
    return rc, out.strip()


_INPROCESS_REPO_LOCK_GUARD = threading.Lock()
_INPROCESS_REPO_LOCKS: dict[Path, str] = {}
_INPROCESS_WORKTREE_LOCKS: dict[Path, str] = {}


def _is_lock_contention_error(exc: OSError) -> bool:
    if isinstance(exc, (BlockingIOError, PermissionError)):
        return True
    err_no = getattr(exc, "errno", None)
    if err_no in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in (32, 33)


class RepoFileLock:
    """Cross-DB exclusive OS file lock at `<git-common-dir>/nice.repo.lock`."""

    def __init__(self, common_dir: Path | str, *, owner_id: str, timeout: float = 0.0) -> None:
        self.common_dir = Path(common_dir).resolve()
        self.lock_path = (self.common_dir / "nice.repo.lock").resolve()
        self.owner_id = owner_id
        self.timeout = max(0.0, float(timeout))
        self._fd: int | None = None
        self._acquired = False

    def acquire(self) -> "RepoFileLock":
        deadline = time.monotonic() + self.timeout
        while True:
            in_proc_acquired = False
            with _INPROCESS_REPO_LOCK_GUARD:
                holder = _INPROCESS_REPO_LOCKS.get(self.lock_path)
                if holder is None:
                    _INPROCESS_REPO_LOCKS[self.lock_path] = self.owner_id
                    in_proc_acquired = True
            if in_proc_acquired:
                try:
                    self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        if os.name == "nt":
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        else:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        os.close(fd)
                        with _INPROCESS_REPO_LOCK_GUARD:
                            if _INPROCESS_REPO_LOCKS.get(self.lock_path) == self.owner_id:
                                _INPROCESS_REPO_LOCKS.pop(self.lock_path, None)
                        if _is_lock_contention_error(exc):
                            if time.monotonic() < deadline:
                                time.sleep(0.02)
                                continue
                            raise LockContendedError(
                                f"Repository OS lock contended at `{self.lock_path}`."
                            ) from exc
                        raise
                    diag = json.dumps(
                        {
                            "pid": os.getpid(),
                            "owner_id": self.owner_id,
                            "acquired_at": int(time.time() * 1000),
                        },
                        separators=(",", ":"),
                    ).ljust(128) + "\n"
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        os.write(fd, diag.encode("utf-8"))
                    except OSError:
                        pass
                    self._fd = fd
                    self._acquired = True
                    return self
                except Exception:
                    with _INPROCESS_REPO_LOCK_GUARD:
                        if _INPROCESS_REPO_LOCKS.get(self.lock_path) == self.owner_id:
                            _INPROCESS_REPO_LOCKS.pop(self.lock_path, None)
                    raise
            if time.monotonic() < deadline:
                time.sleep(0.02)
                continue
            raise LockContendedError(
                f"Repository OS lock contended in-process at `{self.lock_path}`."
            )

    def release(self) -> None:
        if not self._acquired:
            return
        fd = self._fd
        self._fd = None
        self._acquired = False
        try:
            if fd is not None:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            with _INPROCESS_REPO_LOCK_GUARD:
                if _INPROCESS_REPO_LOCKS.get(self.lock_path) == self.owner_id:
                    _INPROCESS_REPO_LOCKS.pop(self.lock_path, None)

    def __enter__(self) -> "RepoFileLock":
        return self.acquire()

    def __exit__(self, *_args: object) -> None:
        self.release()


class LockContext:
    """Owner-scoped lock tracker enforcing global `worktree -> repo_os_lock -> sqlite_txn` order."""

    def __init__(self, owner_id: str | None = None) -> None:
        self.owner_id = owner_id or f"lock_{uuid.uuid4().hex[:12]}"
        self._worktree_counts: dict[Path, int] = {}
        self._repo_locks: dict[Path, RepoFileLock] = {}
        self._repo_counts: dict[Path, int] = {}

    @contextmanager
    def worktree_lock(self, worktree_path: Path | str, *, timeout: float = 0.0) -> Iterator[Path]:
        wt = Path(worktree_path).resolve()
        if wt in self._worktree_counts:
            self._worktree_counts[wt] += 1
            try:
                yield wt
            finally:
                self._worktree_counts[wt] -= 1
                if self._worktree_counts[wt] <= 0:
                    self._worktree_counts.pop(wt, None)
            return
        if self._repo_locks:
            raise LockContendedError(
                "LOCK_ORDER_VIOLATION: worktree lock must be acquired before repository OS lock."
            )
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            acquired = False
            with _INPROCESS_REPO_LOCK_GUARD:
                holder = _INPROCESS_WORKTREE_LOCKS.get(wt)
                if holder is None or holder == self.owner_id:
                    _INPROCESS_WORKTREE_LOCKS[wt] = self.owner_id
                    acquired = True
            if acquired:
                break
            if time.monotonic() < deadline:
                time.sleep(0.02)
                continue
            raise LockContendedError(f"Worktree lock contended for `{wt}`.")
        self._worktree_counts[wt] = 1
        try:
            yield wt
        finally:
            self._worktree_counts[wt] -= 1
            if self._worktree_counts[wt] <= 0:
                self._worktree_counts.pop(wt, None)
                with _INPROCESS_REPO_LOCK_GUARD:
                    if _INPROCESS_WORKTREE_LOCKS.get(wt) == self.owner_id:
                        _INPROCESS_WORKTREE_LOCKS.pop(wt, None)

    @contextmanager
    def repo_lock(self, repo_or_worktree: Path | str, *, timeout: float = 0.0) -> Iterator[Path]:
        common_dir = resolve_git_common_dir(repo_or_worktree)
        lock_key = (common_dir / "nice.repo.lock").resolve()
        if lock_key in self._repo_locks:
            self._repo_counts[lock_key] = self._repo_counts.get(lock_key, 0) + 1
            try:
                yield common_dir
            finally:
                self._repo_counts[lock_key] -= 1
                if self._repo_counts[lock_key] <= 0:
                    self._repo_counts.pop(lock_key, None)
                    lock_obj = self._repo_locks.pop(lock_key, None)
                    if lock_obj is not None:
                        lock_obj.release()
            return
        lock_obj = RepoFileLock(common_dir, owner_id=self.owner_id, timeout=timeout).acquire()
        self._repo_locks[lock_key] = lock_obj
        self._repo_counts[lock_key] = 1
        try:
            yield common_dir
        finally:
            self._repo_counts[lock_key] = self._repo_counts.get(lock_key, 1) - 1
            if self._repo_counts[lock_key] <= 0:
                self._repo_counts.pop(lock_key, None)
                self._repo_locks.pop(lock_key, None)
                lock_obj.release()


def resolve_git_common_dir(cwd: Path | str) -> Path:
    """Resolve canonical `<git-common-dir>` for any repository or linked worktree path."""
    resolved = Path(cwd).resolve()
    rc, common_out = _run_git(resolved, "rev-parse", "--git-common-dir")
    if rc != 0 or not common_out:
        raise WorkspaceIsolationError(f"Cannot resolve git-common-dir for `{resolved}`.")
    p = Path(common_out)
    return p.resolve() if p.is_absolute() else (resolved / p).resolve()


def _resolve_git_dirs(resolved: Path) -> tuple[Path, Path]:
    """Resolve `(common_dir, git_dir)` in a single `git rev-parse` invocation."""
    rc, out = _run_git(resolved, "rev-parse", "--git-common-dir", "--git-dir")
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
    if len(lines) < 2:
        raise WorkspaceIsolationError(f"Cannot resolve git-common-dir / git-dir for `{resolved}`.")
    p_common = Path(lines[0])
    p_git = Path(lines[1])
    common_dir = p_common.resolve() if p_common.is_absolute() else (resolved / p_common).resolve()
    git_dir = p_git.resolve() if p_git.is_absolute() else (resolved / p_git).resolve()
    return common_dir, git_dir


_ALLOWED_BUILTIN_ATTR_TOKENS = frozenset(
    {"text", "-text", "!text", "binary", "diff", "-diff", "!diff", "merge", "-merge", "!merge", "-filter", "!filter"}
)


def _scan_gitattributes_text(content: str, *, source_label: str) -> list[str]:
    """Return list of custom/non-builtin driver descriptors (`filter:<name>`, `diff:<name>`, `merge:<name>`)."""
    findings: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Handle quoted pattern or whitespace-separated tokens; pattern is always token 0.
        if line.startswith('"'):
            idx = 1
            escaped = False
            while idx < len(line):
                ch = line[idx]
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    idx += 1
                    break
                idx += 1
            rest = line[idx:].strip()
        else:
            parts = line.split(None, 1)
            rest = parts[1].strip() if len(parts) > 1 else ""
        if not rest:
            continue
        for tok in rest.split():
            if tok in _ALLOWED_BUILTIN_ATTR_TOKENS:
                continue
            low = tok.lower()
            if low.startswith("filter="):
                val = tok.split("=", 1)[1].strip()
                if val not in ("", "unset"):
                    findings.append(f"filter:{val}@{source_label}")
            elif low.startswith("diff="):
                val = tok.split("=", 1)[1].strip()
                if val not in ("", "unset"):
                    findings.append(f"diff:{val}@{source_label}")
            elif low.startswith("merge="):
                val = tok.split("=", 1)[1].strip()
                if val not in ("text", "binary", "union", "unset"):
                    findings.append(f"merge:{val}@{source_label}")
    return findings


def _split_git_config_key(raw_key: str) -> tuple[str, str | None, str]:
    """Return `(section_lower, subsection_exact_or_None, var_lower)` preserving subsection case."""
    k = raw_key.strip()
    first_dot = k.find(".")
    if first_dot == -1:
        return k.lower(), None, ""
    last_dot = k.rfind(".")
    if last_dot == first_dot:
        return k[:first_dot].lower(), None, k[first_dot + 1 :].lower()
    return k[:first_dot].lower(), k[first_dot + 1 : last_dot], k[last_dot + 1 :].lower()


def _canonical_git_config_key(raw_key: str) -> str:
    """Canonicalize Git config key: lowercase section/var while preserving exact subsection case."""
    sec, sub, var = _split_git_config_key(raw_key)
    if sub is None:
        return f"{sec}.{var}" if var else sec
    return f"{sec}.{sub}.{var}"


def _parse_git_config_z_with_origin(raw: bytes) -> list[tuple[str, str, str, str]]:
    """Parse `git config --list --includes --show-origin --show-scope -z` into `(scope, origin, key, val)`."""
    tokens = raw.split(b"\x00")
    entries: list[tuple[str, str, str, str]] = []
    idx = 0
    while idx + 2 < len(tokens):
        scope_b = tokens[idx]
        origin_b = tokens[idx + 1]
        kv_b = tokens[idx + 2]
        if not scope_b and not origin_b and not kv_b:
            break
        scope = scope_b.decode("utf-8", errors="replace").strip().lower()
        origin = origin_b.decode("utf-8", errors="replace").strip()
        kv_text = kv_b.decode("utf-8", errors="replace")
        if "\n" in kv_text:
            k, v = kv_text.split("\n", 1)
        elif "=" in kv_text:
            k, v = kv_text.split("=", 1)
        else:
            k, v = kv_text, ""
        entries.append((scope, origin, k.strip(), v))
        idx += 3
    return entries


def _parse_git_config_z_plain(raw: bytes) -> dict[str, str]:
    """Parse `git config --list --includes -z` taking effective (last) key value with subsection case preserved."""
    effective: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if not item:
            continue
        text = item.decode("utf-8", errors="replace")
        if "\n" in text:
            k, v = text.split("\n", 1)
        elif "=" in text:
            k, v = text.split("=", 1)
        else:
            k, v = text, ""
        effective[_canonical_git_config_key(k)] = v
    return effective


def _origin_file_path(origin: str, base_dir: Path) -> Path | None:
    if origin.startswith("file:"):
        raw = origin[5:]
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        try:
            p = Path(raw)
            return p.resolve() if p.is_absolute() else (base_dir / p).resolve()
        except OSError:
            return None
    return None


def verify_safe_git_context(
    cwd: Path | str,
    *,
    trees_to_scan: Sequence[str] = (),
    check_working_tree: bool = False,
    lock_context: LockContext | None = None,
) -> tuple[str, ...]:
    """Verify host Git config/includes/attributes under repo lock and return frozen `-c` neutralization args.

    Fail-closed on:
    - Any external `include` / `includeIf` outside `<git-common-dir>/config` or `<git-dir>/config.worktree`;
    - Any non-neutralizable execution config keys (`alias.*`, `gpg.*`, `sequence.editor`, `core.editor`,
      `core.gitProxy`, `core.askPass`, `remote.*.uploadPack`, `remote.*.receivePack`, etc.);
    - Any custom `filter=` / `diff=` or non-builtin `merge=` in `<git-common-dir>/info/attributes`;
    - Any `.gitattributes` inside `trees_to_scan` or uncommitted `cwd` declaring custom drivers that cannot
      be proven neutralized/empty in the controlled effective config.
    """
    resolved = Path(cwd).resolve()
    ctx = lock_context or LockContext()
    with ctx.repo_lock(resolved, timeout=15.0):
        common_dir, git_dir = _resolve_git_dirs(resolved)
        _, empty_cfg, empty_attr = _ensure_safe_git_sandbox()

        # Capture exact raw config bytes ONCE so pre_config_digest and both git config inspections use identical input.
        common_cfg_raw, common_cfg_hash = _read_and_hash_optional_file(common_dir / "config")
        wt_cfg_raw, wt_cfg_hash = _read_and_hash_optional_file(git_dir / "config.worktree")
        pre_config_digest = hashlib.sha256(
            "|".join([common_cfg_hash, wt_cfg_hash, _hash_optional_file(empty_cfg)]).encode("utf-8")
        ).hexdigest()
        info_hashes: list[str] = []

        # 1. Inspect `<git-common-dir>/info/attributes` and `<git-dir>/info/attributes`.
        for info_attrs in (common_dir / "info" / "attributes", git_dir / "info" / "attributes"):
            raw_info, info_hash = _read_and_hash_optional_file(info_attrs)
            info_hashes.append(info_hash)
            if raw_info is not None:
                info_text = raw_info.decode("utf-8", errors="replace")
                info_findings = _scan_gitattributes_text(info_text, source_label=str(info_attrs))
                if info_findings:
                    raise WorkspaceIsolationError(
                        f"Unsafe custom Git attributes in `{info_attrs}`: {', '.join(info_findings)}"
                    )
        info_hashes.append(_hash_optional_file(empty_attr))
        pre_info_attrs_digest = hashlib.sha256("|".join(info_hashes).encode("utf-8")).hexdigest()

        with tempfile.TemporaryDirectory(prefix="nice_gitcfg_snap_") as cfg_snap_td:
            snap_dir = (Path(cfg_snap_td) / "gitdir").resolve()
            snap_dir.mkdir(parents=True, exist_ok=True)
            (snap_dir / "objects").mkdir()
            (snap_dir / "refs").mkdir()
            (snap_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            snap_common = (snap_dir / "config").resolve()
            snap_common.write_bytes(common_cfg_raw if common_cfg_raw is not None else b"")
            snap_wt: Path | None = None
            if wt_cfg_raw is not None:
                snap_wt = (snap_dir / "config.worktree").resolve()
                snap_wt.write_bytes(wt_cfg_raw)

            # 2. Scan effective config + origin + scope directly from the frozen snapshot bytes under minimal allowlist env.
            rc_cfg, out_cfg_b, err_cfg_b = _run_git_raw_bytes(
                snap_dir,
                "--git-dir",
                str(snap_dir),
                "config",
                "--list",
                "--includes",
                "--show-origin",
                "--show-scope",
                "-z",
            )
            if rc_cfg != 0:
                raise WorkspaceIsolationError(
                    f"git config inspection failed in `{resolved}`: {err_cfg_b.decode('utf-8', errors='replace').strip()}"
                )

            allowed_config_files = {
                snap_common,
                empty_cfg.resolve(),
            }
            if snap_wt is not None:
                allowed_config_files.add(snap_wt)
            neutralize: dict[str, str] = {}
            entries = _parse_git_config_z_with_origin(out_cfg_b)
            if snap_wt is not None:
                seen_origins = {_origin_file_path(orig, snap_dir) for _, orig, _, _ in entries}
                if snap_wt not in seen_origins:
                    rc_wt, out_wt_b, err_wt_b = _run_git_raw_bytes(
                        snap_dir,
                        "config",
                        "--file",
                        str(snap_wt),
                        "--list",
                        "--includes",
                        "--show-origin",
                        "--show-scope",
                        "-z",
                    )
                    if rc_wt != 0:
                        raise WorkspaceIsolationError(
                            f"git worktree config inspection failed in `{resolved}`: {err_wt_b.decode('utf-8', errors='replace').strip()}"
                        )
                    entries.extend(
                        ("worktree", orig, raw_k, v)
                        for _, orig, raw_k, v in _parse_git_config_z_with_origin(out_wt_b)
                        if orig.strip().lower() != "command line:"
                    )
            for scope, origin, raw_key, val in entries:
                sec, sub, var = _split_git_config_key(raw_key)
                key = _canonical_git_config_key(raw_key)
                key_low = raw_key.strip().lower()
                if scope == "command" and origin.strip().lower() == "command line:":
                    continue
                orig_path = _origin_file_path(origin, snap_dir)
                if orig_path is not None and orig_path not in allowed_config_files:
                    raise WorkspaceIsolationError(
                        f"External Git config origin `{origin}` (`{raw_key}`) is forbidden."
                    )
                if key_low == "include.path" or sec == "includeif":
                    raise WorkspaceIsolationError(
                        f"Git config `{raw_key}` (`{val}`) from `{origin}` is forbidden."
                    )
                # Non-neutralizable execution vectors fail closed immediately if non-empty.
                if (
                    sec == "alias"
                    or sec == "gpg"
                    or key_low in ("sequence.editor", "core.editor", "core.gitproxy", "core.askpass")
                    or (sec == "remote" and var in ("uploadpack", "receivepack"))
                    or (sec == "credential" and var != "helper")
                ):
                    if val.strip():
                        raise WorkspaceIsolationError(
                            f"Non-neutralizable Git execution key `{raw_key}` in `{origin}` is forbidden."
                        )
                if key_low == "core.sshcommand" and val.strip().lower() not in ("", "false"):
                    neutralize["core.sshCommand"] = "false"
                elif key_low == "core.pager" and val.strip().lower() not in ("", "cat"):
                    neutralize["core.pager"] = "cat"
                elif key_low == "core.hookspath" and val.strip() != _HOOKS_NULL:
                    neutralize["core.hooksPath"] = _HOOKS_NULL
                elif key_low == "core.fsmonitor" and val.strip().lower() != "false":
                    neutralize["core.fsmonitor"] = "false"
                elif key_low == "core.attributesfile":
                    neutralize["core.attributesFile"] = str(empty_attr)
                elif key_low == "diff.external" and val.strip():
                    neutralize["diff.external"] = ""
                elif key_low == "credential.helper" and val.strip():
                    neutralize["credential.helper"] = ""
                elif key_low == "uploadpack.packobjectshook" and val.strip():
                    neutralize["uploadpack.packObjectsHook"] = ""
                elif sec == "filter":
                    if sub is not None:
                        if var == "required":
                            neutralize[f"filter.{sub}.required"] = "false"
                        elif var in ("clean", "smudge", "process"):
                            neutralize[f"filter.{sub}.{var}"] = ""
                        else:
                            raise WorkspaceIsolationError(
                                f"Unsupported filter subkey `{raw_key}` in `{origin}`."
                            )
                elif sec == "merge" and sub is not None and var == "driver":
                    neutralize[f"merge.{sub}.driver"] = ""
                elif sec == "diff" and var in ("command", "textconv", "external"):
                    neutralize[key] = ""

            # 3. Scan `.gitattributes` inside exact commit trees and optionally working tree.
            attr_findings: list[str] = []
            allowed_wt_attr_hashes: set[str] = set()
            for tree_sha in trees_to_scan:
                if not tree_sha:
                    continue
                rc_ls, ls_b, err_ls_b = _run_git_raw_bytes(
                    resolved, "ls-tree", "-r", "-z", "--full-tree", tree_sha
                )
                if rc_ls != 0:
                    raise WorkspaceIsolationError(
                        f"git ls-tree failed scanning `{tree_sha}`: {err_ls_b.decode('utf-8', errors='replace').strip()}"
                    )
                for rec_b in ls_b.split(b"\x00"):
                    if not rec_b:
                        continue
                    rec = rec_b.decode("utf-8", errors="replace")
                    if "\t" not in rec:
                        continue
                    meta, rel_path = rec.split("\t", 1)
                    if rel_path == ".gitattributes" or rel_path.endswith("/.gitattributes"):
                        meta_parts = meta.split()
                        if len(meta_parts) >= 3:
                            blob_oid = meta_parts[2]
                            rc_cat, blob_b, _ = _run_git_raw_bytes(resolved, "cat-file", "blob", blob_oid)
                            if rc_cat != 0:
                                raise WorkspaceIsolationError(f"Failed reading `.gitattributes` blob `{blob_oid}`.")
                            allowed_wt_attr_hashes.add(hashlib.sha256(blob_b).hexdigest())
                            attr_findings.extend(
                                _scan_gitattributes_text(
                                    blob_b.decode("utf-8", errors="replace"),
                                    source_label=f"{tree_sha[:12]}:{rel_path}",
                                )
                            )

            if check_working_tree:
                for dirpath, dirnames, filenames in os.walk(resolved):
                    dirnames[:] = [d for d in dirnames if d != ".git"]
                    if ".gitattributes" in filenames:
                        attr_path = Path(dirpath) / ".gitattributes"
                        try:
                            raw_attr = attr_path.read_bytes()
                        except OSError as exc:
                            raise WorkspaceIsolationError(f"Failed reading worktree `.gitattributes` at `{attr_path}`: {exc}") from exc
                        allowed_wt_attr_hashes.add(hashlib.sha256(raw_attr).hexdigest())
                        text = raw_attr.decode("utf-8", errors="replace")
                        rel = attr_path.relative_to(resolved).as_posix()
                        attr_findings.extend(_scan_gitattributes_text(text, source_label=f"worktree:{rel}"))

            # Reject ALL custom drivers in `.gitattributes` unless exact case-sensitive `lfs`.
            non_lfs_findings = [
                f
                for f in attr_findings
                if not (f.startswith("filter:lfs@") or f.startswith("diff:lfs@") or f.startswith("merge:lfs@"))
            ]
            if non_lfs_findings:
                raise WorkspaceIsolationError(
                    f"Custom `.gitattributes` driver(s) blocked (fail-closed): {', '.join(non_lfs_findings)}"
                )

            extra_c_args: list[str] = []
            for k in sorted(neutralize.keys()):
                extra_c_args.extend(["-c", f"{k}={neutralize[k]}"])

            # 4. Secondary verification: run `git config --list --includes -z` WITH frozen `-c` args against same snapshot bytes!
            rc_sec, sec_b, sec_err_b = _run_git_raw_bytes(
                snap_dir,
                "--git-dir",
                str(snap_dir),
                "config",
                "--list",
                "--includes",
                "-z",
                safe_prefix_extra=tuple(extra_c_args),
            )
        if rc_sec != 0:
            raise WorkspaceIsolationError(
                f"Secondary Git config verification failed: {sec_err_b.decode('utf-8', errors='replace').strip()}"
            )
        effective = _parse_git_config_z_plain(sec_b)
        for k, expected_val in neutralize.items():
            canon_k = _canonical_git_config_key(k)
            actual_val = effective.get(canon_k, "")
            if actual_val != expected_val:
                raise WorkspaceIsolationError(
                    f"Git neutralization check failed for `{k}`: expected `{expected_val}`, got `{actual_val}`."
                )
        for lfs_key in ("filter.lfs.clean", "filter.lfs.smudge", "filter.lfs.process", "diff.external", "uploadpack.packobjectshook"):
            canon_lfs = _canonical_git_config_key(lfs_key)
            if effective.get(canon_lfs, "") != "":
                raise WorkspaceIsolationError(f"Expected `{lfs_key}` to be empty, got `{effective.get(canon_lfs)}`.")
        if effective.get("core.hookspath", "") != _HOOKS_NULL:
            raise WorkspaceIsolationError("core.hooksPath neutralization check failed.")
        if effective.get("core.fsmonitor", "") != "false":
            raise WorkspaceIsolationError("core.fsmonitor neutralization check failed.")

        frozen = FrozenGitContext(
            extra_c_args,
            common_dir=common_dir,
            git_dir=git_dir,
            config_digest=pre_config_digest,
            info_attrs_digest=pre_info_attrs_digest,
            allowed_wt_attr_hashes=frozenset(allowed_wt_attr_hashes),
            require_worktree_attrs_verified=check_working_tree,
        )
        # Re-verify nothing drifted between pre-scan snapshot and returning the frozen context.
        frozen.assert_valid(resolved)
        return frozen


def _parse_worktree_porcelain(output: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        if " " in line:
            k, v = line.split(" ", 1)
            current[k] = v.strip()
        else:
            current[line] = "true"
    if current:
        entries.append(current)
    return entries


def verify_isolated_workspace(
    cwd: Path | str,
    *,
    expected_repo_root: Path | str | None = None,
    managed_worktree_root: Path | str | None = None,
    protected_branches: tuple[str, ...] = ("main", "master"),
) -> WorkspaceVerification:
    """Strictly verify whether `cwd` is a registered linked Git worktree on an allowed branch."""
    resolved = Path(cwd).resolve()
    if not resolved.is_dir():
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=False,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=None,
            reason="Workspace directory does not exist.",
        )

    rc_rp, rp_out = _run_git(resolved, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir")
    rp_lines = [ln.strip() for ln in rp_out.splitlines() if ln.strip()] if rc_rp == 0 else []
    if len(rp_lines) < 3:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=False,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=None,
            reason="Not a Git repository; cannot verify worktree isolation.",
        )

    top_path = Path(rp_lines[0]).resolve()
    if resolved != top_path:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=None,
            reason=f"Workspace cwd `{resolved}` does not match worktree root `{top_path}`.",
        )

    gdir_out, common_out = rp_lines[1], rp_lines[2]
    gdir_p = Path(gdir_out)
    common_p = Path(common_out)
    git_dir = gdir_p.resolve() if gdir_p.is_absolute() else (resolved / gdir_p).resolve()
    common_dir = common_p.resolve() if common_p.is_absolute() else (resolved / common_p).resolve()

    # Linked worktrees ALWAYS have `.git` as a file AND their git_dir lives inside `<common_dir>/worktrees/`.
    # This cleanly rejects primary checkouts (`.git` dir) AND Git submodules (`<parent>/.git/modules/...`).
    if not (top_path / ".git").is_file():
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=common_dir,
            reason="Primary Git working tree detected (`.git` is a directory, not a linked worktree).",
        )

    worktrees_meta_dir = (common_dir / "worktrees").resolve()
    if not is_path_within(git_dir, worktrees_meta_dir) or git_dir == worktrees_meta_dir:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=common_dir,
            reason=f"Git dir `{git_dir}` is not a linked worktree entry under `{worktrees_meta_dir}` (possible submodule).",
        )

    # Confirm exact registration in `git worktree list --porcelain` (and NOT the first/primary entry).
    rc_wt, wt_out = _run_git(resolved, "worktree", "list", "--porcelain")
    if rc_wt != 0 or not wt_out:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=common_dir,
            reason="Failed to query `git worktree list --porcelain`.",
        )

    entries = _parse_worktree_porcelain(wt_out)
    linked_entries = entries[1:] if len(entries) > 1 else []
    matched = next(
        (e for e in linked_entries if "worktree" in e and Path(e["worktree"]).resolve() == resolved),
        None,
    )
    if matched is None:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=common_dir,
            reason="Directory is not registered as a linked worktree in `git worktree list`.",
        )

    # Reject detached HEAD via `symbolic-ref --quiet --short HEAD`
    rc_sym, branch_name = _run_git(resolved, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc_sym != 0 or not branch_name:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=None,
            repo_common_dir=common_dir,
            reason="Detached HEAD is not permitted for isolated `accept-edits` mode.",
        )

    if branch_name in protected_branches:
        return WorkspaceVerification(
            cwd=resolved,
            is_git_repo=True,
            is_isolated_worktree=False,
            branch=branch_name,
            repo_common_dir=common_dir,
            reason=f"Worktree is checked out on protected branch `{branch_name}`.",
        )

    if expected_repo_root is not None:
        exp_root = Path(expected_repo_root).resolve()
        rc_exp, exp_common_out = _run_git(exp_root, "rev-parse", "--git-common-dir")
        if rc_exp != 0 or not exp_common_out or (exp_root / exp_common_out).resolve() != common_dir:
            return WorkspaceVerification(
                cwd=resolved,
                is_git_repo=True,
                is_isolated_worktree=False,
                branch=branch_name,
                repo_common_dir=common_dir,
                reason=f"Worktree does not belong to expected repository `{exp_root}`.",
            )

    if managed_worktree_root is not None:
        if not is_path_within(resolved, managed_worktree_root):
            return WorkspaceVerification(
                cwd=resolved,
                is_git_repo=True,
                is_isolated_worktree=False,
                branch=branch_name,
                repo_common_dir=common_dir,
                reason=f"Worktree `{resolved}` is outside managed root `{managed_worktree_root}`.",
            )

    return WorkspaceVerification(
        cwd=resolved,
        is_git_repo=True,
        is_isolated_worktree=True,
        branch=branch_name,
        repo_common_dir=common_dir,
        reason=f"Verified registered linked Git worktree on branch `{branch_name}`.",
    )


# ---- Phase 2: Git Snapshots, Commit-to-Commit Diff, and Managed Worktree Lifecycle ----


def _should_retry_windows_crlf_clean_check(repo: Path) -> bool:
    """Return True on Windows when local repo config leaves `core.autocrlf` unset (host Git uses system true)."""
    if os.name != "nt":
        return False
    rc, out, _ = _run_git_raw(repo, "config", "--local", "--get", "core.autocrlf")
    return rc != 0 or not out.strip()


def capture_git_snapshot(cwd: Path | str) -> GitSnapshot:
    """Capture BOTH HEAD commit SHA and full porcelain working-tree status (Sol #3)."""
    resolved = Path(cwd).resolve()
    if not resolved.is_dir():
        return GitSnapshot(head_sha=None, branch=None, porcelain_lines=(), is_clean=True)
    rc_head, head_out = _run_git(resolved, "rev-parse", "--verify", "HEAD")
    head_sha = head_out if rc_head == 0 and head_out else None
    rc_br, br_out = _run_git(resolved, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch = br_out if rc_br == 0 and br_out else None
    rc_st, st_raw, _ = _run_git_raw(resolved, "status", "--porcelain=v1", "--untracked-files=all")
    if rc_st != 0:
        return GitSnapshot(head_sha=head_sha, branch=branch, porcelain_lines=(), is_clean=False)
    if st_raw.strip() and _should_retry_windows_crlf_clean_check(resolved):
        rc_st2, st_raw2, _ = _run_git_raw(
            resolved,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            safe_prefix_extra=("-c", "core.autocrlf=true"),
        )
        if rc_st2 == 0:
            st_raw = st_raw2
    lines = tuple(ln.rstrip("\r\n") for ln in st_raw.splitlines() if ln.strip())
    return GitSnapshot(
        head_sha=head_sha,
        branch=branch,
        porcelain_lines=lines,
        is_clean=len(lines) == 0,
    )


def snapshot_has_mutation(before: GitSnapshot, after: GitSnapshot) -> tuple[bool, str]:
    """Detect BOTH committed HEAD advances AND uncommitted working-tree changes (Sol #3)."""
    if before.head_sha != after.head_sha:
        b = (before.head_sha or "none")[:12]
        a = (after.head_sha or "none")[:12]
        return True, f"git_head_advanced:{b}->{a}"
    if before.porcelain_lines != after.porcelain_lines:
        return True, f"git_working_tree_mutated:entries={len(after.porcelain_lines)}"
    return False, ""


def get_branch_head_sha(repo_root: Path | str, branch: str) -> str:
    """Resolve exact commit SHA for `branch` inside `repo_root`."""
    resolved = Path(repo_root).resolve()
    rc, out, err = _run_git_raw(resolved, "rev-parse", "--verify", f"refs/heads/{branch}")
    if rc != 0 or not out.strip():
        rc2, out2, err2 = _run_git_raw(resolved, "rev-parse", "--verify", branch)
        if rc2 != 0 or not out2.strip():
            raise MergePreconditionError(
                f"Cannot resolve branch `{branch}` in `{resolved}`: {(err or err2).strip()}"
            )
        return out2.strip()
    return out.strip()


def is_commit_ancestor(repo_root: Path | str, commit_sha: str, target_branch: str) -> bool:
    """Return True strictly when `commit_sha` is an ancestor of `refs/heads/<target_branch>` (P1-1)."""
    resolved = Path(repo_root).resolve()
    rc, _, _ = _run_git_raw(resolved, "merge-base", "--is-ancestor", commit_sha, f"refs/heads/{target_branch}")
    return rc == 0


def is_commit_ancestor_of_commit(repo_root: Path | str, ancestor_sha: str, descendant_sha: str) -> bool:
    """Return True strictly when `ancestor_sha` is an ancestor of exact commit `descendant_sha` (P0-2)."""
    if not ancestor_sha or not descendant_sha:
        return False
    resolved = Path(repo_root).resolve()
    rc, _, _ = _run_git_raw(resolved, "merge-base", "--is-ancestor", ancestor_sha, descendant_sha)
    return rc == 0


def _find_nearest_git_root_by_marker(start: Path) -> Path | None:
    cur = start
    while True:
        if (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def normalize_directory_lock_path(
    dir_path: Path | str,
    *,
    known_worktree_roots: tuple[Path | str, ...] | list[Path | str] = (),
) -> str:
    """Normalize a directory lock path consistently to its Git working-tree root (worktree root or repo root) (P1).

    - Logical lock keys prefixed with `nice-lock://` pass through unchanged.
    - If `dir_path` sits inside a known Nice-managed worktree root (`wt` or `wt/nested_repo`), ALWAYS
      normalizes to `wt` so even nested `.git` repos inside `wt` cannot split the lock!
    - Otherwise uses `git rev-parse --show-toplevel`, falling back to nearest `.git` marker ancestor if
      `git` invocation fails, and finally `Path(dir_path).resolve()` for non-Git directories.
    """
    raw_str = str(dir_path)
    if raw_str.startswith("nice-lock://"):
        return raw_str

    resolved = Path(dir_path).resolve()

    # Check known managed worktree roots first (longest prefix wins) so nested `.git` repos inside
    # a managed worktree still share that worktree's single lock key!
    best_wt: Path | None = None
    for wt_entry in known_worktree_roots:
        wt_res = Path(wt_entry).resolve()
        if is_path_within(resolved, wt_res):
            if best_wt is None or len(wt_res.parts) > len(best_wt.parts):
                best_wt = wt_res
    if best_wt is not None:
        return str(best_wt)

    probe = resolved
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    if probe.is_file():
        probe = probe.parent

    if probe.exists():
        rc, top = _run_git(probe, "rev-parse", "--show-toplevel")
        if rc == 0 and top:
            git_top = Path(top).resolve()
            # If the top-level Git root sits inside a nested repo within another parent repo/worktree
            # ONLY when neither is a registered worktree, `git_top` is the authoritative Git root.
            return str(git_top)
        marker_root = _find_nearest_git_root_by_marker(probe)
        if marker_root is not None:
            return str(marker_root.resolve())

    marker_root = _find_nearest_git_root_by_marker(resolved)
    if marker_root is not None:
        return str(marker_root.resolve())
    return str(resolved)


def _list_untracked_outside_nice(repo: Path) -> list[str]:
    rc, out, err = _run_git_raw(repo, "ls-files", "--others", "--exclude-standard")
    if rc != 0:
        raise MergePreconditionError(
            f"Cannot inspect untracked files in `{repo}` before post-merge sync: {err.strip()}"
        )
    entries: list[str] = []
    for raw in out.splitlines():
        item = raw.strip().replace("\\", "/")
        if not item:
            continue
        if item == ".nice" or item.startswith(".nice/"):
            continue
        entries.append(item)
    return entries


def _check_clean_commit_state(
    repo: Path,
    commit_sha: str,
    *,
    fail_fast: bool = False,
    safe_prefix_extra: Sequence[str] = (),
) -> list[str]:
    """Return discrepancy reasons if index/working-tree/untracked do not cleanly mirror `commit_sha`.

    Uses `diff-files -p` (read-only content diff) rather than `--quiet` or `--name-only` so
    Windows mtime stat-cache drift on identically restored files is not misclassified as dirty.
    """
    reasons: list[str] = []
    rc_idx, idx_out, err_idx = _run_git_raw(
        repo, "diff-index", "--cached", "--name-only", commit_sha, safe_prefix_extra=safe_prefix_extra
    )
    if rc_idx != 0 or idx_out.strip():
        reasons.append(
            f"staged/index state differs from `{commit_sha[:12]}` "
            f"({err_idx.strip() or idx_out.strip()[:200]})"
        )
        if fail_fast:
            return reasons
    rc_wt, wt_out, err_wt = _run_git_raw(
        repo, "diff-files", "-p", "--no-color", safe_prefix_extra=safe_prefix_extra
    )
    if (rc_wt != 0 or wt_out.strip()) and _should_retry_windows_crlf_clean_check(repo):
        rc_wt, wt_out, err_wt = _run_git_raw(
            repo,
            "diff-files",
            "-p",
            "--no-color",
            safe_prefix_extra=(*safe_prefix_extra, "-c", "core.autocrlf=true"),
        )
    if rc_wt != 0 or wt_out.strip():
        reasons.append(
            f"working tree has local tracked modifications ({err_wt.strip() or wt_out.strip()[:200]})"
        )
    try:
        untracked = _list_untracked_outside_nice(repo)
    except MergePreconditionError as exc:
        reasons.append(str(exc))
    else:
        if untracked:
            reasons.append(f"untracked files present ({', '.join(untracked[:5])})")
    return reasons


def sync_post_merge_worktree(
    repo_root: Path | str,
    *,
    target_branch: str,
    expected_target_sha: str,
    merge_commit_sha: str,
    safe_prefix_extra: Sequence[str] = (),
    before_read_tree: Callable[[], None] | None = None,
    after_read_tree: Callable[[], None] | None = None,
) -> bool:
    """Safely synchronize index & working tree after `refs/heads/<target_branch>` atomically moved to `merge_commit_sha` (P1-2).

    - Checks `get_branch_head_sha(repo, target_branch) == merge_commit_sha` BOTH at entry AND
      immediately before/after `git read-tree -m -u` so concurrent external Git movement stops
      safely (and verifies reverse `read-tree` rollback cleanly succeeded before reporting it).
    """
    repo = Path(repo_root).resolve()
    current_target_head = get_branch_head_sha(repo, target_branch)
    if current_target_head != merge_commit_sha:
        raise MergePreconditionError(
            f"Target branch `{target_branch}` has moved beyond historical merge commit "
            f"`{merge_commit_sha[:12]}` (current={current_target_head[:12]}); refusing automatic "
            "working-tree sync with stale merge commit."
        )

    rc_br, current_br = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc_br != 0 or current_br != target_branch:
        return False

    # Already cleanly synced to `merge_commit_sha`?
    if not _check_clean_commit_state(repo, merge_commit_sha, fail_fast=True, safe_prefix_extra=safe_prefix_extra):
        return False

    # Check whether index + working tree are an untouched mirror of pre-merge `expected_target_sha`
    reasons = _check_clean_commit_state(repo, expected_target_sha, safe_prefix_extra=safe_prefix_extra)
    if reasons:
        raise MergePreconditionError(
            f"Ref `{target_branch}` already updated to `{merge_commit_sha[:12]}`, but cannot safely "
            f"auto-sync working tree `{repo}`: {'; '.join(reasons)}."
        )

    if before_read_tree is not None:
        before_read_tree()

    # Re-verify target ref RIGHT BEFORE `read-tree -m -u` (P1-2)!
    pre_sync_head = get_branch_head_sha(repo, target_branch)
    if pre_sync_head != merge_commit_sha:
        raise MergePreconditionError(
            f"Target branch `{target_branch}` moved right before working-tree sync "
            f"(expected={merge_commit_sha[:12]}, current={pre_sync_head[:12]}); refusing stale `read-tree`."
        )

    rc_rt, _, rt_err = _run_git_raw(
        repo,
        "read-tree",
        "-m",
        "-u",
        expected_target_sha,
        merge_commit_sha,
        safe_prefix_extra=safe_prefix_extra,
    )
    if rc_rt != 0:
        raise MergePreconditionError(
            f"Ref `{target_branch}` updated to `{merge_commit_sha[:12]}`, but `git read-tree -m -u` failed: {rt_err.strip()}"
        )

    if after_read_tree is not None:
        after_read_tree()

    # Re-verify target ref RIGHT AFTER `read-tree -m -u` (P1-2); if external Git moved ref during
    # `read-tree`, run reverse `read-tree` AND verify exit code + index/worktree restoration!
    post_sync_head = get_branch_head_sha(repo, target_branch)
    if post_sync_head != merge_commit_sha:
        rc_rb, _, rb_err = _run_git_raw(
            repo,
            "read-tree",
            "-m",
            "-u",
            merge_commit_sha,
            expected_target_sha,
            safe_prefix_extra=safe_prefix_extra,
        )
        try:
            rb_issues = _check_clean_commit_state(repo, expected_target_sha, safe_prefix_extra=safe_prefix_extra)
        except Exception as exc:
            rb_issues = [f"post-rollback state verification failed: {exc}"]
        if rc_rb == 0 and not rb_issues:
            raise MergePreconditionError(
                f"Target branch `{target_branch}` moved during working-tree sync "
                f"(expected={merge_commit_sha[:12]}, current={post_sync_head[:12]}); "
                f"rolled back stale sync to `{expected_target_sha[:12]}`."
            )
        detail_parts: list[str] = []
        if rc_rb != 0:
            detail_parts.append(
                f"`git read-tree` rollback exited {rc_rb}: {rb_err.strip() or 'unknown error'}"
            )
        detail_parts.extend(rb_issues)
        raise MergePreconditionError(
            f"Target branch `{target_branch}` moved during working-tree sync "
            f"(expected={merge_commit_sha[:12]}, current={post_sync_head[:12]}), "
            f"and rollback to `{expected_target_sha[:12]}` FAILED ({'; '.join(detail_parts)}); "
            "manual recovery required."
        )

    post_issues = _check_clean_commit_state(repo, merge_commit_sha, safe_prefix_extra=safe_prefix_extra)
    if post_issues:
        raise MergePreconditionError(
            f"Post-merge working tree sync for `{merge_commit_sha[:12]}` left residual index/worktree differences "
            f"({'; '.join(post_issues)})."
        )
    return True


def find_existing_merge_commit(
    repo_root: Path | str,
    *,
    target_branch: str,
    expected_target_sha: str,
    expected_head_sha: str,
    approval_id: str,
    max_commits: int = 40,
) -> str | None:
    """Locate an already-landed merge commit on `target_branch` matching exact dual parents & approval trailer (P1-3)."""
    if not approval_id:
        return None
    resolved = Path(repo_root).resolve()
    rc, out, _ = _run_git_raw(
        resolved,
        "rev-list",
        "--parents",
        f"-n{max_commits}",
        f"refs/heads/{target_branch}",
    )
    if rc != 0 or not out.strip():
        return None
    marker = f"Nice-Approval-Id: {approval_id}"
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) == 3 and parts[1] == expected_target_sha and parts[2] == expected_head_sha:
            cand_sha = parts[0]
            rc_msg, msg_out, _ = _run_git_raw(resolved, "show", "-s", "--format=%B", cand_sha)
            if rc_msg == 0 and marker in msg_out:
                return cand_sha
    return None


def list_commit_diff_changes_nul(
    cwd: Path | str,
    base_sha: str,
    head_sha: str,
) -> list[tuple[str, tuple[str, ...]]]:
    """Return NUL-delimited `git diff --name-status -M -z` entries as `(status, (path1, [path2]))`."""
    resolved = Path(cwd).resolve()
    rc, raw_out, raw_err = _run_git_raw_bytes(
        resolved,
        "diff",
        "--name-status",
        "-M",
        "-C",
        "--find-copies-harder",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
        base_sha,
        head_sha,
    )
    if rc != 0:
        raise MergePreconditionError(
            f"git diff --name-status -M -z failed for {base_sha}..{head_sha}: "
            f"{raw_err.decode('utf-8', errors='replace').strip()}"
        )
    tokens = raw_out.split(b"\x00")
    results: list[tuple[str, tuple[str, ...]]] = []
    idx = 0
    while idx < len(tokens):
        st_b = tokens[idx]
        if not st_b:
            idx += 1
            continue
        status = st_b.decode("utf-8", errors="replace")
        idx += 1
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                raise MergePreconditionError("Malformed NUL-delimited rename/copy entry in git diff.")
            old_p = tokens[idx].decode("utf-8", errors="replace")
            new_p = tokens[idx + 1].decode("utf-8", errors="replace")
            idx += 2
            results.append((status, (old_p, new_p)))
        else:
            if idx >= len(tokens):
                raise MergePreconditionError("Malformed NUL-delimited path entry in git diff.")
            p = tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            results.append((status, (p,)))
    return results


def probe_merge_landing_state(
    repo_root: Path | str,
    *,
    target_branch: str,
    expected_target_sha: str,
    expected_merge_commit_oid: str | None,
) -> dict[str, Any]:
    """Probe live Git ref + ancestry + working-tree cleanliness for 3-state crash reconciliation."""
    repo = Path(repo_root).resolve()
    try:
        live_ref_sha = get_branch_head_sha(repo, target_branch)
    except Exception as exc:
        return {"probe_ok": False, "error": str(exc), "live_ref_sha": None, "is_landed": False}

    is_landed = False
    if expected_merge_commit_oid:
        if live_ref_sha == expected_merge_commit_oid:
            is_landed = True
        else:
            rc_anc, _ = _run_git(
                repo, "merge-base", "--is-ancestor", expected_merge_commit_oid, live_ref_sha
            )
            if rc_anc == 0:
                is_landed = True

    rc_br, current_br = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    checked_out_on_target = rc_br == 0 and current_br == target_branch
    worktree_clean = True
    if checked_out_on_target:
        # Either cleanly mirroring pre-merge `expected_target_sha` OR already cleanly synced to `expected_merge_commit_oid`.
        pre_issues = _check_clean_commit_state(repo, expected_target_sha)
        post_issues = (
            _check_clean_commit_state(repo, expected_merge_commit_oid)
            if expected_merge_commit_oid
            else pre_issues
        )
        worktree_clean = (not pre_issues) or (not post_issues)

    return {
        "probe_ok": True,
        "live_ref_sha": live_ref_sha,
        "is_landed": is_landed,
        "expected_target_matches_live": live_ref_sha == expected_target_sha,
        "checked_out_on_target": checked_out_on_target,
        "target_worktree_clean": worktree_clean,
    }


def compute_commit_diff(
    cwd: Path | str,
    base_sha: str,
    head_sha: str,
    *,
    max_diff_chars: int = 160000,
) -> CommitDiffBundle:
    """Compute strict commit-to-commit diff bundle between `base_sha` and `head_sha` (P0-3).

    Fail-closed: raises `MergePreconditionError` if ANY of `diff --name-only`, `diff --stat`,
    or `diff --no-color --no-ext-diff --no-textconv` fails. Computes SHA-256 over the COMPLETE
    untruncated diff and sets `diff_truncated=True` whenever the full diff exceeds `max_diff_chars`.
    """
    resolved = Path(cwd).resolve()
    rc_names, names_out, err_names = _run_git_raw(
        resolved, "diff", "--name-only", "--no-ext-diff", "--no-textconv", base_sha, head_sha
    )
    if rc_names != 0:
        raise MergePreconditionError(
            f"git diff --name-only failed for {base_sha}..{head_sha}: {err_names.strip()}"
        )
    changed_files = tuple(ln.strip() for ln in names_out.splitlines() if ln.strip())

    rc_stat, stat_out, err_stat = _run_git_raw(
        resolved, "diff", "--stat", "--no-ext-diff", "--no-textconv", base_sha, head_sha
    )
    if rc_stat != 0:
        raise MergePreconditionError(
            f"git diff --stat failed for {base_sha}..{head_sha}: {err_stat.strip()}"
        )
    diff_stat = stat_out.strip()

    rc_diff, diff_out, err_diff = _run_git_raw(
        resolved, "diff", "--no-color", "--no-ext-diff", "--no-textconv", base_sha, head_sha
    )
    if rc_diff != 0:
        raise MergePreconditionError(
            f"git diff --no-color failed for {base_sha}..{head_sha}: {err_diff.strip()}"
        )
    if changed_files and not diff_out.strip():
        raise MergePreconditionError(
            f"git diff returned empty body despite {len(changed_files)} changed files between {base_sha[:12]}..{head_sha[:12]}."
        )

    norm_diff_out = diff_out.replace("\r\n", "\n")
    diff_sha256 = hashlib.sha256(norm_diff_out.encode("utf-8")).hexdigest()
    total_chars = len(norm_diff_out)
    truncated = total_chars > max_diff_chars
    if truncated:
        unified_diff = (
            norm_diff_out[:max_diff_chars]
            + f"\n... [DIFF TRUNCATED: {total_chars} total chars > {max_diff_chars} inline limit; "
            f"inspect COMPLETE diff by fixed SHA via `git diff --no-color --no-ext-diff --no-textconv {base_sha} {head_sha}`]"
        )
    else:
        unified_diff = norm_diff_out

    return CommitDiffBundle(
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=changed_files,
        diff_stat=diff_stat,
        unified_diff=unified_diff,
        diff_complete=True,
        diff_truncated=truncated,
        diff_total_chars=total_chars,
        diff_sha256=diff_sha256,
    )


def _safe_branch_slug(task_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", task_id.strip()).strip("-")
    return slug or f"t-{uuid.uuid4().hex[:8]}"


class WorkspaceManager:
    """Manages Nice-provisioned isolated linked Git worktrees, candidate commits, safe cleanup, and dual-SHA merges."""

    def initialize_empty_repository(self, directory: Path) -> None:
        """Publish a local repository with an empty main commit in a selected empty directory."""
        if any(directory.iterdir()):
            raise FileExistsError(directory)

        # Prepare the complete repository before publishing .git so a failed commit leaves the folder empty.
        with tempfile.TemporaryDirectory(prefix=".nice-init-", dir=directory) as temp:
            staging = Path(temp)
            status, _, error = _run_git_raw(staging, "init", "--initial-branch=main", "--template=")
            if status != 0:
                raise WorkspaceIsolationError(f"git init failed: {error.strip()}")
            status, _, error = _run_git_raw(
                staging,
                "-c", "user.name=Nice",
                "-c", "user.email=nice@local",
                "-c", "commit.gpgsign=false",
                "commit", "--allow-empty", "-m", "Initial commit",
            )
            if status != 0:
                raise WorkspaceIsolationError(f"git commit failed: {error.strip()}")
            if any(entry != staging for entry in directory.iterdir()):
                raise FileExistsError(directory)
            (staging / ".git").rename(directory / ".git")

    def create_readonly_snapshot_worktree(
        self,
        repo_root: Path | str,
        *,
        base_sha: str,
        mission_id: str,
        snapshot_root: Path | str | None = None,
        lock_context: LockContext | None = None,
    ) -> Path:
        """Create a detached read-only snapshot worktree at `base_sha` for Stage 1/2 analysis."""
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        snap_base = Path(snapshot_root).resolve() if snapshot_root else (repo / ".nice" / "snapshots").resolve()
        snap_base.mkdir(parents=True, exist_ok=True)
        slug = _safe_branch_slug(f"{mission_id}_{uuid.uuid4().hex[:6]}")
        snap_path = (snap_base / slug).resolve()
        with ctx.repo_lock(repo, timeout=15.0):
            frozen_args = verify_safe_git_context(repo, trees_to_scan=(base_sha,), lock_context=ctx)
            rc_add, _, err_add = _run_git_raw(
                repo,
                "worktree",
                "add",
                "--detach",
                str(snap_path),
                base_sha,
                safe_prefix_extra=frozen_args,
            )
            if rc_add != 0:
                raise WorkspaceIsolationError(
                    f"Failed to create Stage 1/2 snapshot worktree `{snap_path}` at `{base_sha}`: {err_add.strip()}"
                )
        return snap_path

    def remove_snapshot_worktree(
        self,
        repo_root: Path | str,
        snapshot_path: Path | str,
        *,
        lock_context: LockContext | None = None,
    ) -> None:
        """Cleanly remove a temporary Stage 1/2 detached snapshot worktree."""
        repo = Path(repo_root).resolve()
        snap = Path(snapshot_path).resolve()
        if not snap.exists():
            return
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            frozen_args = verify_safe_git_context(repo, lock_context=ctx)
            rc, _, _ = _run_git_raw(
                repo,
                "worktree",
                "remove",
                "--force",
                str(snap),
                safe_prefix_extra=frozen_args,
            )
            if rc != 0 and snap.exists():
                shutil.rmtree(snap, ignore_errors=True)
                _run_git_raw(repo, "worktree", "prune", safe_prefix_extra=frozen_args)

    def provision_worktree(
        self,
        repo_root: Path | str,
        *,
        task_id: str,
        worktree_root: Path | str | None = None,
        base_branch: str | None = None,
        start_point: str | None = None,
        lock_context: LockContext | None = None,
    ) -> ManagedWorktreeRecord:
        """Create and verify a fresh linked Git worktree branched from `start_point` or `base_branch` HEAD."""
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            rc_top, top_out = _run_git(repo, "rev-parse", "--show-toplevel")
            if rc_top != 0 or not top_out or Path(top_out).resolve() != repo:
                raise WorkspaceIsolationError(f"`{repo}` is not a Git repository root.")

            if base_branch:
                target_branch = base_branch.strip()
            else:
                rc_br, current_br = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
                if rc_br != 0 or not current_br:
                    raise WorkspaceIsolationError(
                        f"Repository `{repo}` has detached HEAD; pass explicit `base_branch`."
                    )
                target_branch = current_br

            if start_point:
                rc_rev, resolved_start = _run_git(repo, "rev-parse", "--verify", f"{start_point}^{{commit}}")
                if rc_rev != 0 or not resolved_start:
                    raise WorkspaceIsolationError(f"Invalid `start_point` commit `{start_point}`.")
                base_sha = resolved_start
            else:
                base_sha = get_branch_head_sha(repo, target_branch)

            frozen_args = verify_safe_git_context(repo, trees_to_scan=(base_sha,), lock_context=ctx)
            wt_root = Path(worktree_root).resolve() if worktree_root else (repo / ".nice" / "worktrees").resolve()
            wt_root.mkdir(parents=True, exist_ok=True)

            slug = _safe_branch_slug(task_id)
            branch_name = f"nice/{slug}"
            wt_path = (wt_root / slug).resolve()
            if wt_path.exists():
                raise WorkspaceIsolationError(f"Managed worktree path already exists: `{wt_path}`.")

            rc_add, _, err_add = _run_git_raw(
                repo,
                "worktree",
                "add",
                "-b",
                branch_name,
                str(wt_path),
                base_sha,
                safe_prefix_extra=frozen_args,
            )
            if rc_add != 0:
                raise WorkspaceIsolationError(
                    f"Failed to provision linked worktree `{wt_path}` on `{branch_name}`: {err_add.strip()}"
                )

            check = verify_isolated_workspace(
                wt_path,
                expected_repo_root=repo,
                managed_worktree_root=wt_root,
            )
            if not check.is_isolated_worktree:
                raise WorkspaceIsolationError(
                    f"Newly provisioned worktree failed isolation verification: {check.reason}"
                )

            return ManagedWorktreeRecord(
                id=f"wt_{uuid.uuid4().hex[:12]}",
                task_id=task_id,
                repo_root=str(repo),
                worktree_root=str(wt_root),
                worktree_path=str(wt_path),
                branch_name=branch_name,
                target_branch=target_branch,
                base_commit_sha=base_sha,
                status="active",
            )

    def commit_candidate_changes(
        self,
        worktree_path: Path | str,
        *,
        message: str,
        expected_repo_root: Path | str | None = None,
        managed_worktree_root: Path | str | None = None,
        author_name: str = "Nice Agent",
        author_email: str = "nice@local.nice",
        lock_context: LockContext | None = None,
    ) -> str:
        """Stage and commit pending candidate changes inside an isolated linked worktree, returning exact HEAD SHA."""
        wt = Path(worktree_path).resolve()
        ctx = lock_context or LockContext()
        with ctx.worktree_lock(wt, timeout=15.0):
            with ctx.repo_lock(wt, timeout=15.0):
                check = verify_isolated_workspace(
                    wt,
                    expected_repo_root=expected_repo_root,
                    managed_worktree_root=managed_worktree_root,
                )
                if not check.is_isolated_worktree:
                    raise WorkspaceIsolationError(
                        f"Refusing candidate commit outside verified linked worktree: {check.reason}"
                    )

                snap = capture_git_snapshot(wt)
                if snap.is_clean:
                    if not snap.head_sha:
                        raise WorkspaceIsolationError(f"Worktree `{wt}` has no HEAD commit.")
                    return snap.head_sha

                trees = (snap.head_sha,) if snap.head_sha else ()
                frozen_args = verify_safe_git_context(
                    wt,
                    trees_to_scan=trees,
                    check_working_tree=True,
                    lock_context=ctx,
                )

                rc_add, _, err_add = _run_git_raw(wt, "add", "-A", safe_prefix_extra=frozen_args)
                if rc_add != 0:
                    raise RuntimeError(f"git add -A failed in `{wt}`: {err_add.strip()}")

                rc_ci, _, err_ci = _run_git_raw(
                    wt,
                    "-c",
                    f"user.name={author_name}",
                    "-c",
                    f"user.email={author_email}",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "--no-verify",
                    "-m",
                    message,
                    safe_prefix_extra=frozen_args,
                )
                if rc_ci != 0:
                    raise RuntimeError(f"git commit failed in `{wt}`: {err_ci.strip()}")

                post = capture_git_snapshot(wt)
                if not post.head_sha or not post.is_clean:
                    raise RuntimeError(f"Worktree `{wt}` is not clean after commit.")
                return post.head_sha

    def safe_remove_worktree(
        self,
        repo_root: Path | str,
        worktree_path: Path | str,
        *,
        task_status: TaskStatus,
        target_branch: str | None = None,
        base_commit_sha: str | None = None,
        force: bool = False,
        lock_context: LockContext | None = None,
    ) -> tuple[bool, str]:
        """Safely remove a managed worktree ONLY when retention rules and current-commit ancestry allow."""
        repo = Path(repo_root).resolve()
        wt = Path(worktree_path).resolve()
        if not wt.exists():
            return True, "Worktree directory already absent."

        ctx = lock_context or LockContext()
        with ctx.worktree_lock(wt, timeout=15.0):
            with ctx.repo_lock(repo, timeout=15.0):
                if not force:
                    if task_status in (
                        TaskStatus.FAILED,
                        TaskStatus.AWAITING_SOL_REVIEW,
                        TaskStatus.RUNNING,
                        TaskStatus.WAITING_APPROVAL,
                        TaskStatus.ESCALATION_REQUIRED,
                    ):
                        return False, f"Retaining worktree `{wt}` because task status is `{task_status.value}`."
                    snap = capture_git_snapshot(wt)
                    if not snap.is_clean:
                        return False, f"Retaining worktree `{wt}` because it has uncommitted changes ({len(snap.porcelain_lines)} entries)."
                    if not snap.head_sha:
                        return False, f"Retaining worktree `{wt}` because HEAD cannot be resolved."
                    if not target_branch:
                        return False, f"Retaining worktree `{wt}` because `target_branch` is unknown; cannot verify ancestry."
                    is_merged = is_commit_ancestor(repo, snap.head_sha, target_branch)
                    if not is_merged:
                        return (
                            False,
                            f"Retaining worktree `{wt}` because current HEAD `{snap.head_sha[:12]}` is NOT "
                            f"confirmed as an ancestor of target branch `{target_branch}`.",
                        )

                frozen_args = verify_safe_git_context(repo, lock_context=ctx)
                args = ["worktree", "remove"]
                if force:
                    args.append("--force")
                args.append(str(wt))
                rc, _, err = _run_git_raw(repo, *args, safe_prefix_extra=frozen_args)
                if rc != 0:
                    return False, f"git worktree remove failed: {err.strip()}"
                return True, f"Removed managed worktree `{wt}`."

    def precompute_merge_commit_oid(
        self,
        repo_root: Path | str,
        *,
        candidate_branch: str,
        target_branch: str,
        expected_head_sha: str,
        expected_target_sha: str,
        approval_id: str = "",
        receipt_id: str = "",
        author_name: str = "Nice Merge",
        author_email: str = "nice@local.nice",
        lock_context: LockContext | None = None,
    ) -> tuple[str, tuple[str, ...]]:
        """Verify preconditions + trees and precompute deterministic merge commit OID before `executing_git`."""
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            snap = capture_git_snapshot(repo)
            checked_out_on_target = snap.branch == target_branch
            if checked_out_on_target and not snap.is_clean:
                raise MergePreconditionError(
                    f"Target repository `{repo}` has uncommitted changes on `{target_branch}`; refusing merge."
                )

            actual_target_sha = get_branch_head_sha(repo, target_branch)
            if actual_target_sha != expected_target_sha:
                raise MergePreconditionError(
                    f"Target branch `{target_branch}` HEAD drifted since approval "
                    f"(approved={expected_target_sha[:12]}, current={actual_target_sha[:12]}). "
                    "Old merge approval is INVALIDATED; re-review and re-approve required."
                )

            actual_candidate_sha = get_branch_head_sha(repo, candidate_branch)
            if actual_candidate_sha != expected_head_sha:
                raise MergePreconditionError(
                    f"Candidate branch `{candidate_branch}` HEAD drifted since approval "
                    f"(approved={expected_head_sha[:12]}, current={actual_candidate_sha[:12]}). "
                    "Old merge approval is INVALIDATED; re-run quality gates and Sol review."
                )

            frozen_args = verify_safe_git_context(
                repo,
                trees_to_scan=(expected_target_sha, expected_head_sha),
                check_working_tree=True,
                lock_context=ctx,
            )
            rc_mt, mt_out, mt_err = _run_git_raw(
                repo,
                "merge-tree",
                "--write-tree",
                expected_target_sha,
                expected_head_sha,
                safe_prefix_extra=frozen_args,
            )
            if rc_mt != 0 or not mt_out.strip():
                detail = (mt_err or mt_out).strip()
                raise MergePreconditionError(
                    f"git merge-tree failed or detected conflicts between `{expected_target_sha[:12]}` "
                    f"and `{expected_head_sha[:12]}`: {detail[:400]}"
                )
            tree_oid = mt_out.splitlines()[0].strip()

            trailers: list[str] = []
            if approval_id:
                trailers.append(f"Nice-Approval-Id: {approval_id}")
            if receipt_id:
                trailers.append(f"Nice-Review-Receipt: {receipt_id}")
            commit_msg = f"Merge nice candidate {candidate_branch} ({expected_head_sha[:12]}) into {target_branch}"
            if trailers:
                commit_msg += "\n\n" + "\n".join(trailers)

            commit_env = {
                "GIT_AUTHOR_NAME": author_name,
                "GIT_AUTHOR_EMAIL": author_email,
                "GIT_COMMITTER_NAME": author_name,
                "GIT_COMMITTER_EMAIL": author_email,
            }
            rc_ct, ct_out, ct_err = _run_git_raw(
                repo,
                "-c",
                "commit.gpgsign=false",
                "commit-tree",
                tree_oid,
                "-p",
                expected_target_sha,
                "-p",
                expected_head_sha,
                "-m",
                commit_msg,
                extra_env=commit_env,
                safe_prefix_extra=frozen_args,
            )
            if rc_ct != 0 or not ct_out.strip():
                raise MergePreconditionError(f"git commit-tree failed: {ct_err.strip()}")
            return ct_out.strip(), frozen_args

    def execute_atomic_merge_ref_update(
        self,
        repo_root: Path | str,
        *,
        candidate_branch: str,
        target_branch: str,
        expected_head_sha: str,
        expected_target_sha: str,
        expected_merge_commit_oid: str,
        frozen_args: tuple[str, ...] | None = None,
        lock_context: LockContext | None = None,
        before_atomic_ref_update: Callable[[], None] | None = None,
    ) -> None:
        """Execute atomic dual-ref `git update-ref --stdin` without syncing the working tree."""
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            if frozen_args is None:
                frozen_args = verify_safe_git_context(
                    repo,
                    trees_to_scan=(expected_target_sha, expected_head_sha),
                    lock_context=ctx,
                )
            if before_atomic_ref_update is not None:
                before_atomic_ref_update()
            tx_payload = (
                "start\n"
                f"verify refs/heads/{candidate_branch} {expected_head_sha}\n"
                f"update refs/heads/{target_branch} {expected_merge_commit_oid} {expected_target_sha}\n"
                "prepare\n"
                "commit\n"
            ).encode("utf-8")
            rc_ur, _, ur_err, is_indeterminate = _run_git_bytes_outcome(
                repo,
                "update-ref",
                "--stdin",
                input_bytes=tx_payload,
                safe_prefix_extra=frozen_args,
            )
            if is_indeterminate:
                raise MergeOutcomeUnknownError(
                    f"Atomic dual-SHA ref update indeterminate (timeout/OS error): {ur_err}"
                )
            if rc_ur != 0:
                raise MergePreconditionError(
                    f"Atomic dual-SHA ref update rejected (external concurrent ref movement detected): {ur_err.strip()}"
                )

    def sync_target_worktree_safe(
        self,
        repo_root: Path | str,
        *,
        target_branch: str,
        expected_target_sha: str,
        merge_commit_sha: str,
        frozen_args: tuple[str, ...] | None = None,
        lock_context: LockContext | None = None,
    ) -> str:
        """Safely synchronize target checkout ONLY when `live_ref_sha == merge_commit_sha` and worktree is clean.

        Returns one of: `'synced'`, `'needs_human_sync'`, `'skipped_target_advanced'`.
        """
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            live_ref_sha = get_branch_head_sha(repo, target_branch)
            if live_ref_sha != merge_commit_sha:
                return "skipped_target_advanced"
            rc_br, current_br = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
            if rc_br != 0 or current_br != target_branch:
                return "synced"
            if frozen_args is None:
                frozen_args = verify_safe_git_context(
                    repo,
                    trees_to_scan=(expected_target_sha, merge_commit_sha),
                    check_working_tree=True,
                    lock_context=ctx,
                )
            if not _check_clean_commit_state(repo, merge_commit_sha, fail_fast=True, safe_prefix_extra=frozen_args):
                return "synced"
            if _check_clean_commit_state(repo, expected_target_sha, safe_prefix_extra=frozen_args):
                return "needs_human_sync"
            sync_post_merge_worktree(
                repo,
                target_branch=target_branch,
                expected_target_sha=expected_target_sha,
                merge_commit_sha=merge_commit_sha,
                safe_prefix_extra=frozen_args,
            )
            return "synced"

    def controlled_merge(
        self,
        repo_root: Path | str,
        *,
        candidate_branch: str,
        target_branch: str,
        expected_head_sha: str,
        expected_target_sha: str,
        approval_id: str = "",
        receipt_id: str = "",
        author_name: str = "Nice Merge",
        author_email: str = "nice@local.nice",
        before_atomic_ref_update: Callable[[], None] | None = None,
        before_working_tree_sync: Callable[[], None] | None = None,
        lock_context: LockContext | None = None,
    ) -> str:
        """Execute an ATOMIC dual-SHA verified merge into `target_branch` under repo OS lock."""
        repo = Path(repo_root).resolve()
        ctx = lock_context or LockContext()
        with ctx.repo_lock(repo, timeout=15.0):
            merge_commit_sha, frozen_args = self.precompute_merge_commit_oid(
                repo,
                candidate_branch=candidate_branch,
                target_branch=target_branch,
                expected_head_sha=expected_head_sha,
                expected_target_sha=expected_target_sha,
                approval_id=approval_id,
                receipt_id=receipt_id,
                author_name=author_name,
                author_email=author_email,
                lock_context=ctx,
            )
            self.execute_atomic_merge_ref_update(
                repo,
                candidate_branch=candidate_branch,
                target_branch=target_branch,
                expected_head_sha=expected_head_sha,
                expected_target_sha=expected_target_sha,
                expected_merge_commit_oid=merge_commit_sha,
                frozen_args=frozen_args,
                lock_context=ctx,
                before_atomic_ref_update=before_atomic_ref_update,
            )
            if before_working_tree_sync is not None:
                before_working_tree_sync()
            sync_post_merge_worktree(
                repo,
                target_branch=target_branch,
                expected_target_sha=expected_target_sha,
                merge_commit_sha=merge_commit_sha,
            )
            return merge_commit_sha

    def rebase_candidate(
        self,
        repo_root: Path | str,
        worktree_path: Path | str,
        *,
        target_branch: str,
        expected_repo_root: Path | str | None = None,
        managed_worktree_root: Path | str | None = None,
        author_name: str = "Nice Rebase",
        author_email: str = "nice@local.nice",
        lock_context: LockContext | None = None,
    ) -> tuple[str, str]:
        """Explicitly rebase a clean candidate worktree onto current `target_branch` HEAD."""
        repo = Path(repo_root).resolve()
        wt = Path(worktree_path).resolve()
        ctx = lock_context or LockContext()
        with ctx.worktree_lock(wt, timeout=15.0):
            with ctx.repo_lock(repo, timeout=15.0):
                check = verify_isolated_workspace(
                    wt,
                    expected_repo_root=expected_repo_root or repo,
                    managed_worktree_root=managed_worktree_root,
                )
                if not check.is_isolated_worktree or not check.branch:
                    raise WorkspaceIsolationError(f"Refusing rebase outside verified linked worktree: {check.reason}")

                snap = capture_git_snapshot(wt)
                if not snap.is_clean or not snap.head_sha:
                    raise MergePreconditionError(
                        f"Worktree `{wt}` must be clean and committed before explicit rebase."
                    )

                target_sha = get_branch_head_sha(repo, target_branch)
                rc_rl, rl_out, _ = _run_git_raw(wt, "rev-list", f"{target_sha}..{snap.head_sha}")
                replay_trees = [target_sha]
                if rc_rl == 0 and rl_out.strip():
                    replay_trees.extend(ln.strip() for ln in rl_out.splitlines() if ln.strip())
                else:
                    replay_trees.append(snap.head_sha)
                frozen_args = verify_safe_git_context(wt, trees_to_scan=tuple(replay_trees), lock_context=ctx)

                env = {
                    "GIT_AUTHOR_NAME": author_name,
                    "GIT_AUTHOR_EMAIL": author_email,
                    "GIT_COMMITTER_NAME": author_name,
                    "GIT_COMMITTER_EMAIL": author_email,
                }
                rc_rb, _, err_rb = _run_git_raw(
                    wt,
                    "-c",
                    "commit.gpgsign=false",
                    "rebase",
                    target_sha,
                    extra_env=env,
                    safe_prefix_extra=frozen_args,
                )
                if rc_rb != 0:
                    _run_git_raw(wt, "rebase", "--abort", safe_prefix_extra=frozen_args)
                    raise MergePreconditionError(
                        f"git rebase onto `{target_branch}` ({target_sha[:12]}) failed and was aborted cleanly: {err_rb.strip()}"
                    )

                post = capture_git_snapshot(wt)
                if not post.head_sha or not post.is_clean:
                    raise MergePreconditionError(f"Worktree `{wt}` is not clean after rebase.")
                return target_sha, post.head_sha
