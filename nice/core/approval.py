"""Approval broker with explicit security responsibility boundaries, serialized cancellable CLI prompts, and read-only guard.

Security Responsibility Boundary (explicit design contract):
1. Primary Isolation Boundary — Native OS Sandbox:
   Codex restricted fs/network sandbox and Antigravity AppContainer terminal sandbox
   (`agy acp --sandbox`) provide OS-enforced containment.
2. Primary Decision Gate — Native Protocol Approval:
   Command execution, out-of-workspace access, elevated permissions, and merges are
   paused by the native agent harness (`item/*/requestApproval`, `session/request_permission`)
   and routed through `ApprovalBroker` for explicit human or policy confirmation.
3. Auxiliary Defense-in-Depth ONLY — Command/Path Risk Classifier:
   Pattern matching below is STRICTLY an auxiliary risk-annotation and early-warning
   layer. It CANNOT and DOES NOT claim to detect or block all dangerous commands
   (obfuscated shells, indirect scripts, language one-liners, etc.). It must NEVER be
   relied upon as a substitute for the OS sandbox or human review.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Awaitable, Callable, Sequence
import uuid

from nice.adapters.base import AdapterApprovalDecision, AdapterApprovalRequest
from nice.adapters.jsonrpc import SERVER_REQUEST_DEADLINE
from nice.config import DEFAULT_APPROVAL_TIMEOUT_S, DEFAULT_PROTECTED_PATH_PATTERNS
from nice.core.models import ApprovalRecord, ApprovalStatus, ApprovalType
from nice.core.project_policy import (
    evaluate_policy_approval_request,
    is_policy_currently_valid,
)
from nice.core.store import NiceStore
from nice.core.workspace import is_path_within, resolve_git_common_dir

SECURITY_BOUNDARY_STATEMENT = (
    "OS sandbox = primary containment; native protocol approval = primary authorization gate; "
    "command pattern heuristics = auxiliary risk-annotation ONLY (not exhaustive protection)."
)

_AUXILIARY_HIGH_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_push_or_force", re.compile(r"\bgit\s+(push|reset\s+--hard|clean\s+-fd|rebase\s+-i)\b", re.I)),
    ("recursive_delete_posix", re.compile(r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r", re.I)),
    ("recursive_delete_win", re.compile(r"\b(remove-item\b.*-recurse|rmdir\s+/s|del\s+/[fqsa]*s)\b", re.I)),
    ("disk_or_system_cmd", re.compile(r"\b(format(\.com)?|diskpart|shutdown|bcdedit|reg\s+delete)\b", re.I)),
    ("remote_pipe_exec", re.compile(r"\b(curl|wget|irm|invoke-webrequest)\b.*(\|\s*(sh|bash|pwsh|powershell|iex)|\biex\b)", re.I)),
    ("sensitive_credential_path", re.compile(r"(\.ssh|\.aws|\.git-credentials|id_rsa|AppData\\Roaming\\\.codex)", re.I)),
)


@dataclass(frozen=True)
class RiskAssessment:
    level: str  # low, medium, high, critical
    reasons: tuple[str, ...]
    out_of_workspace: bool


def assess_approval_risk(
    req: AdapterApprovalRequest,
    *,
    authorized_workspace: Path | None = None,
) -> RiskAssessment:
    """Auxiliary risk classification (defense-in-depth only, non-exhaustive)."""
    reasons: list[str] = []
    out_of_workspace = False

    if authorized_workspace is not None:
        if req.cwd and not is_path_within(req.cwd, authorized_workspace):
            out_of_workspace = True
            reasons.append(f"cwd_outside_workspace:{req.cwd}")
        for target in req.target_paths:
            if target and not is_path_within(target, authorized_workspace):
                out_of_workspace = True
                reasons.append(f"path_outside_workspace:{target}")
        for scope_path in req.granted_scope:
            if not scope_path:
                continue
            if scope_path.startswith("special:"):
                # Codex `FileSystemSpecialPath` (`root`, `tmpdir`, `slash_tmp`, `project_roots`, `unknown`, etc.)
                # represents host/special scope outside a verified single worktree -> fail-closed out_of_workspace (P1-4).
                out_of_workspace = True
                reasons.append(f"special_scope_outside_workspace:{scope_path}")
            elif scope_path.startswith("glob:"):
                # Codex `GlobPatternFileSystemPath` cannot be statically proven bounded to this worktree -> fail-closed (P1-4).
                out_of_workspace = True
                reasons.append(f"glob_scope_outside_workspace:{scope_path}")
            elif scope_path == "network:enabled":
                # Phase 1 enforces `networkAccess: false`; network permission escalation is hard-denied (P1-4).
                out_of_workspace = True
                reasons.append("network_permission_disallowed")
            elif not is_path_within(scope_path, authorized_workspace):
                out_of_workspace = True
                reasons.append(f"grant_scope_outside_workspace:{scope_path}")
    else:
        for scope_path in req.granted_scope:
            if scope_path.startswith("special:"):
                out_of_workspace = True
                reasons.append(f"special_scope_unbounded:{scope_path}")
            elif scope_path.startswith("glob:"):
                out_of_workspace = True
                reasons.append(f"glob_scope_unbounded:{scope_path}")
            elif scope_path == "network:enabled":
                out_of_workspace = True
                reasons.append("network_permission_disallowed")

    text_to_scan = " ".join(part for part in (req.command or "", req.summary) if part)
    for label, pattern in _AUXILIARY_HIGH_RISK_PATTERNS:
        if pattern.search(text_to_scan):
            reasons.append(f"auxiliary_pattern:{label}")

    if out_of_workspace:
        level = "critical"
    elif reasons:
        level = "high"
    elif req.category == "permissions":
        level = "high"
    else:
        level = "medium"

    return RiskAssessment(level=level, reasons=tuple(reasons), out_of_workspace=out_of_workspace)


ApprovalPromptCallback = Callable[
    [ApprovalRecord, AdapterApprovalRequest, RiskAssessment],
    Awaitable[AdapterApprovalDecision],
]


async def default_deny_prompt(
    record: ApprovalRecord,
    req: AdapterApprovalRequest,
    risk: RiskAssessment,
) -> AdapterApprovalDecision:
    return AdapterApprovalDecision(
        approved=False,
        reason="No interactive approval handler configured (fail-closed default).",
        decided_by="policy_fail_closed",
    )


def _read_cancellable_tty_line(prompt_text: str, cancel_event: threading.Event) -> str | None:
    """Read a line from TTY without stranding a blocking input() thread on timeout/cancel."""
    if not sys.stdin or not sys.stdin.isatty():
        return None
    sys.stdout.write(prompt_text)
    sys.stdout.flush()

    if sys.platform == "win32":
        import msvcrt

        chars: list[str] = []
        while not cancel_event.is_set():
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return "".join(chars).strip().lower()
                if ch == "\x03":  # Ctrl+C
                    return "c"
                if ch == "\b":
                    if chars:
                        chars.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                else:
                    chars.append(ch)
                    sys.stdout.write(ch)
                    sys.stdout.flush()
            else:
                time.sleep(0.02)
        sys.stdout.write("\n[approval cancelled/timed out]\n")
        sys.stdout.flush()
        return None

    import select

    while not cancel_event.is_set():
        rlist, _, _ = select.select([sys.stdin], [], [], 0.02)
        if rlist:
            line = sys.stdin.readline()
            return line.strip().lower()
    return None


def build_cli_approval_prompt() -> ApprovalPromptCallback:
    """Serialized, cancellable interactive terminal approval prompt (fail-closed on non-TTY or unexited reader)."""
    previous_reader_done: list[threading.Event | None] = [None]

    async def _prompt(
        record: ApprovalRecord,
        req: AdapterApprovalRequest,
        risk: RiskAssessment,
    ) -> AdapterApprovalDecision:
        # P1-4: Never start a second terminal stdin reader if a previous cancelled reader has not confirmed exit!
        prev = previous_reader_done[0]
        if prev is not None and not prev.is_set():
            return AdapterApprovalDecision(
                approved=False,
                reason="Previous terminal approval reader has not exited yet; refusing overlapping stdin read (fail-closed).",
                decided_by="cli_stdin_overlap_guard",
            )

        cancel_event = threading.Event()
        done_event = threading.Event()
        previous_reader_done[0] = done_event

        def _ask() -> str | None:
            try:
                print("\n" + "=" * 72, flush=True)
                print(f"[APPROVAL REQUIRED] id={record.id} | risk={risk.level.upper()}", flush=True)
                print(f"  Provider / Profile : {req.provider.value} / {req.model_profile.value}", flush=True)
                print(f"  Category / Method  : {req.category} ({req.native_method})", flush=True)
                print(f"  Summary            : {req.summary}", flush=True)
                if req.command:
                    print(f"  Command            : {req.command}", flush=True)
                if req.cwd:
                    print(f"  CWD                : {req.cwd}", flush=True)
                if req.target_paths:
                    print(f"  Target Paths       : {', '.join(req.target_paths)}", flush=True)
                if req.granted_scope:
                    print(f"  Granted Scope      : {', '.join(req.granted_scope)}", flush=True)
                if risk.reasons:
                    print(f"  Risk Flags (aux)   : {', '.join(risk.reasons)}", flush=True)
                print(f"  Boundary Note      : {SECURITY_BOUNDARY_STATEMENT}", flush=True)
                print("=" * 72, flush=True)
                return _read_cancellable_tty_line(
                    "Approve? [y]es / [n]o / [c]ancel turn (default: n): ",
                    cancel_event,
                )
            finally:
                done_event.set()

        reader_task = asyncio.create_task(asyncio.to_thread(_ask))
        try:
            answer = await asyncio.shield(reader_task)
        except asyncio.CancelledError:
            cancel_event.set()
            # Wait up to 2.0s for polling loop (20ms tick) to confirm exit before releasing `_prompt_lock` (P1-4).
            try:
                await asyncio.shield(asyncio.wait_for(reader_task, timeout=2.0))
            except Exception:
                pass
            raise
        finally:
            cancel_event.set()
            if not done_event.is_set():
                try:
                    await asyncio.shield(asyncio.wait_for(reader_task, timeout=2.0))
                except Exception:
                    pass
            if done_event.is_set() and previous_reader_done[0] is done_event:
                previous_reader_done[0] = None

        if answer is None:
            return AdapterApprovalDecision(
                approved=False,
                reason="Non-TTY stdin or prompt cancelled (fail-closed).",
                decided_by="cli_fail_closed",
            )
        if answer in ("y", "yes"):
            return AdapterApprovalDecision(approved=True, reason="Approved in CLI", decided_by="user")
        if answer in ("c", "cancel"):
            return AdapterApprovalDecision(
                approved=False,
                reason="Cancelled by user in CLI",
                cancel_turn=True,
                decided_by="user",
            )
        return AdapterApprovalDecision(approved=False, reason="Denied by user in CLI", decided_by="user")

    return _prompt


_ACP_FILE_WRITE_METHODS = frozenset(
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


def _matches_protected_pattern(rel_posix: str, patterns: Sequence[str]) -> str | None:
    norm = _strip_dot_slash(rel_posix)
    for pat in patterns:
        p = _strip_dot_slash(pat)
        if p.endswith("/**"):
            prefix = p[:-2]
            if norm == p[:-3] or norm.startswith(prefix):
                return pat
        elif p.endswith("/"):
            if norm == p[:-1] or norm.startswith(p) or f"/{p}" in f"/{norm}":
                return pat
        elif fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(Path(norm).name, p):
            return pat
    return None


def _resolve_strict_no_escape(raw_target: str, worktree_root: Path) -> tuple[Path | None, str | None]:
    """Resolve `raw_target` strictly via `realpath` + parent junction check; return `(resolved, error_reason)`."""
    if not isinstance(raw_target, str) or not raw_target.strip():
        return None, "Empty or missing target path."
    cleaned = raw_target.strip()
    if any(ch in cleaned for ch in ("*", "?", "\x00")):
        return None, f"Ambiguous wildcard/control character in target path `{cleaned}`."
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


def evaluate_acp_stage3_write_permission(
    req: AdapterApprovalRequest,
    *,
    isolated_worktree: Path | str,
    forbidden_roots: Sequence[Path | str] = (),
    protected_path_patterns: Sequence[str] = DEFAULT_PROTECTED_PATH_PATTERNS,
    declared_protected_paths: Sequence[str] = (),
) -> tuple[str, str]:
    """Antigravity Stage 3 `mode='default'` pre-write path/junction/realpath guard.

    Returns `(action, reason)` where `action` in `('allow', 'deny', 'prompt_human')`:
    - Hard-denies file-write requests with missing/ambiguous targets, symlink/junction escapes outside
      `isolated_worktree`, or targets inside `.git`, Nice DB dir, or presets dir.
    - Routes protected-path edits or non-file-edit tools (`command_execution`, etc.) to `prompt_human`.
    - Auto-allows ordinary worktree file edits strictly inside `isolated_worktree`.
    """
    wt_real = Path(os.path.realpath(str(isolated_worktree)))
    is_file_op = (req.category in _ACP_FILE_WRITE_METHODS) or (
        "write" in req.native_method.lower() or "edit" in req.native_method.lower() or "file" in req.category.lower()
    )
    if req.category in ("command_execution", "network", "mcp", "elevated_permission"):
        is_file_op = False

    if not is_file_op:
        return "prompt_human", "Non-file-write request requires explicit human approval in Stage 3 mode='default'."

    if not req.target_paths:
        return "deny", "Hard-denied: Antigravity Stage 3 file write request omitted `target_paths`."

    forbidden: list[Path] = [Path(os.path.realpath(str(wt_real / ".git")))]
    try:
        common_git = resolve_git_common_dir(wt_real)
        forbidden.append(Path(os.path.realpath(str(common_git))))
    except Exception:
        pass
    for root in forbidden_roots:
        if root:
            forbidden.append(Path(os.path.realpath(str(root))))

    # Model-declared protected paths MUST NOT waive pre-write human confirmation.
    _ = declared_protected_paths
    protected_hits: list[str] = []
    for raw_t in req.target_paths:
        resolved, err = _resolve_strict_no_escape(raw_t, wt_real)
        if err is not None or resolved is None:
            return "deny", f"Hard-denied: {err}"
        for froot in forbidden:
            try:
                resolved.relative_to(froot)
                return "deny", f"Hard-denied: target `{resolved}` touches forbidden root `{froot}`."
            except ValueError:
                pass
        rel_posix = resolved.relative_to(wt_real).as_posix()
        pat = _matches_protected_pattern(rel_posix, protected_path_patterns)
        if pat is not None:
            protected_hits.append(f"{rel_posix} ({pat})")

    if protected_hits:
        return (
            "prompt_human",
            f"Protected path edit requires human confirmation: {', '.join(protected_hits)}",
        )

    return "allow", "Verified file write strictly inside isolated worktree."


class ApprovalBroker:
    """Centralized, fail-closed approval coordinator with serialization, read-only guard, timeout, and SQLite audit."""

    def __init__(
        self,
        *,
        store: NiceStore | None = None,
        prompt_callback: ApprovalPromptCallback | None = None,
        timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        authorized_workspace: Path | None = None,
        deny_out_of_workspace_automatically: bool = True,
        io_lock: threading.RLock | None = None,
    ) -> None:
        self._store = store
        self._prompt_callback = prompt_callback or default_deny_prompt
        self._timeout_s = timeout_s
        self._authorized_workspace = authorized_workspace
        self._deny_out_of_workspace_automatically = deny_out_of_workspace_automatically
        self._prompt_lock = asyncio.Lock()
        self._active_tasks: dict[str, asyncio.Task[AdapterApprovalDecision]] = {}
        self.io_lock = io_lock or threading.RLock()
        self._pending_mission_futures: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future[AdapterApprovalDecision]]] = {}
        self._pending_mission_ids: dict[str, str] = {}

    def cancel_all_pending(self) -> None:
        with self.io_lock:
            for apr_id, (loop, fut) in list(self._pending_mission_futures.items()):
                if not fut.done():
                    loop.call_soon_threadsafe(fut.cancel)
        for task in list(self._active_tasks.values()):
            if not task.done():
                task.cancel()

    def cancel_mission_pending(self, mission_id: str) -> None:
        """Cancel only in-flight approval waits scoped to `mission_id`."""
        target_ids: list[str] = []
        with self.io_lock:
            for apr_id, mid in list(self._pending_mission_ids.items()):
                if mid != mission_id:
                    continue
                target_ids.append(apr_id)
                entry = self._pending_mission_futures.get(apr_id)
                if entry is not None:
                    loop, fut = entry
                    if not fut.done():
                        loop.call_soon_threadsafe(fut.cancel)
        for apr_id in target_ids:
            task = self._active_tasks.get(apr_id)
            if task is not None and not task.done():
                task.cancel()

    def submit_mission_decision(
        self,
        approval_id: str,
        *,
        approved: bool,
        decided_by: str = "human",
        comment: str = "",
        cancel_turn: bool = False,
    ) -> bool:
        """Resolve an active in-flight mission approval future from Worker IPC."""
        with self.io_lock:
            entry = self._pending_mission_futures.get(approval_id)
            if entry is None:
                return False
            loop, fut = entry
            if fut.done():
                return False
            decision = AdapterApprovalDecision(
                approved=bool(approved),
                reason=comment or ("Approved by human" if approved else "Denied by human"),
                cancel_turn=bool(cancel_turn),
                decided_by=decided_by,
            )
            loop.call_soon_threadsafe(lambda: fut.set_result(decision) if not fut.done() else None)
            return True

    async def handle_request(
        self,
        *,
        task_id: str,
        run_id: str | None,
        req: AdapterApprovalRequest,
        authorized_workspace: Path | None = None,
        timeout_s: float | None = None,
        read_only_enforce: bool = False,
    ) -> AdapterApprovalDecision:
        workspace = authorized_workspace or self._authorized_workspace
        risk = assess_approval_risk(req, authorized_workspace=workspace)
        effective_timeout = self._timeout_s if timeout_s is None else timeout_s

        try:
            approval_type = ApprovalType(req.category)
        except ValueError:
            approval_type = ApprovalType.OTHER

        record = ApprovalRecord(
            id=f"apr_{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            run_id=run_id,
            approval_type=approval_type,
            risk_level=risk.level,
            summary=req.summary,
            request_payload={
                "provider": req.provider.value,
                "model_profile": req.model_profile.value,
                "native_method": req.native_method,
                "command": req.command,
                "cwd": req.cwd,
                "target_paths": req.target_paths,
                "granted_scope": req.granted_scope,
                "risk_reasons": list(risk.reasons),
                "out_of_workspace": risk.out_of_workspace,
                "read_only_enforce": read_only_enforce,
            },
            status=ApprovalStatus.PENDING,
        )
        if self._store is not None:
            await asyncio.to_thread(self._store.create_approval, record)

        # Hard read-only enforcement (P0-6): never prompt human for mutating/command approvals in READ_ONLY mode.
        if read_only_enforce:
            decision = AdapterApprovalDecision(
                approved=False,
                reason="Denied automatically: session is enforced READ_ONLY.",
                decided_by="readonly_policy_guard",
            )
            if self._store is not None:
                await asyncio.to_thread(
                    self._store.resolve_approval,
                    record.id,
                    status=ApprovalStatus.DENIED,
                    decided_by=decision.decided_by,
                    comment=decision.reason,
                )
            return decision

        if risk.out_of_workspace and self._deny_out_of_workspace_automatically:
            decision = AdapterApprovalDecision(
                approved=False,
                reason="Denied automatically: requested path, cwd, or grantRoot escapes authorized workspace.",
                decided_by="workspace_boundary_guard",
            )
            if self._store is not None:
                await asyncio.to_thread(
                    self._store.resolve_approval,
                    record.id,
                    status=ApprovalStatus.DENIED,
                    decided_by=decision.decided_by,
                    comment=decision.reason,
                )
            return decision

        # Serialize interactive prompts so concurrent approval requests never collide on terminal stdin.
        async with self._prompt_lock:
            prompt_task = asyncio.create_task(self._prompt_callback(record, req, risk))
            self._active_tasks[record.id] = prompt_task
            try:
                decision = await asyncio.wait_for(prompt_task, timeout=effective_timeout)
                final_status = ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.DENIED
                if self._store is not None:
                    await asyncio.to_thread(
                        self._store.resolve_approval,
                        record.id,
                        status=final_status,
                        decided_by=decision.decided_by,
                        comment=decision.reason,
                    )
                return decision
            except asyncio.TimeoutError:
                prompt_task.cancel()
                try:
                    await prompt_task
                except (asyncio.CancelledError, Exception):
                    pass
                if self._store is not None:
                    await asyncio.to_thread(
                        self._store.resolve_approval,
                        record.id,
                        status=ApprovalStatus.TIMEOUT,
                        decided_by="timeout_guard",
                        comment=f"Timed out after {effective_timeout}s (fail-closed deny).",
                    )
                return AdapterApprovalDecision(
                    approved=False,
                    reason=f"Approval timed out after {effective_timeout}s (fail-closed).",
                    decided_by="timeout_guard",
                )
            except asyncio.CancelledError:
                prompt_task.cancel()
                try:
                    await prompt_task
                except (asyncio.CancelledError, Exception):
                    pass
                if self._store is not None:
                    await asyncio.to_thread(
                        self._store.resolve_approval,
                        record.id,
                        status=ApprovalStatus.CANCELLED,
                        decided_by="cancellation_guard",
                        comment="Approval cancelled while turn was aborted.",
                    )
                raise
            finally:
                self._active_tasks.pop(record.id, None)

    async def handle_mission_request(
        self,
        *,
        mission_id: str,
        mission_generation: int,
        task_id: str,
        run_id: str | None,
        req: AdapterApprovalRequest,
        authorized_workspace: Path | None = None,
        timeout_s: float | None = None,
        read_only_enforce: bool = False,
        acp_stage3_guard: bool = False,
        auto_allow_worktree_commands: bool = False,
        forbidden_roots: Sequence[Path | str] = (),
        declared_protected_paths: Sequence[str] = (),
        on_approval_created: Callable[[ApprovalRecord], Awaitable[None]] | None = None,
        is_cancelled_fn: Callable[[], bool] | None = None,
        defer_dispatch_commit: bool = False,
        extra_payload: dict[str, Any] | None = None,
        project_policy_id: str | None = None,
        project_policy_version_sha256: str | None = None,
        repo_common_dir_sha256: str | None = None,
        target_branch: str | None = None,
    ) -> AdapterApprovalDecision:
        """Mission-aware serialized approval with `approved_decided -> reply_dispatched` under `io_lock`."""
        workspace = authorized_workspace or self._authorized_workspace
        risk = assess_approval_risk(req, authorized_workspace=workspace)
        effective_timeout = self._timeout_s if timeout_s is None else timeout_s
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(effective_timeout))
        wire_deadline = SERVER_REQUEST_DEADLINE.get()
        if wire_deadline is not None:
            deadline = min(deadline, wire_deadline)
        deadline_at = (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, deadline - loop.time()))).isoformat()

        try:
            approval_type = ApprovalType(req.category)
        except ValueError:
            approval_type = ApprovalType.OTHER

        payload_dict = {
            "provider": req.provider.value,
            "model_profile": req.model_profile.value,
            "native_method": req.native_method,
            "command": req.command,
            "cwd": req.cwd,
            "target_paths": list(req.target_paths),
            "granted_scope": req.granted_scope,
            "risk_reasons": list(risk.reasons),
            "out_of_workspace": risk.out_of_workspace,
            "read_only_enforce": read_only_enforce,
            "mission_id": mission_id,
            "mission_generation": mission_generation,
        }
        if extra_payload:
            for k, v in extra_payload.items():
                if v is not None:
                    payload_dict[k] = v
        node_bind = str(payload_dict.get("node_id") or "")
        model_bind = str(payload_dict.get("native_model") or "")
        extra_bind = f"|{node_bind}|{model_bind}" if (node_bind or model_bind) else ""
        op_sha = hashlib.sha256(
            f"{mission_id}|{mission_generation}|{req.category}|{req.summary}|{req.command or ''}|{','.join(req.target_paths)}{extra_bind}".encode("utf-8")
        ).hexdigest()

        record = ApprovalRecord(
            id=f"apr_{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            run_id=run_id,
            approval_type=approval_type,
            risk_level=risk.level,
            summary=req.summary,
            request_payload=payload_dict,
            status=ApprovalStatus.PENDING,
            mission_id=mission_id,
            mission_generation=mission_generation,
            operation_summary_sha256=op_sha,
            deadline_at=deadline_at,
            dispatch_state="pending",
        )

        def _close_unanswered(status: ApprovalStatus, *, cancel_turn: bool = False) -> AdapterApprovalDecision:
            timed_out = status == ApprovalStatus.TIMEOUT
            reason = "Approval deadline elapsed without a valid decision." if timed_out else "Approval request cancelled."
            if self._store is not None:
                self._store.close_unanswered_mission_approval(
                    record.id, mission_id=mission_id, mission_generation=mission_generation,
                    expected_summary_sha256=op_sha, status=status, reason=reason,
                )
            return AdapterApprovalDecision(
                approved=False, reason=reason, cancel_turn=cancel_turn or not timed_out,
                decided_by="timeout_guard" if timed_out else "cancellation_guard",
            )

        def _commit_under_io_lock(
            status: ApprovalStatus,
            *,
            decided_by: str,
            comment: str,
            want_allow: bool,
            require_policy_id: str | None = None,
            require_policy_version_sha256: str | None = None,
        ) -> AdapterApprovalDecision:
            with self.io_lock:
                if is_cancelled_fn is not None and is_cancelled_fn():
                    if self._store is not None:
                        self._store.revoke_pending_mission_approvals(
                            mission_id, "MISSION_CANCELLED", expected_generation=mission_generation,
                        )
                    return AdapterApprovalDecision(
                        approved=False,
                        reason="Denied: mission cancelled before approval reply dispatch.",
                        cancel_turn=True,
                        decided_by="cancellation_guard",
                    )
                if self._store is not None:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    if now_iso > deadline_at:
                        return _close_unanswered(ApprovalStatus.TIMEOUT, cancel_turn=want_allow)
                    resolved_rec = self._store.resolve_mission_approval_atomic(
                        record.id,
                        mission_id=mission_id,
                        mission_generation=mission_generation,
                        expected_summary_sha256=op_sha,
                        approved=want_allow,
                        decided_by=decided_by,
                        comment=comment,
                        require_policy_id=require_policy_id,
                        require_policy_version_sha256=require_policy_version_sha256,
                    )
                    if resolved_rec is None:
                        if datetime.now(timezone.utc).isoformat() > deadline_at:
                            return _close_unanswered(ApprovalStatus.TIMEOUT, cancel_turn=want_allow)
                        return AdapterApprovalDecision(
                            approved=False,
                            reason="Approval state invalidated, superseded, policy revoked, or already resolved.",
                            cancel_turn=True,
                            decided_by="state_guard",
                        )
                    on_dispatch_commit: Callable[[], bool] | None = None
                    if want_allow:
                        if defer_dispatch_commit or require_policy_id is not None:
                            def _finalize_dispatch_under_io_lock() -> bool:
                                with self.io_lock:
                                    if is_cancelled_fn is not None and is_cancelled_fn():
                                        self._store.revoke_pending_mission_approvals(
                                            mission_id, "MISSION_CANCELLED", expected_generation=mission_generation,
                                        )
                                        return False

                                    def _refuse(reason: str) -> bool:
                                        self._store.revoke_undispatched_approval(
                                            record.id,
                                            mission_id=mission_id,
                                            mission_generation=mission_generation,
                                            reason=reason,
                                        )
                                        return False

                                    if require_policy_id is not None:
                                        if workspace is None:
                                            return _refuse("POLICY_WORKSPACE_MISSING_BEFORE_DISPATCH")
                                        live_pol = self._store.get_project_policy(require_policy_id)
                                        ok_pol, pol_error = is_policy_currently_valid(
                                            live_pol,
                                            expected_repo_common_dir_sha256=repo_common_dir_sha256,
                                            expected_policy_version_sha256=require_policy_version_sha256,
                                            expected_target_branch=target_branch,
                                        )
                                        if not ok_pol or live_pol is None:
                                            return _refuse(pol_error)
                                        pol_act, _ = evaluate_policy_approval_request(
                                            req,
                                            worktree_root=workspace,
                                            policy=live_pol,
                                            forbidden_roots=forbidden_roots,
                                        )
                                        if pol_act != "allow":
                                            return _refuse("POLICY_PATH_RECHECK_REFUSED")
                                    # Authorization is committed here under the adapter's send lock.
                                    # The DB transaction rechecks both the deadline and policy validity.
                                    return self._store.mark_approval_reply_dispatched(
                                        record.id,
                                        mission_id=mission_id,
                                        mission_generation=mission_generation,
                                        expected_summary_sha256=op_sha,
                                        require_policy_id=require_policy_id,
                                        require_policy_version_sha256=require_policy_version_sha256,
                                    )

                            on_dispatch_commit = _finalize_dispatch_under_io_lock
                        else:
                            dispatched = self._store.mark_approval_reply_dispatched(
                                record.id,
                                mission_id=mission_id,
                                mission_generation=mission_generation,
                                expected_summary_sha256=op_sha,
                            )
                            if not dispatched:
                                return AdapterApprovalDecision(
                                    approved=False,
                                    reason="Approval reply dispatch gate failed (policy or mission state changed).",
                                    cancel_turn=True,
                                    decided_by="dispatch_guard",
                                )
                    return AdapterApprovalDecision(
                        approved=want_allow,
                        reason=comment,
                        cancel_turn=(status == ApprovalStatus.CANCELLED),
                        decided_by=decided_by,
                        on_dispatch_commit=on_dispatch_commit,
                    )
                return AdapterApprovalDecision(
                    approved=want_allow,
                    reason=comment,
                    cancel_turn=(status == ApprovalStatus.CANCELLED),
                    decided_by=decided_by,
                )

        async def _prompt() -> AdapterApprovalDecision:
            ext_fut: asyncio.Future[AdapterApprovalDecision] = loop.create_future()
            with self.io_lock:
                self._pending_mission_futures[record.id] = (loop, ext_fut)
                self._pending_mission_ids[record.id] = mission_id
            try:
                if on_approval_created is not None:
                    await on_approval_created(record)
                if self._prompt_callback is default_deny_prompt:
                    return await ext_fut
                return await self._prompt_callback(record, req, risk)
            finally:
                with self.io_lock:
                    self._pending_mission_futures.pop(record.id, None)
                    self._pending_mission_ids.pop(record.id, None)

        async def _handle_registered() -> AdapterApprovalDecision:
            if read_only_enforce:
                return await asyncio.to_thread(
                    _commit_under_io_lock,
                    ApprovalStatus.DENIED,
                    decided_by="readonly_policy_guard",
                    comment="Denied automatically: stage is enforced READ_ONLY.",
                    want_allow=False,
                )

            # Hard workspace/scope boundary denial MUST precede any auto-allow policy (including ACP Stage 3 guard).
            if risk.out_of_workspace and self._deny_out_of_workspace_automatically:
                return await asyncio.to_thread(
                    _commit_under_io_lock,
                    ApprovalStatus.DENIED,
                    decided_by="workspace_boundary_guard",
                    comment="Denied automatically: requested path, cwd, or grantRoot escapes authorized workspace.",
                    want_allow=False,
                )

            # Phase 4E.2 Consumption Point A:
            # Strict precedence: read_only_enforce -> out_of_workspace -> hard path/forbidden deny & protected-path
            # human escalation -> signed project policy auto-allow (re-verified atomically before dispatch) -> human prompt.
            has_bound_policy = bool(project_policy_id and project_policy_version_sha256)
            if acp_stage3_guard and workspace is not None:
                action, guard_reason = evaluate_acp_stage3_write_permission(
                    req,
                    isolated_worktree=workspace,
                    forbidden_roots=forbidden_roots,
                    declared_protected_paths=declared_protected_paths,
                )
                if action == "deny":
                    return await asyncio.to_thread(
                        _commit_under_io_lock,
                        ApprovalStatus.DENIED,
                        decided_by="acp_stage3_path_guard",
                        comment=guard_reason,
                        want_allow=False,
                    )
                if action == "allow" and not has_bound_policy:
                    return await asyncio.to_thread(
                        _commit_under_io_lock,
                        ApprovalStatus.APPROVED,
                        decided_by="acp_stage3_path_guard",
                        comment=guard_reason,
                        want_allow=True,
                    )

            if has_bound_policy and self._store is not None and workspace is not None:
                assert project_policy_id is not None and project_policy_version_sha256 is not None
                live_policy = await asyncio.to_thread(self._store.get_project_policy, project_policy_id)
                pol_valid, _ = is_policy_currently_valid(
                    live_policy,
                    expected_repo_common_dir_sha256=repo_common_dir_sha256,
                    expected_policy_version_sha256=project_policy_version_sha256,
                    expected_target_branch=target_branch,
                )
                if pol_valid and live_policy is not None:
                    pol_action, pol_reason = evaluate_policy_approval_request(
                        req,
                        worktree_root=workspace,
                        policy=live_policy,
                        forbidden_roots=forbidden_roots,
                    )
                    if pol_action == "deny":
                        return await asyncio.to_thread(
                            _commit_under_io_lock,
                            ApprovalStatus.DENIED,
                            decided_by=f"project_policy_deny:{project_policy_id}",
                            comment=pol_reason,
                            want_allow=False,
                        )
                    if pol_action == "allow":
                        pol_dec = await asyncio.to_thread(
                            _commit_under_io_lock,
                            ApprovalStatus.APPROVED,
                            decided_by=f"project_policy:{project_policy_id}",
                            comment=pol_reason,
                            want_allow=True,
                            require_policy_id=project_policy_id,
                            require_policy_version_sha256=project_policy_version_sha256,
                        )
                        if pol_dec.approved:
                            return pol_dec
                        # If atomic resolve rolled back because policy was revoked/expired concurrently while the
                        # approval record is still pending, degrade gracefully to human confirmation instead of
                        # returning a stale auto-allow!
                        still_pending = any(
                            a.id == record.id and a.status == ApprovalStatus.PENDING
                            for a in await asyncio.to_thread(self._store.list_mission_approvals, mission_id, pending_only=True)
                        )
                        if not still_pending:
                            return pol_dec

            if (
                auto_allow_worktree_commands
                and not has_bound_policy
                and workspace is not None
                and req.category == "command_execution"
                and risk.level not in ("high", "critical")
                and not risk.out_of_workspace
                and not risk.reasons
            ):
                wt_real = Path(os.path.realpath(str(workspace)))
                forbidden_cmd_roots: list[Path] = [Path(os.path.realpath(str(wt_real / ".git")))]
                try:
                    forbidden_cmd_roots.append(Path(os.path.realpath(str(resolve_git_common_dir(wt_real)))))
                except Exception:
                    pass
                for root in forbidden_roots:
                    if root:
                        forbidden_cmd_roots.append(Path(os.path.realpath(str(root))))
                cmd_paths_safe = True
                for raw_t in req.target_paths:
                    resolved_t, err_t = _resolve_strict_no_escape(raw_t, wt_real)
                    if err_t is not None or resolved_t is None:
                        cmd_paths_safe = False
                        break
                    if any(is_path_within(resolved_t, froot) for froot in forbidden_cmd_roots):
                        cmd_paths_safe = False
                        break
                    rel_posix = resolved_t.relative_to(wt_real).as_posix()
                    if _matches_protected_pattern(rel_posix, DEFAULT_PROTECTED_PATH_PATTERNS) is not None:
                        cmd_paths_safe = False
                        break
                if cmd_paths_safe:
                    return await asyncio.to_thread(
                        _commit_under_io_lock,
                        ApprovalStatus.APPROVED,
                        decided_by="worktree_command_guard",
                        comment="Auto-approved non-high-risk command inside isolated worktree.",
                        want_allow=True,
                    )

            # The same time budget covers queueing, notification and the prompt.
            async with asyncio.timeout_at(deadline) as timer:
                async with self._prompt_lock:
                    prompt_task = asyncio.create_task(_prompt())
                    self._active_tasks[record.id] = prompt_task
                    try:
                        decision = await prompt_task
                    finally:
                        self._active_tasks.pop(record.id, None)
                    if timer.expired() or loop.time() >= deadline:
                        return await asyncio.to_thread(_close_unanswered, ApprovalStatus.TIMEOUT)
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError()
                    timer.reschedule(None)
                    return await asyncio.to_thread(
                        _commit_under_io_lock, ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.DENIED,
                        decided_by=decision.decided_by, comment=decision.reason, want_allow=decision.approved,
                    )

        # SQLite calls in worker threads do not stop when their awaiting coroutine is cancelled.
        # Wait for creation before closing; keep the cleanup ordered against decision/dispatch.
        insert = (asyncio.create_task(asyncio.to_thread(self._store.create_approval, record))
                  if self._store is not None else None)
        try:
            if insert is not None:
                await asyncio.shield(insert)
            return await _handle_registered()
        except asyncio.TimeoutError:
            return await asyncio.to_thread(_close_unanswered, ApprovalStatus.TIMEOUT)
        except asyncio.CancelledError:
            if insert is not None:
                await insert
            status = ApprovalStatus.TIMEOUT if loop.time() >= deadline else ApprovalStatus.CANCELLED

            def retire() -> None:
                with self.io_lock:
                    _close_unanswered(status)
                    if self._store is not None:
                        # Cancellation can race a provisional decision in to_thread; never retract a sent reply.
                        self._store.revoke_undispatched_approval(
                            record.id, mission_id=mission_id, mission_generation=mission_generation,
                            reason=f"APPROVAL_{status.value.upper()}_BEFORE_REPLY",
                        )
            await asyncio.to_thread(retire)
            raise
