"""Base adapter protocol and unified Nice exception hierarchy."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import sys
from typing import Any, Awaitable, Callable, Protocol, Sequence

from nice.config import ModelProfileName, PermissionMode, Provider


class NiceError(Exception):
    """Base error for Nice."""


class ModelPolicyViolationError(NiceError):
    """Raised whenever code attempts to switch to an unapproved or non-requested model."""


_TESTS_ROOT_REAL = Path(os.path.realpath(str(Path(__file__).resolve().parent.parent.parent / "tests")))
_TESTS_FAKES_ROOT_REAL = Path(os.path.realpath(str(_TESTS_ROOT_REAL / "fakes")))


def _is_current_python_executable(exe_arg: str) -> bool:
    if not exe_arg or not exe_arg.strip():
        return False
    cand_abs = os.path.normcase(os.path.abspath(exe_arg))
    cur_abs = os.path.normcase(os.path.abspath(sys.executable))
    if cand_abs == cur_abs:
        return True
    cand_real = os.path.normcase(os.path.realpath(exe_arg))
    cur_real = os.path.normcase(os.path.realpath(sys.executable))
    return cand_real == cur_real


def enforce_live_model_spawn_guard(
    argv: Sequence[str],
    *,
    custom_argv: Sequence[str] | None,
    cwd: Path | str | None = None,
) -> list[str]:
    """Fail-closed guard blocking live LLM CLI launches when `NICE_ALLOW_LIVE_MODELS=0`.

    Strictly permits ONLY controlled Python fake server scripts physically residing under `tests/fakes/`
    (no `-c` inline code, no `-m` module search, no symlinks escaping `tests/fakes/`). Resolves relative
    paths against the child's actual `cwd` and returns an argv list bound to the verified realpath.
    Scoped strictly to LLM adapter `start()` so OS sandbox tooling (`codex sandbox` in L2) is never disrupted.
    """
    out_argv = [str(a) for a in argv]
    if os.environ.get("NICE_ALLOW_LIVE_MODELS") != "0":
        return out_argv
    if custom_argv is None or not out_argv:
        raise ModelPolicyViolationError(
            "Live native model CLI execution is disabled by NICE_ALLOW_LIVE_MODELS=0."
        )
    if not _is_current_python_executable(out_argv[0]):
        raise ModelPolicyViolationError(
            f"Refusing non-Python adapter executable `{out_argv[0]}` while NICE_ALLOW_LIVE_MODELS=0."
        )

    if len(out_argv) < 2:
        raise ModelPolicyViolationError(
            "Refusing bare Python invocation without controlled fake server script while NICE_ALLOW_LIVE_MODELS=0."
        )

    target = out_argv[1]
    if target.startswith("-"):
        raise ModelPolicyViolationError(
            f"Refusing Python option `{target}` while NICE_ALLOW_LIVE_MODELS=0; "
            "pass only `[sys.executable, '<tests/fakes/*.py>', ...]` with no interpreter flags."
        )

    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    cand_path = Path(target)
    if not cand_path.is_absolute():
        cand_path = base_dir / cand_path

    try:
        script_real = Path(os.path.realpath(str(cand_path)))
        script_real.relative_to(_TESTS_FAKES_ROOT_REAL)
        if script_real.is_file() and script_real.suffix.lower() == ".py":
            out_argv[0] = sys.executable
            out_argv[1] = str(script_real)
            return out_argv
    except (OSError, ValueError):
        pass

    raise ModelPolicyViolationError(
        f"Refusing untrusted adapter target `{target}` outside `tests/fakes/` while NICE_ALLOW_LIVE_MODELS=0."
    )


class TransportClosedError(NiceError):
    """Raised when an underlying agent stdio transport closes unexpectedly."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stderr_tail: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail or []


