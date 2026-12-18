"""OpenAI Codex native adapter over `codex app-server --stdio` (JSON-RPC 2.0).

Re-review hardened guarantees:
- P0-5: Full fail-closed validation on `thread/start` and `thread/resume` responses requiring ALL THREE
  fields (`model`, parseable `sandbox`/`sandboxPolicy`, and exact string `approvalPolicy`) to be present
  and match requested locks; synchronous priority hook aborts immediately on `model/rerouted` or
  `thread/settings/updated` policy drift.
- P0-1: Real-time side-effect persistence + synchronous priority tracking.
- P0-6: Hard `READ_ONLY` denial before replying to any approval request.
- P1-2: `turn/start` itself is covered by timeout/cancellation abort + dirty-process teardown;
  strict `turnId` enforcement on turn-scoped notifications & approvals.
- P1-3: Serialized `_lifecycle_lock` around `start()`/`close()`.
- P1-4: Full nested `permissions` extraction (`fileSystem.read`/`write`/`entries`, `network`) AND
  protocol-compliant `PermissionsRequestApprovalResponse` (`{"permissions": ..., "scope": "turn"}`).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable, Sequence
import uuid

_VALID_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")

from nice.adapters.base import (
    AdapterApprovalDecision,
    AdapterApprovalRequest,
    DeferredApprovalReply,
    AdapterEvent,
    ApprovalCallback,
    EventCallback,
    HealthReport,
    ModelPolicyViolationError,
    ProtocolEvidenceMissingError,
    SessionHandle,
    SideEffectCallback,
    SyncSideEffectCallback,
    TransportClosedError,
    TurnResult,
    classify_provider_error,
    enforce_live_model_spawn_guard,
    normalize_error_code_tag,
)
from nice.adapters.jsonrpc import JsonRpcStdioTransport
from nice.config import (
    APPROVED_PROFILES,
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_RPC_TIMEOUT_S,
    DEFAULT_TURN_TIMEOUT_S,
    ModelProfileName,
    PermissionMode,
    Provider,
)
from nice.core.models import (
    ActiveExecutionBinding,
    NormalizedUsage,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    StagePolicySpec,
    utc_now_iso,
)
from nice.core.scrubbing import scrub_secret_text
from nice.core.workspace import is_path_within
from nice.runtime.process import get_process_create_time_ns, resolve_codex_executable

RateLimitsCallback = Callable[[list[ProviderQuotaSnapshotRecord]], Any]

_SENSITIVE_QUOTA_KEYS = frozenset({"email", "token", "accesstoken", "refreshtoken", "apikey", "authorization"})


def _safe_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and val >= 0 and val.is_integer():
        return int(val)
    return None


def _sanitize_quota_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in _SENSITIVE_QUOTA_KEYS:
                out[k] = "<REDACTED>"
            else:
                out[k] = _sanitize_quota_obj(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_quota_obj(item) for item in obj]
    if isinstance(obj, str):
        return scrub_secret_text(obj)
    return obj


def _parse_codex_rate_limit_snapshot(
    raw_snap: dict[str, Any],
    *,
    account_id: str = "",
    ordinary_usage_allowed: bool | None = None,
    prev: ProviderQuotaSnapshotRecord | None = None,
    fallback_limit_id: str = "codex",
) -> ProviderQuotaSnapshotRecord:
    """Parse a Codex RateLimitSnapshot, preserving non-null fields from `prev` on sparse updates."""
    limit_id = str(raw_snap.get("limitId") or (prev.limit_id if prev else "") or fallback_limit_id).strip()
    eff_account_id = scrub_secret_text(account_id.strip()) if account_id.strip() else (prev.account_id if prev else "")
    raw_plan = raw_snap.get("planType")
    plan_type = str(raw_plan).strip() if isinstance(raw_plan, str) and raw_plan.strip() else (prev.plan_type if prev else "")

    def _merge_window(
        raw_win: Any,
        prev_pct: int | None,
        prev_mins: int | None,
        prev_resets: int | None,
    ) -> tuple[int | None, int | None, int | None]:
        if not isinstance(raw_win, dict):
            return prev_pct, prev_mins, prev_resets
        pct = _safe_nonneg_int(raw_win.get("usedPercent"))
        mins = _safe_nonneg_int(raw_win.get("windowDurationMins"))
        resets = _safe_nonneg_int(raw_win.get("resetsAt"))
        return (
            pct if pct is not None else prev_pct,
            mins if mins is not None else prev_mins,
            resets if resets is not None else prev_resets,
        )

    p_pct, p_mins, p_resets = _merge_window(
        raw_snap.get("primary"),
        prev.primary_used_percent if prev else None,
        prev.primary_window_mins if prev else None,
        prev.primary_resets_at if prev else None,
    )
    s_pct, s_mins, s_resets = _merge_window(
        raw_snap.get("secondary"),
        prev.secondary_used_percent if prev else None,
        prev.secondary_window_mins if prev else None,
        prev.secondary_resets_at if prev else None,
    )

    eff_ordinary = ordinary_usage_allowed
    if eff_ordinary is None and isinstance(raw_snap.get("ordinaryUsageAllowed"), bool):
        eff_ordinary = raw_snap["ordinaryUsageAllowed"]
    if eff_ordinary is None and prev is not None:
        eff_ordinary = prev.ordinary_usage_allowed

    raw_reached = raw_snap.get("rateLimitReachedType")
    if isinstance(raw_reached, str) and raw_reached.strip():
        reached_type = raw_reached.strip()
    elif prev is not None and raw_reached is None:
        reached_type = prev.rate_limit_reached_type
    else:
        reached_type = ""

    has_observed = any(v is not None for v in (p_pct, s_pct, eff_ordinary))
    observation = ObservationKind.OBSERVED.value if has_observed else ObservationKind.UNKNOWN.value
    sanitized_json = json.dumps(_sanitize_quota_obj(raw_snap), separators=(",", ":"), ensure_ascii=False)

    return ProviderQuotaSnapshotRecord(
        id=f"qs_{uuid.uuid4().hex[:16]}",
        provider=Provider.CODEX.value,
        account_id=eff_account_id,
        limit_id=limit_id,
        plan_type=plan_type,
        primary_used_percent=p_pct,
        primary_window_mins=p_mins,
        primary_resets_at=p_resets,
        secondary_used_percent=s_pct,
        secondary_window_mins=s_mins,
        secondary_resets_at=s_resets,
        ordinary_usage_allowed=eff_ordinary,
        rate_limit_reached_type=reached_type,
        cooldown_until_epoch_s=prev.cooldown_until_epoch_s if prev else None,
        observation=observation,
        raw_sanitized_json=sanitized_json,
        observed_at=utc_now_iso(),
    )


def _normalize_codex_turn_usage(params: dict[str, Any]) -> NormalizedUsage:
    """Extract single-turn Codex usage strictly from `tokenUsage.last` (never cumulative `total`)."""
    token_usage = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
    last_blk = token_usage.get("last") if isinstance(token_usage.get("last"), dict) else None
    ctx_win = _safe_nonneg_int(token_usage.get("modelContextWindow"))

    if not last_blk:
        return NormalizedUsage(
            observation=ObservationKind.UNKNOWN,
            context_window=ctx_win,
        )

    inp = _safe_nonneg_int(last_blk.get("inputTokens"))
    cached_in = _safe_nonneg_int(last_blk.get("cachedInputTokens"))
    cache_wr = _safe_nonneg_int(last_blk.get("cacheWriteInputTokens"))
    out = _safe_nonneg_int(last_blk.get("outputTokens"))
    reas = _safe_nonneg_int(last_blk.get("reasoningOutputTokens"))
    total = _safe_nonneg_int(last_blk.get("totalTokens"))
    has_any = any(v is not None for v in (inp, cached_in, cache_wr, out, reas, total))
    return NormalizedUsage(
        observation=ObservationKind.OBSERVED if has_any else ObservationKind.UNKNOWN,
        input_tokens=inp,
        cached_input_tokens=cached_in,
        cache_write_tokens=cache_wr,
        output_tokens=out,
        reasoning_tokens=reas,
        total_tokens=total,
        context_window=ctx_win,
    )

_APPROVAL_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "execCommandApproval",
        "applyPatchApproval",
        "item/tool/requestUserInput",
    }
)

_TURN_SCOPED_METHODS = frozenset(
    {
        "item/agentMessage/delta",
        "item/started",
        "item/completed",
        "item/commandExecution/outputDelta",
        "turn/completed",
    }
)

# P0-3: Only genuine tool execution items may emit `tool_started` / `tool_completed` (never `agentMessage` or `reasoning`).
_CODEX_TOOL_ITEM_TYPES = frozenset({"commandExecution", "fileChange", "mcpToolCall", "toolCall"})
_MAX_CAPTURE_CMD_OUTPUT_CHARS = 2_000_000


def _normalize_codex_command(item: dict[str, Any]) -> str:
    raw = item.get("command")
    if raw is None:
        raw = item.get("cmd")
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (list, tuple)):
        return " ".join(str(x) for x in raw if x is not None).strip()
    return ""


def _extract_nested_permissions_paths(permissions: Any, paths: list[str], granted_scope: list[str]) -> None:
    """Parse Codex 0.173.0 `RequestPermissionProfile` including `path`, `glob_pattern`, `special`, and `network` (P1-4)."""
    if not isinstance(permissions, dict):
        return

    def _add(target: list[str], val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in target:
            target.append(val.strip())

    fs = permissions.get("fileSystem")
    if isinstance(fs, dict):
        for k in ("read", "write"):
            vals = fs.get(k)
            if isinstance(vals, list):
                for item in vals:
                    _add(paths, item)
                    _add(granted_scope, item)
        entries = fs.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    _add(granted_scope, "special:malformed_entry")
                    continue
                if entry.get("access") == "deny":
                    continue
                p_obj = entry.get("path")
                if isinstance(p_obj, str):
                    _add(paths, p_obj)
                    _add(granted_scope, p_obj)
                elif isinstance(p_obj, dict):
                    ptype = p_obj.get("type")
                    if ptype == "path":
                        _add(paths, p_obj.get("path"))
                        _add(granted_scope, p_obj.get("path"))
                    elif ptype == "glob_pattern":
                        pat = p_obj.get("pattern")
                        _add(granted_scope, f"glob:{pat if isinstance(pat, str) else ''}")
                    elif ptype == "special":
                        val = p_obj.get("value")
                        if isinstance(val, dict):
                            kind = str(val.get("kind") or "unknown")
                            detail = val.get("path") or val.get("subpath") or ""
                            _add(granted_scope, f"special:{kind}:{detail}" if detail else f"special:{kind}")
                        else:
                            _add(granted_scope, "special:unknown")
                    else:
                        # Fail-closed on unknown or missing FileSystemPath discriminator
                        _add(granted_scope, f"special:unknown_type:{ptype}")
                else:
                    _add(granted_scope, "special:malformed_path")

    net = permissions.get("network")
    if isinstance(net, dict) and net.get("enabled") is True:
        _add(granted_scope, "network:enabled")


def _complete_codex_changes(value: Any) -> tuple[str, ...] | None:
    """Only typed single-path operations attest to complete effects; moves and textual patches require a human."""
    if not isinstance(value, list) or not value:
        return None
    paths = []
    for change in value:
        if not isinstance(change, dict) or set(change) - {"path", "kind", "diff"}:
            return None
        path, kind = change.get("path"), change.get("kind")
        if not isinstance(path, str) or not path or path != path.strip() or not isinstance(kind, dict):
            return None
        if kind.get("type") not in ("add", "delete", "update") or set(kind) - {"type", "movePath"} or kind.get("movePath") is not None:
            return None
        diff = change.get("diff", "")
        if not isinstance(diff, str) or any(s.startswith(("*** ", "diff --", "rename ", "copy ", "+++ ", "--- ")) for s in diff.splitlines()):
            return None
        paths.append(path)
    return tuple(dict.fromkeys(paths))


def _codex_file_authority(params: dict[str, Any], item_id: str, item_evidence: dict) -> tuple[str, ...] | None:
    if set(params) - {"threadId", "turnId", "itemId", "item_id", "reason", "cwd", "changes", "grantRoot"}:
        return None
    if "changes" not in params:
        return item_evidence.get(item_id)
    direct = _complete_codex_changes(params["changes"])
    return direct if item_id not in item_evidence or direct == item_evidence[item_id] else None


def _collect_paths(params: dict[str, Any]) -> tuple[list[str], list[str]]:
    paths: list[str] = []
    granted_scope: list[str] = []

    def _add(target_list: list[str], val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in target_list:
            target_list.append(val.strip())

    for key in ("paths", "files", "filePaths"):
        val = params.get(key)
        if isinstance(val, list):
            for entry in val:
                _add(paths, entry)

    _add(paths, params.get("path"))
    _add(paths, params.get("filePath"))

    for key in ("changes", "fileChanges", "file_changes"):
        changes = params.get(key)
        if isinstance(changes, dict):
            for k, change in changes.items():
                _add(paths, k)
                if isinstance(change, dict):
                    for dest in ("movePath", "move_path", "newPath", "new_path"):
                        _add(paths, change.get(dest))
        elif isinstance(changes, list):
            for ch in changes:
                if isinstance(ch, dict):
                    _add(paths, ch.get("path") or ch.get("filePath") or ch.get("file"))
                    for shape in (ch, ch.get("kind")):
                        if isinstance(shape, dict):
                            for dest in ("movePath", "move_path", "newPath", "new_path"):
                                _add(paths, shape.get(dest))
                elif isinstance(ch, str):
                    _add(paths, ch)

    nested_item = params.get("item")
    if isinstance(nested_item, dict):
        item_paths, item_scope = _collect_paths(nested_item)
        for p in item_paths:
            _add(paths, p)
        for s in item_scope:
            _add(granted_scope, s)

    patch_txt = params.get("patch") or params.get("diff")
    if isinstance(patch_txt, str) and patch_txt:
        for line in patch_txt.splitlines():
            for prefix in ("*** Update File: ", "*** Add File: ", "*** Delete File: ", "*** Move to: ", "rename from ", "rename to ", "copy from ", "copy to ", "+++ b/", "--- a/"):
                if line.startswith(prefix):
                    cand_p = line[len(prefix):].strip()
                    if cand_p and cand_p != "/dev/null":
                        _add(paths, cand_p)

    _add(granted_scope, params.get("grantRoot"))
    _add(paths, params.get("grantRoot"))
    for key in ("writableRoots", "roots", "additionalDirectories"):
        val = params.get(key)
        if isinstance(val, list):
            for entry in val:
                _add(granted_scope, entry)
                _add(paths, entry)

    _extract_nested_permissions_paths(params.get("permissions"), paths, granted_scope)
    return paths, granted_scope


def _extract_codex_approval_request(
    method: str,
    params: dict[str, Any],
    session_id: str | None,
) -> AdapterApprovalRequest:
    paths, granted_scope = _collect_paths(params)
    cwd = str(params.get("cwd")) if params.get("cwd") else None

    if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
        cmd = _normalize_codex_command(params) or str(params.get("parsedCmd") or "")
        return AdapterApprovalRequest(
            provider=Provider.CODEX,
            model_profile=ModelProfileName.SOL,
            native_session_id=params.get("threadId") or session_id,
            native_method=method,
            category="command_execution",
            summary=f"Execute command: {cmd[:240]}" if cmd else f"Codex command approval ({method})",
            cwd=cwd,
            command=cmd or None,
            target_paths=paths,
            granted_scope=granted_scope,
            raw_params=params,
        )
    if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
        return AdapterApprovalRequest(
            provider=Provider.CODEX,
            model_profile=ModelProfileName.SOL,
            native_session_id=params.get("threadId") or session_id,
            native_method=method,
            category="file_change",
            summary=f"File change approval ({len(paths)} paths)" if paths else f"Codex file change ({method})",
            cwd=cwd,
            target_paths=paths,
            granted_scope=granted_scope,
            raw_params=params,
        )
    if method == "item/permissions/requestApproval":
        return AdapterApprovalRequest(
            provider=Provider.CODEX,
            model_profile=ModelProfileName.SOL,
            native_session_id=params.get("threadId") or session_id,
            native_method=method,
            category="permissions",
            summary=f"Permissions request: {str(params.get('reason') or params.get('permissions') or params)[:240]}",
            cwd=cwd,
            target_paths=paths,
            granted_scope=granted_scope,
            raw_params=params,
        )
    return AdapterApprovalRequest(
        provider=Provider.CODEX,
        model_profile=ModelProfileName.SOL,
        native_session_id=params.get("threadId") or session_id,
        native_method=method,
        category="user_input" if method == "item/tool/requestUserInput" else "other",
        summary=f"Codex server request `{method}`",
        cwd=cwd,
        target_paths=paths,
        granted_scope=granted_scope,
        raw_params=params,
    )


_READ_ONLY_SANDBOX_KEYS = frozenset({"type", "networkAccess"})
_WORKSPACE_WRITE_SANDBOX_KEYS = frozenset(
    {"type", "writableRoots", "networkAccess", "excludeTmpdirEnvVar", "excludeSlashTmp"}
)


def _validate_sandbox_policy(
    raw: Any,
    *,
    expected_sandbox: str,
    authorized_cwd: Path | None,
) -> str:
    """Strictly validate Codex 0.173.0 `SandboxPolicy` requiring ALL mandatory depth fields (P0-5)."""
    if not isinstance(raw, dict):
        raise ModelPolicyViolationError(
            f"Codex sandbox policy must be a structured SandboxPolicy object, got `{raw!r}`."
        )
    sb_type = raw.get("type")
    if not isinstance(sb_type, str):
        raise ModelPolicyViolationError(f"Codex sandbox policy missing string `type`: `{raw!r}`.")

    if expected_sandbox == "read-only":
        if sb_type != "readOnly":
            raise ModelPolicyViolationError(
                f"Codex sandbox policy mismatch: expected `readOnly`, got `{sb_type}` (`{raw!r}`)."
            )
        unknown = set(raw.keys()) - _READ_ONLY_SANDBOX_KEYS
        if unknown:
            raise ModelPolicyViolationError(
                f"Codex readOnly sandbox contains unexpected fields {sorted(unknown)}: `{raw!r}`."
            )
        if "networkAccess" not in raw or raw["networkAccess"] is not False:
            raise ModelPolicyViolationError(
                f"Codex readOnly sandbox must explicitly confirm `networkAccess: false` (got `{raw.get('networkAccess')!r}`)."
            )
        return "read-only"

    if expected_sandbox == "workspace-write":
        if sb_type != "workspaceWrite":
            raise ModelPolicyViolationError(
                f"Codex sandbox policy mismatch: expected `workspaceWrite`, got `{sb_type}` (`{raw!r}`)."
            )
        unknown = set(raw.keys()) - _WORKSPACE_WRITE_SANDBOX_KEYS
        if unknown:
            raise ModelPolicyViolationError(
                f"Codex workspaceWrite sandbox contains unexpected fields {sorted(unknown)}: `{raw!r}`."
            )
        if "networkAccess" not in raw or raw["networkAccess"] is not False:
            raise ModelPolicyViolationError(
                f"Codex workspaceWrite sandbox must explicitly confirm `networkAccess: false` (got `{raw.get('networkAccess')!r}`)."
            )
        for bool_key in ("excludeTmpdirEnvVar", "excludeSlashTmp"):
            if bool_key not in raw or not isinstance(raw[bool_key], bool):
                raise ModelPolicyViolationError(
                    f"Codex workspaceWrite sandbox missing or invalid bool `{bool_key}` (got `{raw.get(bool_key)!r}`)."
                )
        if "writableRoots" not in raw or not isinstance(raw["writableRoots"], list):
            raise ModelPolicyViolationError(
                f"Codex workspaceWrite sandbox must explicitly provide list `writableRoots` (got `{raw.get('writableRoots')!r}`)."
            )
        for root in raw["writableRoots"]:
            if not isinstance(root, str) or not root.strip():
                raise ModelPolicyViolationError(
                    f"Codex workspaceWrite `writableRoots` contains invalid entry `{root!r}`."
                )
            if authorized_cwd is not None and not is_path_within(root, authorized_cwd):
                raise ModelPolicyViolationError(
                    f"Codex workspaceWrite `writableRoots` entry `{root}` escapes authorized cwd `{authorized_cwd}`."
                )
        return "workspace-write"

    raise ModelPolicyViolationError(f"Unsupported expected Codex sandbox `{expected_sandbox}`.")


def _build_codex_approval_reply(
    method: str,
    params: dict[str, Any],
    *,
    approved: bool,
    cancel_turn: bool = False,
) -> dict[str, Any]:
    """Build protocol-exact response per Codex 0.173.0 schema (P1-4)."""
    if method == "item/permissions/requestApproval":
        # PermissionsRequestApprovalResponse requires `{permissions: GrantedPermissionProfile, scope: "turn"|"session"}`
        if approved:
            requested_perms = params.get("permissions")
            granted: dict[str, Any] = {}
            if isinstance(requested_perms, dict):
                if "fileSystem" in requested_perms:
                    granted["fileSystem"] = requested_perms["fileSystem"]
                if "network" in requested_perms:
                    granted["network"] = requested_perms["network"]
            return {"permissions": granted, "scope": "turn"}
        return {"permissions": {}, "scope": "turn"}

    if approved:
        return {"decision": "accept"}
    if cancel_turn:
        return {"decision": "cancel"}
    return {"decision": "decline"}


class _ActiveTurnState:
    def __init__(
        self,
        session: SessionHandle,
        on_event: EventCallback,
        on_approval: ApprovalCallback,
        on_side_effect: SideEffectCallback | None,
        on_side_effect_sync: SyncSideEffectCallback | None = None,
    ) -> None:
        self.session = session
        self.thread_id = session.native_session_id
        self.on_event = on_event
        self.on_approval = on_approval
        self.on_side_effect = on_side_effect
        self.on_side_effect_sync = on_side_effect_sync
        self.deltas: list[str] = []
        self.final_messages: list[str] = []
        self.usage: dict[str, Any] = {}
        self.usage_by_turn: dict[tuple[str, str], dict[str, Any]] = {}
        self.raw_usage_by_turn: dict[tuple[str, str], dict[str, Any]] = {}
        self.emitted_usage_turns: set[tuple[str, str]] = set()
        self.side_effect_observed = False
        self.side_effect_uncertain = False
        self.persisted_se_keys: set[tuple[str, bool]] = set()
        self.error_message: str | None = None
        self.error_code: str | None = None
        self.rate_limited: bool = False
        self.retryable_errors: list[dict[str, Any]] = []
        self.policy_violation: Exception | None = None
        self.turn_id: str | None = None
        self.command_strings: dict[str, str] = {}
        self.item_paths: dict[str, list[str]] = {}
        self.item_policy_paths: dict[str, tuple[str, ...] | None] = {}
        self.command_outputs: dict[str, list[str]] = {}
        self.command_output_sizes: dict[str, int] = {}
        self.command_output_truncated: set[str] = set()
        self.done_future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()


class CodexAdapter:
    """Thin protocol adapter for OpenAI Codex (`codex app-server --stdio`)."""

    provider = Provider.CODEX

    def __init__(
        self,
        *,
        argv: Sequence[str] | None = None,
        cwd: Path | str | None = None,
        approval_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        rpc_timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
        on_rate_limits_updated: RateLimitsCallback | None = None,
    ) -> None:
        self._custom_argv = list(argv) if argv is not None else None
        self._cwd = Path(cwd) if cwd is not None else Path.cwd()
        self._approval_timeout_s = approval_timeout_s
        self._rpc_timeout_s = rpc_timeout_s
        self._on_rate_limits_updated = on_rate_limits_updated
        self._lifecycle_lock = asyncio.Lock()
        self._transport: JsonRpcStdioTransport | None = None
        self._initialized = False
        self._active_turns: dict[str, _ActiveTurnState] = {}
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._verified_threads: dict[str, dict[str, Any]] = {}
        self._readonly_git_diff_ranges: dict[str, tuple[str, str]] = {}
        self._last_rate_limits: dict[str, ProviderQuotaSnapshotRecord] = {}
        self._last_account_id: str = ""
        self._last_ordinary_usage_allowed: bool | None = None
        self._executable_desc = ""

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._transport is not None and self._transport.is_running and self._initialized:
                return
            if self._transport is not None:
                await self._transport.close(grace_s=0.5)
                self._transport = None
                self._initialized = False

            if self._custom_argv is not None:
                argv = list(self._custom_argv)
                self._executable_desc = " ".join(argv)
            else:
                enforce_live_model_spawn_guard((), custom_argv=None)
                prefix = resolve_codex_executable()
                argv = [*prefix, "app-server", "--stdio"]
                self._executable_desc = prefix[0]

            argv = enforce_live_model_spawn_guard(argv, custom_argv=self._custom_argv, cwd=self._cwd)

            self._transport = JsonRpcStdioTransport(
                argv,
                cwd=self._cwd,
                include_jsonrpc_field=False,
                server_request_timeout_s=self._approval_timeout_s,
                on_notification=self._on_notification,
                on_priority_notification=self._on_priority_notification,
                on_server_request=self._on_server_request,
                server_response_guard=self._guard_server_response_under_lock,
                server_request_fallback=self._approval_fallback,
                on_exit=self._on_transport_exit,
            )
            await self._transport.start()
            try:
                await self._transport.request(
                    "initialize",
                    {"clientInfo": {"name": "nice-orchestrator", "version": "0.1.0"}},
                    timeout_s=self._rpc_timeout_s,
                )
                await self._transport.notify("initialized", {})
                self._initialized = True
            except BaseException:
                await self._transport.close(grace_s=0.5)
                self._transport = None
                self._initialized = False
                raise

    async def _emit_rate_limits_updated(self, snapshots: list[ProviderQuotaSnapshotRecord]) -> None:
        if not snapshots or self._on_rate_limits_updated is None:
            return
        try:
            res = self._on_rate_limits_updated(snapshots)
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass

    @property
    def last_rate_limits(self) -> dict[str, ProviderQuotaSnapshotRecord]:
        return dict(self._last_rate_limits)

    async def read_rate_limits(self, *, timeout_s: float | None = None) -> list[ProviderQuotaSnapshotRecord]:
        """Read authoritative Codex subscription rate-limit snapshots via `account/rateLimits/read` (0 generation tokens)."""
        await self.start()
        assert self._transport is not None
        res = await self._transport.request(
            "account/rateLimits/read",
            None,
            timeout_s=timeout_s or self._rpc_timeout_s,
        )
        if not isinstance(res, dict):
            return []
        raw_account_id = str(res.get("accountId") or "").strip()
        account_id = scrub_secret_text(raw_account_id) if raw_account_id else ""
        if account_id and self._last_account_id and account_id != self._last_account_id:
            self._last_rate_limits.clear()
        self._last_account_id = account_id
        raw_allowed = res.get("ordinaryUsageAllowed")
        ordinary_allowed: bool | None = raw_allowed if isinstance(raw_allowed, bool) else None
        self._last_ordinary_usage_allowed = ordinary_allowed

        snapshots: list[ProviderQuotaSnapshotRecord] = []
        by_id = res.get("rateLimitsByLimitId")
        if isinstance(by_id, dict) and by_id:
            for lid, snap in by_id.items():
                if not isinstance(snap, dict):
                    continue
                key = str(snap.get("limitId") or lid or "").strip()
                if not key:
                    continue
                rec = _parse_codex_rate_limit_snapshot(
                    snap,
                    account_id=account_id,
                    ordinary_usage_allowed=ordinary_allowed,
                    prev=None,
                    fallback_limit_id=key,
                )
                self._last_rate_limits[rec.limit_id] = rec
                snapshots.append(rec)
        elif isinstance(res.get("rateLimits"), dict):
            snap = res["rateLimits"]
            key = str(snap.get("limitId") or "codex").strip()
            rec = _parse_codex_rate_limit_snapshot(
                snap,
                account_id=account_id,
                ordinary_usage_allowed=ordinary_allowed,
                prev=None,
                fallback_limit_id=key,
            )
            self._last_rate_limits[rec.limit_id] = rec
            snapshots.append(rec)

        await self._emit_rate_limits_updated(snapshots)
        return snapshots

    async def list_models(self) -> list[dict[str, Any]]:
        """Use the same paginated catalog for discovery and pre-turn checks."""
        assert self._transport is not None
        entries = {}
        params = {}
        seen = set()
        async with asyncio.timeout(self._rpc_timeout_s):
            while True:
                page = await self._transport.request("model/list", params, timeout_s=self._rpc_timeout_s)
                for item in (page or {}).get("data") or []:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                        entries.setdefault(item["id"], item)
                cursor = (page or {}).get("nextCursor")
                if not cursor:
                    return list(entries.values())
                if not isinstance(cursor, str) or cursor in seen:
                    raise ProtocolEvidenceMissingError("Codex 模型列表分页异常，请重新扫描。")
                seen.add(cursor)
                params = {"cursor": cursor}

    async def health_check(self) -> HealthReport:
        required_model = APPROVED_PROFILES[ModelProfileName.SOL].native_model
        cli_ver = "unknown"
        exe_str = self._executable_desc
        try:
            if self._custom_argv is None:
                prefix = resolve_codex_executable()
                exe_str = prefix[0]
                ver_proc = await asyncio.create_subprocess_exec(
                    *prefix,
                    "--version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, _ = await asyncio.wait_for(ver_proc.communicate(), timeout=10.0)
                cli_ver = out.decode("utf-8", errors="replace").strip()

            await self.start()
            assert self._transport is not None
            models = [m["id"] for m in await self.list_models()]
            missing = [] if required_model in models else [required_model]
            warnings: list[str] = []
            if any("rmcp::transport::worker" in line for line in self._transport.stderr_tail):
                warnings.append("Unreachable local MCP server detected in Codex stderr (adds startup delay).")
            return HealthReport(
                provider=Provider.CODEX,
                ok=not missing,
                cli_version=cli_ver,
                executable=exe_str,
                available_models=models,
                missing_approved_models=missing,
                warnings=warnings,
                error=None if not missing else f"Required approved model `{required_model}` not found in Codex catalog.",
            )
        except Exception as exc:
            return HealthReport(
                provider=Provider.CODEX,
                ok=False,
                cli_version=cli_ver,
                executable=exe_str,
                missing_approved_models=[required_model],
                error=str(exc),
            )

    def get_transport_identity(self) -> tuple[int, int | None] | None:
        """Return `(pid, create_time_ns)` for the running child process if available."""
        proc = getattr(self._transport, "_proc", None) if self._transport is not None else None
        pid = getattr(proc, "pid", None)
        if not pid:
            return None
        return int(pid), get_process_create_time_ns(int(pid))

    @staticmethod
    def _verify_model_list_evidence(
        res: Any,
        *,
        expected_model: str,
        expected_effort: str,
    ) -> dict[str, Any]:
        entries = (res or {}).get("data") if isinstance(res, dict) else None
        if not isinstance(entries, list) or not entries:
            raise ProtocolEvidenceMissingError(
                f"Codex `model/list` returned no models; cannot verify `{expected_model}` capability."
            )
        model_entry = next(
            (e for e in entries if isinstance(e, dict) and str(e.get("id") or "") == expected_model),
            None,
        )
        if model_entry is None:
            raise ProtocolEvidenceMissingError(
                f"Codex `model/list` does not contain required model `{expected_model}`."
            )
        raw_efforts = model_entry.get("supportedReasoningEfforts")
        if not isinstance(raw_efforts, list) or not raw_efforts:
            raise ProtocolEvidenceMissingError(
                f"Codex `model/list` entry `{expected_model}` omitted `supportedReasoningEfforts`."
            )
        supported: list[str] = []
        for item in raw_efforts:
            if isinstance(item, dict) and item.get("reasoningEffort"):
                supported.append(str(item["reasoningEffort"]))
            elif isinstance(item, str) and item.strip():
                supported.append(item.strip())
        if expected_effort not in supported:
            raise ProtocolEvidenceMissingError(
                f"Codex model `{expected_model}` does not support reasoning effort `{expected_effort}` "
                f"(supported={supported})."
            )
        return {"supported_reasoning_efforts": supported}

    @staticmethod
    def _verify_thread_response(
        res: Any,
        *,
        expected_model: str,
        expected_sandbox: str,
        expected_approval: str,
        authorized_cwd: Path | None = None,
        expected_effort: str | None = None,
    ) -> str:
        """Strictly fail-closed validation of `model`, full `SandboxPolicy`, `approvalPolicy`, reviewer, `cwd`, and `reasoningEffort`."""
        if not isinstance(res, dict) or not isinstance(res.get("thread"), dict):
            raise ModelPolicyViolationError(f"Codex thread response missing `thread` object: {res!r}")
        thread_obj = res["thread"]
        tid = str(thread_obj.get("id") or "")
        if not tid:
            raise ModelPolicyViolationError(f"Codex thread response missing `thread.id`: {res!r}")

        # 1. Model MUST be present and match locked `gpt-6.2-sol`
        actual_model = res.get("model") or thread_obj.get("model")
        if not isinstance(actual_model, str) or actual_model != expected_model:
            raise ModelPolicyViolationError(
                f"Codex failed to confirm locked model `{expected_model}` (got `{actual_model!r}`)."
            )

        # 2. Sandbox MUST be a valid structured SandboxPolicy matching requested mode, writableRoots, & networkAccess (P0-5)
        raw_sandbox = (
            res.get("sandbox")
            if "sandbox" in res
            else (res.get("sandboxPolicy") if "sandboxPolicy" in res else thread_obj.get("sandbox"))
        )
        _validate_sandbox_policy(
            raw_sandbox,
            expected_sandbox=expected_sandbox,
            authorized_cwd=authorized_cwd,
        )

        # 3. approvalPolicy MUST be present, a string, and match requested policy (P0-5)
        raw_approval = (
            res.get("approvalPolicy") if "approvalPolicy" in res else thread_obj.get("approvalPolicy")
        )
        if not isinstance(raw_approval, str) or raw_approval.strip().lower() != expected_approval.lower():
            raise ModelPolicyViolationError(
                f"Codex failed to confirm approvalPolicy `{expected_approval}` (got `{raw_approval!r}`); "
                "refusing unverified session."
            )

        # 4. approvalsReviewer is REQUIRED by Codex 0.173.0 schema and MUST be `'user'` (never missing/null/auto_review!)
        raw_reviewer = res.get("approvalsReviewer")
        if raw_reviewer != "user":
            raise ModelPolicyViolationError(
                f"Codex thread missing or unauthorized approvalsReviewer `{raw_reviewer!r}` (expected `'user'`)."
            )

        # 5. cwd is REQUIRED by Codex 0.173.0 schema and MUST match authorized_cwd
        if authorized_cwd is not None:
            raw_cwd = res.get("cwd")
            if not isinstance(raw_cwd, str) or not raw_cwd.strip() or not is_path_within(raw_cwd, authorized_cwd):
                raise ModelPolicyViolationError(
                    f"Codex thread missing or escaping cwd `{raw_cwd!r}` (expected within `{authorized_cwd}`)."
                )

        # 6. reasoningEffort evidence check when required by StagePolicy / M2 protocol verification
        if expected_effort is not None:
            raw_effort = res.get("reasoningEffort")
            if raw_effort is None:
                raw_effort = thread_obj.get("reasoningEffort")
            if not isinstance(raw_effort, str) or raw_effort.strip() != expected_effort:
                raise ProtocolEvidenceMissingError(
                    f"Codex thread response missing or mismatched reasoningEffort "
                    f"(expected `{expected_effort}`, got `{raw_effort!r}`)."
                )

        return tid

    async def open_session(
        self,
        *,
        cwd: Path,
        model_profile: ModelProfileName,
        session_id: str | None = None,
        reasoning_level: str | None = None,
        permission_mode: PermissionMode = PermissionMode.STRICT_ASK,
        workspace_verified_isolated: bool = False,
        stage_policy: StagePolicySpec | None = None,
        require_protocol_evidence: bool = False,
        readonly_git_diff_range: tuple[str, str] | None = None,
    ) -> SessionHandle:
        if stage_policy is not None:
            if stage_policy.provider != Provider.CODEX:
                raise ModelPolicyViolationError(
                    f"CodexAdapter received StagePolicySpec for `{stage_policy.provider.value}`."
                )
            if not _VALID_MODEL_ID_RE.match(stage_policy.native_model):
                raise ModelPolicyViolationError(
                    f"Invalid Codex native model `{stage_policy.native_model}` in StagePolicySpec."
                )
            matched_profile = next(
                (
                    prof
                    for prof, spec in APPROVED_PROFILES.items()
                    if spec.provider == Provider.CODEX and spec.native_model == stage_policy.native_model
                ),
                None,
            )
            model_profile = matched_profile or ModelProfileName.SOL
            permission_mode = stage_policy.required_permission_mode
            reasoning_level = stage_policy.reasoning_level

        if model_profile != ModelProfileName.SOL:
            raise ModelPolicyViolationError(
                f"CodexAdapter only supports approved profile `sol` (`gpt-6.2-sol`), got `{model_profile.value}`."
            )
        await self.start()
        assert self._transport is not None

        profile = APPROVED_PROFILES[ModelProfileName.SOL]
        native_model = stage_policy.native_model if stage_policy is not None else profile.native_model
        if stage_policy is None and native_model != profile.native_model:
            raise ModelPolicyViolationError(
                f"Unapproved native Codex model `{native_model}` (expected `{profile.native_model}`)."
            )
        effort = reasoning_level or profile.default_reasoning
        sandbox = "read-only" if permission_mode == PermissionMode.READ_ONLY else "workspace-write"
        approval_policy = "untrusted"
        resolved_cwd = cwd.resolve()
        enforce_evidence = (stage_policy is not None) or require_protocol_evidence

        evidence_details: dict[str, Any] = {}
        if enforce_evidence:
            ml_res = {"data": await self.list_models()}
            evidence_details = self._verify_model_list_evidence(
                ml_res,
                expected_model=native_model,
                expected_effort=effort,
            )

        base_params: dict[str, Any] = {
            "cwd": str(cwd),
            "model": native_model,
            "sandbox": sandbox,
            "approvalPolicy": approval_policy,
            "approvalsReviewer": "user",
        }
        if enforce_evidence or reasoning_level is not None:
            base_params["config"] = {"model_reasoning_effort": effort}

        if session_id:
            res = await self._transport.request(
                "thread/resume",
                {"threadId": session_id, **base_params},
                timeout_s=self._rpc_timeout_s,
            )
            tid = self._verify_thread_response(
                res,
                expected_model=native_model,
                expected_sandbox=sandbox,
                expected_approval=approval_policy,
                authorized_cwd=resolved_cwd,
                expected_effort=effort if enforce_evidence else None,
            )
            if tid != session_id:
                raise ProtocolEvidenceMissingError(
                    f"Codex `thread/resume` returned mismatched thread id `{tid}` (expected `{session_id}`)."
                )
            resumed = True
        else:
            res = await self._transport.request(
                "thread/start",
                base_params,
                timeout_s=self._rpc_timeout_s,
            )
            tid = self._verify_thread_response(
                res,
                expected_model=native_model,
                expected_sandbox=sandbox,
                expected_approval=approval_policy,
                authorized_cwd=resolved_cwd,
                expected_effort=effort if enforce_evidence else None,
            )
            resumed = False

        self._verified_threads[tid] = {
            "expected_model": native_model,
            "model": native_model,
            "sandbox": sandbox,
            "approval": approval_policy,
            "effort": effort,
            "expected_effort": effort if enforce_evidence else None,
            "enforce_evidence": enforce_evidence,
            "cwd": resolved_cwd,
            "drifted": False,
            "drift_reason": None,
        }

        binding: ActiveExecutionBinding | None = None
        if stage_policy is not None:
            binding = ActiveExecutionBinding(
                stage_policy=stage_policy,
                bound_repo_common_dir="",
                bound_workspace_path=str(resolved_cwd),
                bound_branch=None,
                native_session_id=tid,
                effective_model=native_model,
                effective_reasoning=effort,
                effective_sandbox_or_mode=f"sandbox={sandbox},approval={approval_policy}",
            )

        if readonly_git_diff_range is not None and permission_mode == PermissionMode.READ_ONLY:
            self._readonly_git_diff_ranges[tid] = (
                str(readonly_git_diff_range[0]),
                str(readonly_git_diff_range[1]),
            )
        else:
            self._readonly_git_diff_ranges.pop(tid, None)

        return SessionHandle(
            provider=Provider.CODEX,
            model_profile=ModelProfileName.SOL,
            native_session_id=tid,
            native_model=native_model,
            reasoning_level=effort,
            cwd=cwd,
            permission_mode=permission_mode,
            resumed=resumed,
            applied_mode=f"sandbox={sandbox},approval={approval_policy}",
            active_binding=binding,
        )

    def _verify_thread_lock_before_turn(self, session: SessionHandle) -> None:
        verified = self._verified_threads.get(session.native_session_id)
        if verified is None:
            raise ModelPolicyViolationError(
                f"Thread `{session.native_session_id}` has no verified model/sandbox/approval lock; call open_session() first."
            )
        expected = str(verified.get("expected_model") or APPROVED_PROFILES[ModelProfileName.SOL].native_model)
        if session.native_model != expected:
            raise ModelPolicyViolationError(
                f"Refusing turn with unapproved Codex model `{session.native_model}` (expected `{expected}`)."
            )
        if verified.get("drifted"):
            raise ModelPolicyViolationError(
                str(verified.get("drift_reason") or f"Thread `{session.native_session_id}` settings drifted.")
            )
        if verified.get("model") != expected:
            raise ModelPolicyViolationError(
                f"Thread `{session.native_session_id}` model drifted to `{verified.get('model')}` (expected `{expected}`)."
            )
        expected_sandbox = "read-only" if session.permission_mode == PermissionMode.READ_ONLY else "workspace-write"
        if verified.get("sandbox") != expected_sandbox:
            raise ModelPolicyViolationError(
                f"Thread `{session.native_session_id}` sandbox drifted to `{verified.get('sandbox')}` (expected `{expected_sandbox}`)."
            )
        if str(verified.get("approval") or "").lower() != "untrusted":
            raise ModelPolicyViolationError(
                f"Thread `{session.native_session_id}` approvalPolicy drifted to `{verified.get('approval')!r}` (expected `'untrusted'`)."
            )

    async def list_skills(self, *, timeout_s: float = 5.0) -> list[dict[str, Any]]:
        """Query Codex `skills/list` read-only metadata; fails softly to an empty list if unsupported."""
        await self.start()
        assert self._transport is not None
        try:
            res = await self._transport.request("skills/list", {}, timeout_s=timeout_s)
        except Exception:
            return []
        if not isinstance(res, dict):
            return []
        raw_items = res.get("data") or res.get("skills") or []
        if not isinstance(raw_items, list):
            return []
        out: list[dict[str, Any]] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("id") or "").strip()
            if not name:
                continue
            out.append(
                {
                    "name": name,
                    "description": str(entry.get("description") or entry.get("summary") or "").strip(),
                }
            )
        return out

    async def run_turn(
        self,
        session: SessionHandle,
        prompt: str,
        *,
        on_event: EventCallback,
        on_approval: ApprovalCallback,
        on_side_effect: SideEffectCallback | None = None,
        on_side_effect_sync: SyncSideEffectCallback | None = None,
        on_before_rpc_send: Callable[[], None] | None = None,
        images: list[dict] | None = None,
        timeout_s: float | None = DEFAULT_TURN_TIMEOUT_S,
    ) -> TurnResult:
        self._verify_thread_lock_before_turn(session)
        await self.start()
        assert self._transport is not None

        lock = self._thread_locks.setdefault(session.native_session_id, asyncio.Lock())
        async with lock:
            self._verify_thread_lock_before_turn(session)
            if on_before_rpc_send is not None:
                on_before_rpc_send()
            t0 = time.perf_counter()
            state = _ActiveTurnState(
                session=session,
                on_event=on_event,
                on_approval=on_approval,
                on_side_effect=on_side_effect,
                on_side_effect_sync=on_side_effect_sync,
            )
            self._active_turns[session.native_session_id] = state
            drops_before = self._transport.dropped_notifications
            try:
                effective_timeout = timeout_s if timeout_s and timeout_s > 0 else None
                try:
                    # Cover BOTH `turn/start` AND `done_future` inside the unified abort boundary (P1-2).
                    async with asyncio.timeout(effective_timeout):
                        start_res = await self._transport.request(
                            "turn/start",
                            {
                                "threadId": session.native_session_id,
                                "effort": session.reasoning_level,
                                "input": [{"type": "text", "text": prompt}, *[
                                    {"type": "image", "url": f"data:{img['mime']};base64,{img['data']}"}
                                    for img in images or ()
                                ]],
                            },
                            timeout_s=min(self._rpc_timeout_s, effective_timeout) if effective_timeout else self._rpc_timeout_s,
                        )
                        if isinstance(start_res, dict) and isinstance(start_res.get("turn"), dict):
                            state.turn_id = start_res["turn"].get("id")
                        if state.turn_id:
                            bound_key = (session.native_session_id, str(state.turn_id))
                            if bound_key in state.raw_usage_by_turn and bound_key not in state.emitted_usage_turns:
                                raw_u = state.raw_usage_by_turn[bound_key]
                                norm_u = state.usage_by_turn.get(bound_key) or NormalizedUsage().to_dict()
                                state.usage = dict(raw_u)
                                state.emitted_usage_turns.add(bound_key)
                                await state.on_event(
                                    AdapterEvent(
                                        kind="usage",
                                        provider=Provider.CODEX,
                                        model_profile=ModelProfileName.SOL,
                                        native_session_id=state.thread_id,
                                        payload={**raw_u, "normalized_usage": dict(norm_u)},
                                    )
                                )
                        if (self._verified_threads.get(session.native_session_id) or {}).get("enforce_evidence") and not state.turn_id:
                            raise ProtocolEvidenceMissingError("Codex `turn/start` response missing `turn.id`.")
                        comp = await asyncio.shield(state.done_future)
                except ModelPolicyViolationError:
                    # Immediate security circuit breaker on mid-turn drift (P0-5): tear down fast!
                    await self._abort_and_settle_turn(session, state, fast_kill=True)
                    raise
                except asyncio.TimeoutError:
                    await self._abort_and_settle_turn(session, state)
                    raise
                except asyncio.CancelledError:
                    await self._abort_and_settle_turn(session, state)
                    raise

                flushed_cleanly = await self._transport.flush_notifications(
                    timeout_s=3.0,
                    baseline_drops=drops_before,
                )
                if not flushed_cleanly:
                    await self._record_side_effect(
                        state,
                        "codex_notification_flush_incomplete",
                        confirmed=False,
                    )

                if state.policy_violation is not None or self._is_thread_drifted(state):
                    await self._abort_and_settle_turn(session, state, fast_kill=True)
                    raise state.policy_violation or ModelPolicyViolationError(
                        str((self._verified_threads.get(session.native_session_id) or {}).get("drift_reason") or "Codex thread drifted.")
                    )

                turn_obj = comp.get("turn", {}) if isinstance(comp, dict) else {}
                status = str(turn_obj.get("status") or "completed")
                err_code = state.error_code
                rate_limited = state.rate_limited
                if status == "failed":
                    err_obj = turn_obj.get("error")
                    if isinstance(err_obj, dict):
                        obj_msg = str(err_obj.get("message") or "")
                        obj_code = normalize_error_code_tag(err_obj.get("codexErrorInfo"))
                        obj_rl, obj_cat, _ = classify_provider_error(
                            error_code=obj_code,
                            message=obj_msg,
                            data=err_obj,
                        )
                        err_msg = state.error_message or obj_msg or "Codex turn failed"
                        err_code = err_code or obj_cat or None
                        rate_limited = rate_limited or obj_rl
                    else:
                        err_msg = state.error_message or (str(err_obj) if err_obj else "Codex turn failed")
                else:
                    err_msg = state.error_message
                    if status == "completed":
                        err_code = None
                        rate_limited = False

                text = "".join(state.deltas).strip()
                if not text and state.final_messages:
                    text = "\n".join(state.final_messages).strip()

                norm_usage = (
                    state.usage_by_turn.get((session.native_session_id, str(state.turn_id)))
                    if state.turn_id
                    else None
                ) or NormalizedUsage().to_dict()
                raw_turn_usage = (
                    dict(state.raw_usage_by_turn.get((session.native_session_id, str(state.turn_id))) or {})
                    if state.turn_id
                    else {}
                )

                return TurnResult(
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=session.native_session_id,
                    status="completed" if status == "completed" else ("cancelled" if status == "interrupted" else "failed"),
                    text=text,
                    duration_s=round(time.perf_counter() - t0, 3),
                    stop_reason=status,
                    error=err_msg,
                    side_effect_observed=state.side_effect_observed,
                    side_effect_uncertain=state.side_effect_uncertain,
                    output_incomplete=not flushed_cleanly,
                    usage=raw_turn_usage,
                    native_turn_id=state.turn_id,
                    error_code=err_code,
                    rate_limited=rate_limited,
                    normalized_usage=dict(norm_usage),
                )
            finally:
                self._active_turns.pop(session.native_session_id, None)

    async def _abort_and_settle_turn(
        self,
        session: SessionHandle,
        state: _ActiveTurnState,
        *,
        fast_kill: bool = False,
    ) -> None:
        if fast_kill:
            try:
                await self.cancel_turn(session, timeout_s=0.15)
            except BaseException:
                pass
            await self.close(grace_s=0.15)
            return
        try:
            await self.cancel_turn(session)
            if not state.done_future.done():
                await asyncio.wait_for(asyncio.shield(state.done_future), timeout=2.5)
        except BaseException:
            await self.close(grace_s=0.2)

    async def cancel_turn(self, session: SessionHandle, *, timeout_s: float = 5.0) -> None:
        if self._transport is None or not self._transport.is_running:
            return
        state = self._active_turns.get(session.native_session_id)
        params: dict[str, Any] = {"threadId": session.native_session_id}
        if state and state.turn_id:
            params["turnId"] = state.turn_id
        try:
            await self._transport.request("turn/interrupt", params, timeout_s=timeout_s)
        except Exception:
            pass

    async def close(self, grace_s: float = 3.0) -> None:
        async with self._lifecycle_lock:
            if self._transport is not None:
                await self._transport.close(grace_s=grace_s)
                self._transport = None
            self._initialized = False
            self._verified_threads.clear()

    def force_kill_for_test(self) -> None:
        if self._transport is not None:
            self._transport.force_kill_tree()

    # ---- Priority synchronous hook (immediate security drift, side-effect persistence, & turn completion) ----

    def _emit_sync_side_effect(self, st: _ActiveTurnState, key: str, summary: str, *, confirmed: bool) -> None:
        if confirmed:
            st.side_effect_observed = True
        else:
            st.side_effect_uncertain = True
        dedup_key = (key, confirmed)
        if dedup_key not in st.persisted_se_keys and st.on_side_effect_sync is not None:
            st.persisted_se_keys.add(dedup_key)
            st.on_side_effect_sync(summary, confirmed)

    def _on_priority_notification(self, method: str, params: dict[str, Any]) -> None:
        default_expected = APPROVED_PROFILES[ModelProfileName.SOL].native_model
        if method == "model/rerouted":
            tid = str(params.get("threadId") or "")
            verified = self._verified_threads.get(tid)
            expected = str((verified or {}).get("expected_model") or default_expected)
            new_model = str(params.get("toModel") or params.get("model") or "")
            if new_model and new_model != expected:
                violation = ModelPolicyViolationError(
                    f"Codex rerouted model to unauthorized `{new_model}` (expected `{expected}`)."
                )
                if verified is not None:
                    verified["model"] = new_model
                    verified["drifted"] = True
                    verified["drift_reason"] = str(violation)
                st = self._active_turns.get(tid) if tid else None
                if st is not None:
                    st.policy_violation = violation
                    if not st.done_future.done():
                        st.done_future.set_exception(violation)
            return

        if method in ("thread/settings/updated", "thread/updated", "config/updated"):
            tid = str(params.get("threadId") or "")
            if not tid and isinstance(params.get("thread"), dict):
                tid = str(params["thread"].get("id") or "")
            if not tid and len(self._verified_threads) == 1 and method == "config/updated":
                tid = next(iter(self._verified_threads.keys()))
            verified = self._verified_threads.get(tid)
            if verified is None:
                return
            expected = str(verified.get("expected_model") or default_expected)
            # Codex 0.173.0 nests settings under `params.threadSettings`; also inspect `thread`/`config`/flat fallbacks.
            if isinstance(params.get("threadSettings"), dict):
                settings = params["threadSettings"]
            elif isinstance(params.get("thread"), dict):
                settings = params["thread"]
            elif isinstance(params.get("config"), dict):
                settings = params["config"]
            else:
                settings = params
            violation: Exception | None = None

            new_model = settings.get("model")
            if new_model is not None and (not isinstance(new_model, str) or new_model != expected):
                verified["model"] = str(new_model)
                violation = ModelPolicyViolationError(
                    f"Codex `{method}` changed model to `{new_model!r}` (expected `{expected}`)."
                )

            exp_effort = verified.get("expected_effort") or verified.get("effort")
            raw_effort = settings.get("reasoningEffort")
            if raw_effort is None:
                raw_effort = settings.get("model_reasoning_effort")
            if violation is None and raw_effort is not None:
                if not isinstance(raw_effort, str) or (exp_effort and raw_effort.strip() != exp_effort):
                    violation = ModelPolicyViolationError(
                        f"Codex `{method}` changed reasoningEffort to `{raw_effort!r}` (expected `{exp_effort!r}`)."
                    )

            collab = settings.get("collaborationMode")
            if violation is None and isinstance(collab, dict):
                c_settings = collab.get("settings")
                if isinstance(c_settings, dict):
                    if c_settings.get("model") is not None and str(c_settings.get("model")) != expected:
                        verified["model"] = str(c_settings.get("model"))
                        violation = ModelPolicyViolationError(
                            f"Codex collaborationMode changed model to `{c_settings.get('model')!r}` (expected `{expected}`)."
                        )
                    c_effort = c_settings.get("reasoningEffort") or c_settings.get("model_reasoning_effort")
                    if violation is None and c_effort is not None and exp_effort and str(c_effort) != exp_effort:
                        violation = ModelPolicyViolationError(
                            f"Codex collaborationMode changed reasoningEffort to `{c_effort!r}` (expected `{exp_effort!r}`)."
                        )

            if violation is None and ("sandboxPolicy" in settings or "sandbox" in settings):
                raw_sb = settings["sandboxPolicy"] if "sandboxPolicy" in settings else settings["sandbox"]
                try:
                    _validate_sandbox_policy(
                        raw_sb,
                        expected_sandbox=str(verified["sandbox"]),
                        authorized_cwd=verified.get("cwd"),
                    )
                except ModelPolicyViolationError as exc:
                    verified["sandbox"] = f"drifted:{raw_sb!r}"
                    violation = exc

            if violation is None and "approvalPolicy" in settings:
                new_ap = settings.get("approvalPolicy")
                if not isinstance(new_ap, str) or new_ap.strip().lower() != str(verified.get("approval", "")).lower():
                    verified["approval"] = repr(new_ap)
                    violation = ModelPolicyViolationError(
                        f"Codex `{method}` changed approvalPolicy to `{new_ap!r}` (expected `{verified.get('approval')!r}`)."
                    )

            if violation is None and "approvalsReviewer" in settings:
                if settings["approvalsReviewer"] != "user":
                    violation = ModelPolicyViolationError(
                        f"Codex `{method}` changed approvalsReviewer to `{settings['approvalsReviewer']!r}`."
                    )

            if violation is None and "cwd" in settings:
                auth_cwd = verified.get("cwd")
                if auth_cwd is not None and (
                    not isinstance(settings["cwd"], str)
                    or not settings["cwd"].strip()
                    or not is_path_within(settings["cwd"], auth_cwd)
                ):
                    violation = ModelPolicyViolationError(
                        f"Codex `{method}` changed cwd to `{settings['cwd']!r}` outside `{auth_cwd}`."
                    )

            # When Codex 0.173.0 sends structured `threadSettings`, omitting mandatory security fields is also a drift!
            if violation is None and method == "thread/settings/updated" and isinstance(params.get("threadSettings"), dict):
                missing_req = [
                    k for k in ("model", "sandboxPolicy", "approvalPolicy", "approvalsReviewer")
                    if k not in settings
                ]
                if missing_req:
                    violation = ModelPolicyViolationError(
                        f"Codex threadSettings missing mandatory security fields {missing_req}."
                    )

            if violation is not None:
                verified["drifted"] = True
                verified["drift_reason"] = str(violation)
                st = self._active_turns.get(tid)
                if st is not None:
                    st.policy_violation = violation
                    if not st.done_future.done():
                        st.done_future.set_exception(violation)
            return

        if method == "turn/started":
            st = self._match_active_turn(method, params)
            if st is not None and isinstance(params.get("turn"), dict) and st.turn_id is None:
                st.turn_id = params["turn"].get("id")
            return

        if method == "turn/completed":
            # P1-3: Resolve `done_future` synchronously in priority hook so queue overflow can NEVER drop turn/completed!
            st = self._match_active_turn(method, params)
            if st is not None and not st.done_future.done():
                st.done_future.set_result(params)
            return

        if method in ("item/started", "item/completed"):
            st = self._match_active_turn(method, params)
            if st is not None:
                item = params.get("item") or {}
                itype = str(item.get("type") or "")
                iid = str(item.get("id") or "anon")
                if itype in ("fileChange", "commandExecution"):
                    if method == "item/started":
                        self._emit_sync_side_effect(
                            st,
                            f"{itype}:{iid}",
                            f"codex_item_started:{itype}:{iid}",
                            confirmed=False,
                        )
                    else:
                        item_status = str(item.get("status") or "").lower()
                        if item_status not in ("declined", "rejected", "failed", "cancelled"):
                            self._emit_sync_side_effect(
                                st,
                                f"{itype}:{iid}",
                                f"codex_item_completed:{itype}:{iid}",
                                confirmed=True,
                            )

    # ---- Async notification & approval handlers ----

    async def _record_side_effect(self, state: _ActiveTurnState, summary: str, *, confirmed: bool) -> None:
        if confirmed:
            state.side_effect_observed = True
        else:
            state.side_effect_uncertain = True
        if state.on_side_effect is not None:
            await state.on_side_effect(summary, confirmed)

    def _match_active_turn(self, method: str, params: dict[str, Any]) -> _ActiveTurnState | None:
        tid = params.get("threadId")
        state = self._active_turns.get(str(tid)) if tid else (
            next(iter(self._active_turns.values())) if len(self._active_turns) == 1 else None
        )
        if state is None:
            return None
        incoming_turn_id = params.get("turnId")
        if incoming_turn_id is None and isinstance(params.get("turn"), dict):
            incoming_turn_id = params["turn"].get("id")

        if state.turn_id is None:
            # P1-2: Refuse unbound approval requests arriving before `turn/start` establishes `state.turn_id`.
            if method in _APPROVAL_METHODS:
                return None
            return state

        if incoming_turn_id is not None:
            if str(incoming_turn_id) != str(state.turn_id):
                return None
        elif method in _TURN_SCOPED_METHODS or method in _APPROVAL_METHODS:
            # P1-2: Once turn_id is known, turn-scoped events/approvals without turnId cannot be trusted.
            return None
        return state

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method in ("model/rerouted", "thread/settings/updated", "thread/updated", "config/updated"):
            return

        if method == "account/rateLimits/updated":
            raw_snap = params.get("rateLimits") if isinstance(params.get("rateLimits"), dict) else None
            if raw_snap is not None:
                key = str(raw_snap.get("limitId") or "codex").strip()
                rec = _parse_codex_rate_limit_snapshot(
                    raw_snap,
                    account_id=str(params.get("accountId") or self._last_account_id),
                    ordinary_usage_allowed=params.get("ordinaryUsageAllowed")
                    if isinstance(params.get("ordinaryUsageAllowed"), bool)
                    else self._last_ordinary_usage_allowed,
                    prev=self._last_rate_limits.get(key),
                    fallback_limit_id=key,
                )
                self._last_rate_limits[rec.limit_id] = rec
                await self._emit_rate_limits_updated([rec])
            return

        state = self._match_active_turn(method, params)
        if state is None:
            return

        if method.startswith("item/fileChange/"):
            # A changed/streaming patch is not the typed operation described by the earlier item.
            item_id = str(params.get("itemId") or params.get("item_id") or "")
            if item_id:
                state.item_policy_paths[item_id] = None

        if method == "turn/started" and isinstance(params.get("turn"), dict) and state.turn_id is None:
            state.turn_id = params["turn"].get("id")
            return

        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                state.deltas.append(delta)
                await state.on_event(
                    AdapterEvent(
                        kind="text_delta",
                        provider=Provider.CODEX,
                        model_profile=ModelProfileName.SOL,
                        native_session_id=state.thread_id,
                        payload={"delta": delta},
                    )
                )
            return

        if method == "item/started":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            cmd = _normalize_codex_command(item)
            if item_id and cmd:
                state.command_strings[item_id] = cmd
            if item_id:
                item_paths, _ = _collect_paths(item)
                if item_paths:
                    state.item_paths[item_id] = item_paths
                if itype == "fileChange":
                    allowed = {"type", "id", "status", "changes"}
                    state.item_policy_paths[item_id] = _complete_codex_changes(item.get("changes")) if set(item) <= allowed else None
            if itype in ("fileChange", "commandExecution"):
                await self._record_side_effect(
                    state,
                    f"codex_item_started:{itype}:{item.get('id')}",
                    confirmed=False,
                )
            ev_kind = "tool_started" if itype in _CODEX_TOOL_ITEM_TYPES else "item_started"
            payload: dict[str, Any] = {"item_type": itype, "item_id": item.get("id")}
            if cmd:
                payload["command"] = cmd
            await state.on_event(
                AdapterEvent(
                    kind=ev_kind,
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=state.thread_id,
                    payload=payload,
                )
            )
            return

        if method == "item/completed":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            if item_id:
                state.item_paths.pop(item_id, None)
                state.item_policy_paths.pop(item_id, None)
            if itype == "agentMessage" and item.get("text"):
                state.final_messages.append(str(item["text"]))
            elif itype in ("fileChange", "commandExecution"):
                item_status = str(item.get("status") or "").lower()
                if item_status not in ("declined", "rejected", "failed", "cancelled"):
                    await self._record_side_effect(
                        state,
                        f"codex_item_completed:{itype}:{item.get('id')}",
                        confirmed=True,
                    )

            if itype in _CODEX_TOOL_ITEM_TYPES:
                ev_kind = "tool_completed"
                cmd = _normalize_codex_command(item) or state.command_strings.pop(item_id, "")
                raw_ec = item.get("exitCode")
                if raw_ec is None:
                    raw_ec = item.get("exit_code")
                exit_code = raw_ec if type(raw_ec) is int else None

                streamed_chunks = state.command_outputs.pop(item_id, [])
                state.command_output_sizes.pop(item_id, None)
                stream_truncated = item_id in state.command_output_truncated
                state.command_output_truncated.discard(item_id)

                if isinstance(item.get("aggregatedOutput"), str):
                    raw_out = str(item["aggregatedOutput"])
                elif isinstance(item.get("stdout"), str) or isinstance(item.get("stderr"), str):
                    raw_out = str(item.get("stdout") or "") + str(item.get("stderr") or "")
                else:
                    raw_out = "".join(streamed_chunks)

                norm_out = raw_out.replace("\r\n", "\n")
                output_chars = len(norm_out)
                output_sha256 = hashlib.sha256(norm_out.encode("utf-8")).hexdigest() if norm_out else ""
                output_truncated = bool(
                    item.get("outputTruncated")
                    or item.get("truncated")
                    or stream_truncated
                )
                payload = {
                    "item_type": itype,
                    "item_id": item.get("id"),
                    "status": item.get("status"),
                    "command": cmd,
                    "exit_code": exit_code,
                    "output_chars": output_chars,
                    "output_sha256": output_sha256,
                    "output_truncated": output_truncated,
                }
            elif itype in ("userMessage", "agentMessage"):
                ev_kind = "message_completed"
                payload = {"item_type": itype, "item_id": item.get("id"), "status": item.get("status")}
            else:
                ev_kind = "item_completed"
                payload = {"item_type": itype, "item_id": item.get("id"), "status": item.get("status")}

            await state.on_event(
                AdapterEvent(
                    kind=ev_kind,
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=state.thread_id,
                    payload=payload,
                )
            )
            return

        if method == "item/commandExecution/outputDelta":
            delta = str(params.get("delta") or "")
            item_id = str(params.get("itemId") or params.get("item_id") or "")
            if delta and item_id:
                prev_sz = state.command_output_sizes.get(item_id, 0)
                if prev_sz + len(delta) <= _MAX_CAPTURE_CMD_OUTPUT_CHARS:
                    state.command_outputs.setdefault(item_id, []).append(delta)
                    state.command_output_sizes[item_id] = prev_sz + len(delta)
                else:
                    state.command_output_truncated.add(item_id)
            await state.on_event(
                AdapterEvent(
                    kind="tool_output",
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=state.thread_id,
                    payload={"item_id": item_id or None, "delta": delta},
                )
            )
            return

        if method == "thread/tokenUsage/updated":
            incoming_tid = str(params.get("threadId") or "").strip()
            incoming_turn_id = str(params.get("turnId") or "").strip()
            if not incoming_tid or incoming_tid != state.thread_id or not incoming_turn_id:
                return
            if state.turn_id is not None and incoming_turn_id != str(state.turn_id):
                return
            usage_key = (incoming_tid, incoming_turn_id)
            norm = _normalize_codex_turn_usage(params)
            state.usage_by_turn[usage_key] = norm.to_dict()
            state.raw_usage_by_turn[usage_key] = dict(params)
            # P1-7: Only update `state.usage` and emit `usage` event once `state.turn_id` is bound and exact-matched!
            if state.turn_id is not None and incoming_turn_id == str(state.turn_id):
                state.usage = dict(params)
                state.emitted_usage_turns.add(usage_key)
                await state.on_event(
                    AdapterEvent(
                        kind="usage",
                        provider=Provider.CODEX,
                        model_profile=ModelProfileName.SOL,
                        native_session_id=state.thread_id,
                        payload={**params, "normalized_usage": norm.to_dict()},
                    )
                )
            return

        if method == "error":
            err_obj = params.get("error") if isinstance(params.get("error"), dict) else None
            will_retry = bool(params.get("willRetry", False))
            if err_obj is not None and err_obj.get("message") is not None:
                msg = str(err_obj.get("message"))
            elif params.get("message") is not None:
                msg = str(params.get("message"))
            else:
                msg = str(params)
            raw_code = err_obj.get("codexErrorInfo") if err_obj is not None else params.get("codexErrorInfo")
            is_rl, err_cat, retry_after_s = classify_provider_error(
                error_code=normalize_error_code_tag(raw_code),
                message=msg,
                data=err_obj or params,
            )
            if will_retry:
                state.retryable_errors.append(
                    {
                        "message": msg,
                        "error_code": err_cat,
                        "rate_limited": is_rl,
                        "retry_after_s": retry_after_s,
                    }
                )
                await state.on_event(
                    AdapterEvent(
                        kind="warning",
                        provider=Provider.CODEX,
                        model_profile=ModelProfileName.SOL,
                        native_session_id=state.thread_id,
                        payload={
                            "message": msg,
                            "error_code": err_cat,
                            "will_retry": True,
                            "rate_limited": is_rl,
                            "retry_after_s": retry_after_s,
                        },
                    )
                )
            else:
                state.error_message = msg
                if err_cat:
                    state.error_code = err_cat
                if is_rl:
                    state.rate_limited = True
                await state.on_event(
                    AdapterEvent(
                        kind="error",
                        provider=Provider.CODEX,
                        model_profile=ModelProfileName.SOL,
                        native_session_id=state.thread_id,
                        payload={
                            "message": msg,
                            "error_code": err_cat,
                            "will_retry": False,
                            "rate_limited": is_rl,
                            "retry_after_s": retry_after_s,
                        },
                    )
                )
            return

        if method == "warning":
            await state.on_event(
                AdapterEvent(
                    kind="warning",
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=state.thread_id,
                    payload={"message": str(params.get("message") or "")},
                )
            )
            return

        if method == "turn/completed":
            await state.on_event(
                AdapterEvent(
                    kind="turn_completed",
                    provider=Provider.CODEX,
                    model_profile=ModelProfileName.SOL,
                    native_session_id=state.thread_id,
                    payload={"status": (params.get("turn") or {}).get("status")},
                )
            )
            if not state.done_future.done():
                state.done_future.set_result(params)

    def _is_thread_drifted(self, state: _ActiveTurnState) -> bool:
        if state.policy_violation is not None:
            return True
        verified = self._verified_threads.get(state.thread_id)
        if verified is None or bool(verified.get("drifted")):
            return True
        expected = str(verified.get("expected_model") or APPROVED_PROFILES[ModelProfileName.SOL].native_model)
        if verified.get("model") != expected:
            return True
        return False

    def _is_allowed_readonly_git_diff(
        self,
        state: _ActiveTurnState,
        method: str,
        params: dict[str, Any],
        command_override: str | None = None,
    ) -> bool:
        if method not in ("item/commandExecution/requestApproval", "execCommandApproval"):
            return False
        diff_range = self._readonly_git_diff_ranges.get(state.thread_id)
        if diff_range is None:
            return False
        cmd = command_override or _normalize_codex_command(params) or str(params.get("parsedCmd") or "")
        if not cmd:
            item_id_ref = str(params.get("itemId") or params.get("item_id") or "")
            cmd = state.command_strings.get(item_id_ref, "") if item_id_ref else ""
        if not cmd:
            return False
        from nice.core.workflow_policy import _is_exact_full_git_diff_command

        return _is_exact_full_git_diff_command(cmd, base_sha=diff_range[0], head_sha=diff_range[1])

    def _guard_server_response_under_lock(
        self,
        method: str,
        params: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Synchronous final check executed INSIDE transport `_write_lock` right before `stdin.write()` (P0-5)."""
        if method not in _APPROVAL_METHODS:
            return result
        state = self._match_active_turn(method, params)
        if state is None:
            return _build_codex_approval_reply(method, params, approved=False)
        if self._is_thread_drifted(state):
            return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)
        if state.session.permission_mode == PermissionMode.READ_ONLY:
            if not self._is_allowed_readonly_git_diff(state, method, params):
                return _build_codex_approval_reply(method, params, approved=False)
        if isinstance(result, DeferredApprovalReply):
            try:
                if not result.consume():
                    return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)
            except Exception:
                return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)
        return result

    async def _on_server_request(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method not in _APPROVAL_METHODS:
            return _build_codex_approval_reply(method, params, approved=False)

        state = self._match_active_turn(method, params)
        if state is None:
            return _build_codex_approval_reply(method, params, approved=False)

        # P0-5: Immediately deny any approval request if drift/policy violation was already detected!
        if self._is_thread_drifted(state):
            return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)

        req = _extract_codex_approval_request(method, params, state.thread_id)
        item_id_ref = str(params.get("itemId") or params.get("item_id") or "")
        if method == "item/fileChange/requestApproval":
            req.project_file_paths = _codex_file_authority(params, item_id_ref, state.item_policy_paths)
        if item_id_ref and item_id_ref in state.item_paths:
            for p in state.item_paths[item_id_ref]:
                if p and p not in req.target_paths:
                    req.target_paths.append(p)
            if req.category == "file_change" and req.target_paths:
                req.summary = f"File change approval ({len(req.target_paths)} paths: {', '.join(req.target_paths[:3])})"
        if not req.command and item_id_ref and item_id_ref in state.command_strings:
            req.command = state.command_strings[item_id_ref]
            if req.category == "command_execution":
                req.summary = f"Execute command: {req.command[:240]}"
        await state.on_event(
            AdapterEvent(
                kind="approval_requested",
                provider=Provider.CODEX,
                model_profile=ModelProfileName.SOL,
                native_session_id=state.thread_id,
                payload={"category": req.category, "summary": req.summary, "method": method},
            )
        )

        # Re-check drift AFTER `await on_event` so drift during event dispatch NEVER enters `on_approval` (P0-5)!
        if self._is_thread_drifted(state):
            return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)

        # Second-layer hard READ_ONLY enforcement inside adapter (P0-6),
        # permitting ONLY the explicitly bound fixed-SHA read-only `git diff` during truncated review.
        allow_exact_readonly_diff = False
        if state.session.permission_mode == PermissionMode.READ_ONLY:
            allow_exact_readonly_diff = self._is_allowed_readonly_git_diff(
                state, method, params, command_override=req.command
            )
            if not allow_exact_readonly_diff:
                return _build_codex_approval_reply(method, params, approved=False)

        decision: AdapterApprovalDecision = await state.on_approval(req)

        # Re-check drift AFTER awaiting `on_approval` in case drift occurred while prompt was open (P0-5)!
        if self._is_thread_drifted(state):
            return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)

        if decision.approved:
            if not allow_exact_readonly_diff:
                await self._record_side_effect(state, f"codex_approved:{req.category}:{req.summary[:80]}", confirmed=False)
            # Re-check drift AFTER side-effect persistence await; final check also runs synchronously inside `_write_lock`!
            if self._is_thread_drifted(state) or self._transport is None or not self._transport.is_running:
                return _build_codex_approval_reply(method, params, approved=False, cancel_turn=True)
            reply = _build_codex_approval_reply(method, params, approved=True)
            if decision.on_dispatch_commit is not None:
                commit = decision.on_dispatch_commit
                if decision.decided_by.startswith("project_policy:"):
                    def commit() -> bool:
                        # Item may have completed or changed while the approval was awaiting dispatch.
                        req.project_file_paths = _codex_file_authority(params, item_id_ref, state.item_policy_paths)
                        return decision.on_dispatch_commit()
                return DeferredApprovalReply(
                    reply, commit,
                    _build_codex_approval_reply(method, params, approved=False, cancel_turn=True),
                )
            return reply
        return _build_codex_approval_reply(
            method,
            params,
            approved=False,
            cancel_turn=decision.cancel_turn,
        )

    @staticmethod
    def _approval_fallback(method: str, params: dict[str, Any], exc: Exception) -> dict[str, Any]:
        return _build_codex_approval_reply(method, params, approved=False)

    async def _on_transport_exit(self, returncode: int | None, stderr_tail: list[str]) -> None:
        self._initialized = False
        self._verified_threads.clear()
        err = TransportClosedError(
            f"Codex app-server exited unexpectedly (returncode={returncode}).",
            returncode=returncode,
            stderr_tail=stderr_tail,
        )
        for state in list(self._active_turns.values()):
            if not state.done_future.done():
                state.done_future.set_exception(err)