class RpcError(NiceError):
    """Raised when the remote JSON-RPC server returns an error object."""

    def __init__(self, method: str, code: int | None, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC error on `{method}` (code={code}): {message}")
        self.method = method
        self.code = code
        self.rpc_message = message
        self.data = data


class ApprovalTimeoutError(NiceError):
    """Raised when a pending approval request times out."""


class WorkspaceIsolationError(NiceError):
    """Raised when an operation violates workspace isolation or path boundaries."""


class SideEffectReplayError(NiceError):
    """Raised when attempting to replay a task run that already produced or may have produced side effects."""


class ConcurrentRunError(NiceError):
    """Raised when a second CLI/process tries to start a run for a task that already has an active run."""


class DirectoryLockError(NiceError):
    """Raised when acquiring a persistent directory read/write lock fails due to an active conflicting holder."""


class QualityGateError(NiceError):
    """Raised when independent quality gate execution fails, is unsandboxed, or detects post-test tampering."""


class MergePreconditionError(NiceError):
    """Raised when commit-bound merge preconditions fail (including candidate or target SHA drift)."""


class MergeOutcomeUnknownError(NiceError):
    """Raised when an atomic merge Git execution times out or aborts without explicit CAS proof."""


class QueueError(NiceError):
    """Raised on invalid parallel task queue configuration, dependency cycles, or state transitions."""


class UnsupportedSchemaVersionError(NiceError):
    """Raised when an existing SQLite DB or committed WAL has user_version > supported version."""


class DatabaseProbeError(NiceError):
    """Raised when pre-open zero-mutation DB/WAL probing fails closed on unreadable or malformed state."""


class ProtocolEvidenceMissingError(ModelPolicyViolationError):
    """Raised when provider session/resume lacks verifiable protocol evidence for bound policy."""


class LockContendedError(DirectoryLockError):
    """Structured error when a cross-DB repo OS lock or directory lock is contended."""

    code = "LOCK_CONTENDED"


class MissionError(NiceError):
    """Structured error raised during Mission or DAG workflow orchestration."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


class DeferredApprovalReply(dict[str, Any]):
    """Internal transport envelope; its one-shot authorization is never serialized."""

    def __init__(
        self, reply: dict[str, Any], commit: Callable[[], bool], denial: dict[str, Any]
    ) -> None:
        super().__init__(reply)
        self._commit: Callable[[], bool] | None = commit
        self.denial = denial
        self.dispatch_committed = False

    @property
    def pending(self) -> bool:
        return self._commit is not None

    def consume(self) -> bool:
        commit, self._commit = self._commit, None
        self.dispatch_committed = commit is not None and bool(commit())
        return self.dispatch_committed


@dataclass
class AdapterEvent:
    """Normalized real-time event emitted by any protocol adapter."""

    kind: str  # text_delta, tool_started, tool_output, tool_completed, side_effect, status, usage, warning, error, turn_completed
    provider: Provider
    model_profile: ModelProfileName
    native_session_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class AdapterApprovalRequest:
    """Normalized server-initiated approval/permission request."""

    provider: Provider
    model_profile: ModelProfileName
    native_session_id: str | None
    native_method: str
    category: str  # command_execution, file_change, permissions, user_input, other
    summary: str
    cwd: str | None = None
    command: str | None = None
    target_paths: list[str] = field(default_factory=list)
    granted_scope: list[str] = field(default_factory=list)
    options: list[dict[str, Any]] = field(default_factory=list)
    raw_params: dict[str, Any] = field(default_factory=dict)
    # None means the adapter cannot attest to all file effects; advisory paths are still shown to the user.
    project_file_paths: tuple[str, ...] | None = None


@dataclass
class AdapterApprovalDecision:
    """Normalized approval outcome returned by ApprovalBroker to an adapter."""

    approved: bool
    reason: str = ""
    cancel_turn: bool = False
    selected_option_id: str | None = None
    decided_by: str = "user"
    on_dispatch_commit: Callable[[], bool] | None = None


@dataclass
class SessionHandle:
    """Handle returned after creating or resuming a native agent session."""

    provider: Provider
    model_profile: ModelProfileName
    native_session_id: str
    native_model: str
    reasoning_level: str
    cwd: Path
    permission_mode: PermissionMode = PermissionMode.STRICT_ASK
    resumed: bool = False
    applied_mode: str | None = None
    verified_branch: str | None = None
    verified_repo_common_dir: Path | None = None
    expected_repo_root: Path | None = None
    managed_worktree_root: Path | None = None
    active_binding: Any = None


@dataclass
class TurnResult:
    """Result of executing a single prompt turn."""

    provider: Provider
    model_profile: ModelProfileName
    native_session_id: str
    status: str  # completed, failed, cancelled, interrupted
    text: str
    duration_s: float
    stop_reason: str | None = None
    error: str | None = None
    side_effect_observed: bool = False
    side_effect_uncertain: bool = False
    output_incomplete: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    native_turn_id: str | None = None
    error_code: str | None = None
    rate_limited: bool = False
    normalized_usage: dict[str, Any] = field(default_factory=dict)


_RATE_LIMIT_CODEX_CODES = frozenset(
    {
        "ratelimitexceeded",
        "usagelimitexceeded",
        "sessionbudgetexceeded",
        "serveroverloaded",
    }
)
_RETRY_AFTER_RE = re.compile(r"retry[-_ ]?after[^0-9]{0,8}(\d+(?:\.\d+)?)", re.IGNORECASE)


def normalize_error_code_tag(raw: Any) -> str:
    """Extract a stable string tag from Codex `codexErrorInfo` (str or tagged dict) or generic code."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        if isinstance(raw.get("type"), str) and raw["type"].strip():
            return raw["type"].strip()
        if len(raw) == 1:
            return str(next(iter(raw.keys()))).strip()
        for k in ("code", "reason", "status"):
            if isinstance(raw.get(k), str) and raw[k].strip():
                return raw[k].strip()
    return str(raw).strip()


def classify_provider_error(
    *,
    error_code: str | None = None,
    message: str | None = None,
    rpc_code: int | None = None,
    data: Any = None,
) -> tuple[bool, str, float | None]:
    """Classify provider error into `(rate_limited, normalized_category, retry_after_s)`."""
    tag = normalize_error_code_tag(error_code)
    tag_lower = tag.lower().replace("_", "").replace("-", "")
    msg = str(message or "")
    msg_lower = msg.lower()

    retry_after_s: float | None = None
    if isinstance(data, dict):
        for rk in ("retryAfter", "retry_after", "retryAfterSeconds", "retry_after_s"):
            val = data.get(rk)
            if isinstance(val, (int, float)) and val >= 0:
                retry_after_s = float(val)
                break
        if not tag:
            for ck in ("codexErrorInfo", "status", "reason", "errorCode", "code"):
                if data.get(ck) is not None:
                    tag = normalize_error_code_tag(data.get(ck))
                    tag_lower = tag.lower().replace("_", "").replace("-", "")
                    break
    if retry_after_s is None and msg:
        m = _RETRY_AFTER_RE.search(msg)
        if m:
            try:
                retry_after_s = float(m.group(1))
            except ValueError:
                retry_after_s = None

    if tag_lower in _RATE_LIMIT_CODEX_CODES:
        return True, tag, retry_after_s
    if tag_lower == "contextwindowexceeded":
        return False, tag, retry_after_s
    if rpc_code == 429 or "429" in msg_lower or "resource_exhausted" in msg_lower or "resourceexhausted" in tag_lower:
        return True, tag or "rate_limited_429", retry_after_s
    if "rate limit" in msg_lower or "ratelimit" in msg_lower or "too many requests" in msg_lower or "quota exceeded" in msg_lower:
        return True, tag or "rate_limited", retry_after_s
    if "overloaded" in msg_lower:
        return True, tag or "serverOverloaded", retry_after_s
    if tag:
        return False, tag, retry_after_s
    if rpc_code is not None:
        return False, f"rpc_{rpc_code}", retry_after_s
    if msg:
        return False, "provider_error", retry_after_s
    return False, "", retry_after_s


@dataclass
class HealthReport:
    """Adapter preflight diagnostics."""

    provider: Provider
    ok: bool
    cli_version: str
    executable: str
    available_models: list[str] = field(default_factory=list)
    missing_approved_models: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


EventCallback = Callable[[AdapterEvent], Awaitable[None]]
ApprovalCallback = Callable[[AdapterApprovalRequest], Awaitable[AdapterApprovalDecision]]
SideEffectCallback = Callable[[str, bool], Awaitable[None]]  # (summary, confirmed)
SyncSideEffectCallback = Callable[[str, bool], None]  # synchronous pre-crash persistence hook


class AgentAdapter(Protocol):
    provider: Provider

    async def start(self) -> None: ...
    async def health_check(self) -> HealthReport: ...

    async def open_session(
        self,
        *,
        cwd: Path,
        model_profile: ModelProfileName,
        session_id: str | None = None,
        reasoning_level: str | None = None,
        permission_mode: PermissionMode = PermissionMode.STRICT_ASK,
        workspace_verified_isolated: bool = False,
    ) -> SessionHandle: ...

    async def run_turn(
        self,
        session: SessionHandle,
        prompt: str,
        *,
        on_event: EventCallback,
        on_approval: ApprovalCallback,
        on_side_effect: SideEffectCallback | None = None,
        timeout_s: float | None = None,
    ) -> TurnResult: ...

    async def cancel_turn(self, session: SessionHandle) -> None: ...
    async def close(self) -> None: ...
