"""Google Antigravity native adapter over `agy acp` (Agent Client Protocol v1 over stdio).

Re-review hardened guarantees:
- P0-1: Synchronous priority hook merges incremental ACP `tool_call`/`tool_call_update` by `toolCallId`
  immediately; real-time `on_side_effect` writes persist mid-turn; non-empty notification flush timeout
  explicitly flags `side_effect_uncertain=True` (never silently ignored).
- P0-3: Independent worktree verification inside `open_session` AND re-verification of cwd, branch,
  and repository common dir right before every `session/prompt` in `ISOLATED_ACCEPT_EDITS` mode.
- P0-5: Every `session/set_config_option` reply re-verifies ALL previously locked config keys
  (`model`, `thought_level`, `mode`) fail-closed; mid-turn drift aborts the active prompt immediately.
- P0-6: Strict ACP protocol `kind` enum matching ONLY (`allow_once` for allow; `reject_once`/`reject_always`
  for deny) — zero `optionId` substring guessing; hard `READ_ONLY` denial inside adapter.
- P1-2 & P1-3: Serialized lifecycle lock (`start`/`close`), per-session turn lock, `BaseException`
  teardown guard on cancellation/timeout.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import time
from typing import Any, Callable, Sequence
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
    MissionError,
    ModelPolicyViolationError,
    ProtocolEvidenceMissingError,
    SessionHandle,
    SideEffectCallback,
    SyncSideEffectCallback,
    TransportClosedError,
    TurnResult,
    WorkspaceIsolationError,
    enforce_live_model_spawn_guard,
)
from nice.adapters.jsonrpc import JsonRpcStdioTransport
from nice.adapters.simple_acp import iter_acp_options
from nice.config import (
    APPROVED_PROFILES,
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_RPC_TIMEOUT_S,
    DEFAULT_TURN_TIMEOUT_S,
    ModelProfileName,
    PermissionMode,
    Provider,
)
from nice.core.models import ActiveExecutionBinding, NormalizedUsage, ObservationKind, StagePolicySpec
from nice.core.workspace import WorkspaceVerification, verify_isolated_workspace
from nice.runtime.process import get_process_create_time_ns, resolve_agy_executable


def _safe_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and val >= 0 and val.is_integer():
        return int(val)
    return None


def _normalize_acp_turn_usage(
    prompt_usage: Any,
    *,
    context_used_tokens: int | None,
    context_window: int | None,
) -> NormalizedUsage:
    """Normalize verified Antigravity ACP `session/prompt` result.usage + `usage_update` context window."""
    if not isinstance(prompt_usage, dict):
        return NormalizedUsage(
            observation=ObservationKind.UNKNOWN,
            context_used_tokens=context_used_tokens,
            context_window=context_window,
        )
    inp = _safe_nonneg_int(prompt_usage.get("inputTokens"))
    cached_in = _safe_nonneg_int(prompt_usage.get("cachedReadTokens"))
    cache_wr = _safe_nonneg_int(prompt_usage.get("cachedWriteTokens"))
    out = _safe_nonneg_int(prompt_usage.get("outputTokens"))
    reas = _safe_nonneg_int(prompt_usage.get("thoughtTokens"))
    total = _safe_nonneg_int(prompt_usage.get("totalTokens"))
    has_any = any(v is not None for v in (inp, cached_in, cache_wr, out, reas, total))
    return NormalizedUsage(
        observation=ObservationKind.OBSERVED if has_any else ObservationKind.UNKNOWN,
        input_tokens=inp,
        cached_input_tokens=cached_in,
        cache_write_tokens=cache_wr,
        output_tokens=out,
        reasoning_tokens=reas,
        total_tokens=total,
        context_used_tokens=context_used_tokens,
        context_window=context_window,
    )

_ALLOWED_ACP_PROFILES = frozenset({ModelProfileName.NEON, ModelProfileName.HYDROGEN})
_MUTATING_TOOL_NAMES = frozenset(
    {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "run_command",
        "delete_file",
    }
)
_MUTATING_TOOL_KINDS = frozenset({"edit", "write", "delete", "execute"})

# Strict ACP permission option `kind` enums (P0-6: no substring guessing on optionId).
_ACP_ALLOW_KINDS = frozenset({"allow_once"})
_ACP_REJECT_KINDS = frozenset({"reject_once", "reject_always"})


def _extract_acp_paths_and_command(tool_call: dict[str, Any]) -> tuple[str | None, list[str], list[str], str]:
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or tool_call.get("rawInput") or {}
    if not isinstance(args, dict):
        args = {}

    command: str | None = None
    for k in ("CommandLine", "command", "cmd"):
        if isinstance(args.get(k), str) and args[k].strip():
            command = args[k].strip()
            break

    paths: list[str] = []
    for k in ("Path", "TargetFile", "AbsolutePath", "path", "file_path", "target_path"):
        val = args.get(k)
        if isinstance(val, str) and val.strip() and val.strip() not in paths:
            paths.append(val.strip())

    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                p = loc.get("path") or loc.get("uri")
                if isinstance(p, str) and p.strip() and p.strip() not in paths:
                    paths.append(p.strip())
            elif isinstance(loc, str) and loc.strip() and loc.strip() not in paths:
                paths.append(loc.strip())

    granted_scope: list[str] = []
    for k in ("grantRoot", "root", "directory"):
        val = args.get(k)
        if isinstance(val, str) and val.strip() and val.strip() not in granted_scope:
            granted_scope.append(val.strip())

    kind = str(tool_call.get("kind") or "").lower()
    if kind == "execute" or name == "run_command" or command:
        category = "command_execution"
    elif kind in ("edit", "write", "delete") or name in _MUTATING_TOOL_NAMES:
        category = "file_change"
    else:
        category = "permissions"
    return command, paths, granted_scope, category


def _complete_acp_file_paths(tool_call: dict[str, Any], paths: list[str]) -> tuple[str, ...] | None:
    """Only identified single-file tools with one explicit target can use a signed write scope."""
    if tool_call.get("kind") not in (None, "edit", "write", "delete") or set(tool_call) - {
        "name", "kind", "title", "toolCallId", "status", "locations", "args", "rawInput",
    }:
        return None
    if tool_call.get("name") not in {"write_file", "edit_file", "write_to_file", "replace_file_content", "delete_file"}:
        return None
    if "args" in tool_call and "rawInput" in tool_call and tool_call["args"] != tool_call["rawInput"]:
        return None
    args = tool_call.get("args") or tool_call.get("rawInput")
    path_keys = {"Path", "TargetFile", "AbsolutePath", "path", "file_path", "target_path"}
    scalar_keys = {"CodeContent", "Content", "content", "Overwrite", "TargetContent", "ReplacementContent",
                   "StartLine", "EndLine", "Description", "old_string", "new_string", "replace_all"}
    if not isinstance(args, dict) or set(args) - path_keys - scalar_keys or len(set(args) & path_keys) != 1:
        return None
    if any(not isinstance(v, (str, bool, int)) for v in args.values()):
        return None
    target = next(args[k] for k in args if k in path_keys)
    return (target,) if isinstance(target, str) and paths == [target] else None


def _option_matches_strict_kind(opt: dict[str, Any], *, approved: bool) -> bool:
    """Strictly validate ACP option by official protocol `kind` enum ONLY (P0-6)."""
    if not isinstance(opt, dict):
        return False
    oid = opt.get("optionId")
    if not isinstance(oid, str) or not oid.strip():
        return False
    kind = opt.get("kind")
    if not isinstance(kind, str):
        return False
    if approved:
        return kind in _ACP_ALLOW_KINDS
    return kind in _ACP_REJECT_KINDS


def _select_acp_option_id(
    options: list[dict[str, Any]],
    *,
    approved: bool,
    requested_option_id: str | None = None,
) -> str | None:
    if not options:
        return None
    # P0-6: ACP protocol requires unique `optionId` across options; duplicate IDs make wire reply
    # ambiguous (same ID could map to both allow and reject), so reject the whole malformed set fail-closed!
    seen_ids: set[str] = set()
    for opt in options:
        if not isinstance(opt, dict):
            continue
        oid = opt.get("optionId")
        if isinstance(oid, str) and oid.strip():
            norm_oid = oid.strip()
            if norm_oid in seen_ids:
                return None
            seen_ids.add(norm_oid)

    if requested_option_id:
        matched = next(
            (o for o in options if isinstance(o, dict) and str(o.get("optionId") or "") == requested_option_id),
            None,
        )
        if matched is not None and _option_matches_strict_kind(matched, approved=approved):
            return requested_option_id

    if approved:
        for opt in options:
            if _option_matches_strict_kind(opt, approved=True):
                return str(opt["optionId"])
        return None

    # Prefer `reject_once` over `reject_always`
    for preferred_kind in ("reject_once", "reject_always"):
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == preferred_kind and _option_matches_strict_kind(opt, approved=False):
                return str(opt["optionId"])
    return None


class _ActiveAcpTurn:
    def __init__(
        self,
        session: SessionHandle,
        on_event: EventCallback,
        on_approval: ApprovalCallback,
        on_side_effect: SideEffectCallback | None,
        on_side_effect_sync: SyncSideEffectCallback | None = None,
    ) -> None:
        self.session = session
        self.session_id = session.native_session_id
        self.profile = session.model_profile
        self.on_event = on_event
        self.on_approval = on_approval
        self.on_side_effect = on_side_effect
        self.on_side_effect_sync = on_side_effect_sync
        self.chunks: list[str] = []
        self.usage: dict[str, Any] = {}
        self.context_used_tokens: int | None = None
        self.context_window: int | None = None
        self.tool_calls_by_id: dict[str, dict[str, Any]] = {}
        self.persisted_se_keys: set[tuple[str, bool]] = set()
        self.side_effect_observed = False
        self.side_effect_uncertain = False
        self.policy_violation: Exception | None = None
        self.drift_event = asyncio.Event()


class AntigravityAdapter:
    """Thin protocol adapter for Google Antigravity (`agy acp`), serving both Neon and Hydrogen."""

    provider = Provider.ANTIGRAVITY

    def __init__(
        self,
        *,
        argv: Sequence[str] | None = None,
        cwd: Path | str | None = None,
        use_sandbox: bool = True,
        process_per_session: bool = False,
        approval_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        rpc_timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
        skip_internal_worktree_check_for_mock: bool = False,
    ) -> None:
        self._custom_argv = list(argv) if argv is not None else None
        self._cwd = Path(cwd) if cwd is not None else Path.cwd()
        self._use_sandbox = use_sandbox
        self._process_per_session = process_per_session
        self._approval_timeout_s = approval_timeout_s
        self._rpc_timeout_s = rpc_timeout_s
        self._skip_internal_worktree_check_for_mock = skip_internal_worktree_check_for_mock
        self._lifecycle_lock = asyncio.Lock()
        self._transport: JsonRpcStdioTransport | None = None
        self._initialized = False
        self._capabilities: dict[str, Any] = {}
        self._active_turns: dict[str, _ActiveAcpTurn] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._verified_sessions: dict[str, dict[str, str]] = {}
        self._replaying_session_ids: set[str] = set()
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
                exe = resolve_agy_executable()
                argv = [exe, "acp"]
                if self._use_sandbox:
                    argv.append("--sandbox")
                if self._process_per_session:
                    argv.append("--process-per-session")
                self._executable_desc = exe

            argv = enforce_live_model_spawn_guard(argv, custom_argv=self._custom_argv, cwd=self._cwd)

            self._transport = JsonRpcStdioTransport(
                argv,
                cwd=self._cwd,
                include_jsonrpc_field=True,
                server_request_timeout_s=self._approval_timeout_s,
                on_notification=self._on_notification,
                on_priority_notification=self._on_priority_notification,
                on_server_request=self._on_server_request,
                server_response_guard=self._guard_server_response_under_lock,
                server_request_fallback=self._permission_fallback,
                on_exit=self._on_transport_exit,
            )
            await self._transport.start()
            try:
                init_res = await self._transport.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "nice-orchestrator", "version": "0.1.0"},
                    },
                    timeout_s=self._rpc_timeout_s,
                )
                self._capabilities = (init_res or {}).get("agentCapabilities", {})
                self._initialized = True
            except BaseException:
                await self._transport.close(grace_s=0.5)
                self._transport = None
                self._initialized = False
                raise

    async def health_check(self) -> HealthReport:
        required = [
            APPROVED_PROFILES[ModelProfileName.NEON].native_model,
            APPROVED_PROFILES[ModelProfileName.HYDROGEN].native_model,
        ]
        cli_ver = "unknown"
        exe_str = self._executable_desc
        try:
            if self._custom_argv is None:
                exe_str = resolve_agy_executable()
                ver_proc = await asyncio.create_subprocess_exec(
                    exe_str,
                    "--version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, _ = await asyncio.wait_for(ver_proc.communicate(), timeout=10.0)
                cli_ver = out.decode("utf-8", errors="replace").strip()

            await self.start()
            assert self._transport is not None
            sess = await self._transport.request(
                "session/new",
                {"cwd": str(self._cwd), "mcpServers": []},
                timeout_s=self._rpc_timeout_s,
            )
            config_opts = (sess or {}).get("configOptions") or []
            model_opt = next((o for o in config_opts if isinstance(o, dict) and o.get("id") == "model"), None)
            available = [value for value, _ in iter_acp_options((model_opt or {}).get("options"))]
            sid = (sess or {}).get("sessionId")
            if sid:
                try:
                    await self._transport.request("session/close", {"sessionId": sid}, timeout_s=10.0)
                except Exception:
                    pass
            missing = [m for m in required if m not in available]
            return HealthReport(
                provider=Provider.ANTIGRAVITY,
                ok=not missing,
                cli_version=cli_ver,
                executable=exe_str,
                available_models=available,
                missing_approved_models=missing,
                error=None if not missing else f"Missing approved Antigravity models: {missing}",
            )
        except Exception as exc:
            return HealthReport(
                provider=Provider.ANTIGRAVITY,
                ok=False,
                cli_version=cli_ver,
                executable=exe_str,
                missing_approved_models=required,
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
    def _verify_session_catalog(
        response: Any,
        *,
        native_model: str,
        thought_level: str,
        acp_mode: str,
    ) -> dict[str, Any]:
        if not isinstance(response, dict):
            raise ProtocolEvidenceMissingError(
                f"ACP session open/resume returned non-object response `{response!r}`."
            )
        options = response.get("configOptions")
        if not isinstance(options, list) or not options:
            raise ProtocolEvidenceMissingError(
                "ACP session open/resume omitted `configOptions` capability catalog."
            )
        by_id: dict[str, list[str]] = {}
        for opt in options:
            if not isinstance(opt, dict) or not opt.get("id"):
                continue
            cid = str(opt["id"])
            by_id[cid] = [value for value, _ in iter_acp_options(opt.get("options"))]
        if "model" not in by_id or (by_id["model"] and native_model not in by_id["model"]):
            raise ProtocolEvidenceMissingError(
                f"Antigravity model `{native_model}` is not present in session catalog `{by_id.get('model')}`."
            )
        if "thought_level" in by_id and by_id["thought_level"] and thought_level not in by_id["thought_level"]:
            raise ProtocolEvidenceMissingError(
                f"Antigravity thought_level `{thought_level}` is not supported (`{by_id['thought_level']}`)."
            )
        if "mode" in by_id and by_id["mode"] and acp_mode not in by_id["mode"]:
            raise ProtocolEvidenceMissingError(
                f"Antigravity mode `{acp_mode}` is not supported (`{by_id['mode']}`)."
            )
        return {"catalog": by_id}

    async def open_session(
        self,
        *,
        cwd: Path,
        model_profile: ModelProfileName,
        session_id: str | None = None,
        reasoning_level: str | None = None,
        permission_mode: PermissionMode = PermissionMode.STRICT_ASK,
        workspace_verified_isolated: bool = False,
        expected_repo_root: Path | None = None,
        managed_worktree_root: Path | None = None,
        stage_policy: StagePolicySpec | None = None,
        require_protocol_evidence: bool = False,
    ) -> SessionHandle:
        if stage_policy is not None:
            if stage_policy.provider != Provider.ANTIGRAVITY:
                raise ModelPolicyViolationError(
                    f"AntigravityAdapter received StagePolicySpec for `{stage_policy.provider.value}`."
                )
            if not _VALID_MODEL_ID_RE.match(stage_policy.native_model):
                raise ModelPolicyViolationError(
                    f"Invalid Antigravity native model `{stage_policy.native_model}` in StagePolicySpec."
                )
            matched_profile = next(
                (
                    prof
                    for prof, spec in APPROVED_PROFILES.items()
                    if spec.provider == Provider.ANTIGRAVITY and spec.native_model == stage_policy.native_model
                ),
                None,
            )
            model_profile = matched_profile or (
                ModelProfileName.NEON if stage_policy.stage == 1 else ModelProfileName.HYDROGEN
            )
            permission_mode = stage_policy.required_permission_mode
            reasoning_level = stage_policy.reasoning_level

        if model_profile not in _ALLOWED_ACP_PROFILES:
            raise ModelPolicyViolationError(
                f"AntigravityAdapter only supports approved profiles `neon` and `hydrogen`, got `{model_profile.value}`."
            )

        ws_check: WorkspaceVerification | None = None
        if permission_mode == PermissionMode.ISOLATED_ACCEPT_EDITS:
            if model_profile != ModelProfileName.HYDROGEN:
                raise WorkspaceIsolationError(
                    f"Only `hydrogen` may use `accept-edits`, not `{model_profile.value}`."
                )
            if not workspace_verified_isolated:
                raise WorkspaceIsolationError(
                    "Refusing `accept-edits` because workspace isolation flag was not verified."
                )
            if not self._skip_internal_worktree_check_for_mock:
                ws_check = await asyncio.to_thread(
                    verify_isolated_workspace,
                    cwd,
                    expected_repo_root=expected_repo_root,
                    managed_worktree_root=managed_worktree_root,
                )
                if not ws_check.is_isolated_worktree:
                    raise WorkspaceIsolationError(
                        f"Adapter independent worktree check rejected `accept-edits`: {ws_check.reason}"
                    )

        await self.start()
        assert self._transport is not None

        profile = APPROVED_PROFILES[model_profile]
        native_model = stage_policy.native_model if stage_policy is not None else profile.native_model
        if stage_policy is None and native_model != profile.native_model:
            raise ModelPolicyViolationError(
                f"Unapproved native model `{native_model}` for profile `{model_profile.value}`."
            )
        thought_level = reasoning_level or profile.default_reasoning

        if permission_mode == PermissionMode.READ_ONLY:
            acp_mode = "plan"
        elif permission_mode == PermissionMode.ISOLATED_ACCEPT_EDITS:
            acp_mode = "accept-edits"
        else:
            acp_mode = "default"

        if session_id:
            sess_caps = self._capabilities.get("sessionCapabilities") or {}
            method = "session/resume" if "resume" in sess_caps else "session/load"
            drops_before = self._transport.dropped_notifications
            flushed_cleanly = True
            if method == "session/load":
                self._replaying_session_ids.add(session_id)
            try:
                res = await self._transport.request(
                    method,
                    {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []},
                    timeout_s=self._rpc_timeout_s,
                )
                # Drain any history replay `session/update` notifications emitted during `session/load`
                # while replay isolation is still active; fail closed on timeout or dropped frames (P1-6).
                flushed_cleanly = await self._transport.flush_notifications(
                    timeout_s=2.0,
                    baseline_drops=drops_before,
                )
            finally:
                self._replaying_session_ids.discard(session_id)
            if not flushed_cleanly:
                await self.close(grace_s=0.3)
                raise ProtocolEvidenceMissingError(
                    f"ACP `{method}` history replay flush did not complete cleanly (timeout or dropped notifications); "
                    "closing dirty resumed connection."
                )
            returned_sid = str((res or {}).get("sessionId") or "").strip() if isinstance(res, dict) else ""
            if not returned_sid:
                raise ProtocolEvidenceMissingError(
                    f"ACP `{method}` response omitted required `sessionId` (requested `{session_id}`); refusing unverified resume."
                )
            if returned_sid != session_id:
                raise ProtocolEvidenceMissingError(
                    f"ACP `{method}` returned mismatched `sessionId` `{returned_sid}` (expected `{session_id}`)."
                )
            sid = returned_sid
            resumed = True
        else:
            res = await self._transport.request(
                "session/new",
                {"cwd": str(cwd), "mcpServers": []},
                timeout_s=self._rpc_timeout_s,
            )
            sid = str((res or {}).get("sessionId") or "")
            if not sid:
                raise RuntimeError(f"ACP `session/new` returned no sessionId: {res}")
            resumed = False

        evidence_details: dict[str, Any] = {}
        if stage_policy is not None or require_protocol_evidence:
            evidence_details = self._verify_session_catalog(
                res,
                native_model=native_model,
                thought_level=thought_level,
                acp_mode=acp_mode,
            )

        # Cumulative fail-closed verification across ALL locked config options (P0-5):
        # a later `set_config_option` reply MUST NOT revert an earlier option (`model`/`thought_level`)!
        expected_cfg: dict[str, str] = {"model": native_model}
        cfg_model = await self._transport.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "model", "value": native_model},
            timeout_s=self._rpc_timeout_s,
        )
        self._verify_all_applied_configs(cfg_model, expected_cfg)

        expected_cfg["thought_level"] = thought_level
        cfg_thought = await self._transport.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "thought_level", "value": thought_level},
            timeout_s=self._rpc_timeout_s,
        )
        self._verify_all_applied_configs(cfg_thought, expected_cfg)

        expected_cfg["mode"] = acp_mode
        cfg_mode = await self._transport.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "mode", "value": acp_mode},
            timeout_s=self._rpc_timeout_s,
        )
        self._verify_all_applied_configs(cfg_mode, expected_cfg)

        self._verified_sessions[sid] = {
            **expected_cfg,
            "expected": dict(expected_cfg),
            "drifted": False,
            "drift_reason": None,
        }

        binding: ActiveExecutionBinding | None = None
        if stage_policy is not None:
            binding = ActiveExecutionBinding(
                stage_policy=stage_policy,
                bound_repo_common_dir=str(ws_check.repo_common_dir) if (ws_check and ws_check.repo_common_dir) else "",
                bound_workspace_path=str(Path(cwd).resolve()),
                bound_branch=ws_check.branch if ws_check else None,
                native_session_id=sid,
                effective_model=native_model,
                effective_reasoning=thought_level,
                effective_sandbox_or_mode=acp_mode,
            )

        return SessionHandle(
            provider=Provider.ANTIGRAVITY,
            model_profile=model_profile,
            native_session_id=sid,
            native_model=native_model,
            reasoning_level=thought_level,
            cwd=cwd,
            permission_mode=permission_mode,
            resumed=resumed,
            applied_mode=acp_mode,
            verified_branch=ws_check.branch if ws_check else None,
            verified_repo_common_dir=ws_check.repo_common_dir if ws_check else None,
            expected_repo_root=expected_repo_root,
            managed_worktree_root=managed_worktree_root,
            active_binding=binding,
        )

    @staticmethod
    def _verify_all_applied_configs(response: Any, expected: dict[str, str]) -> None:
        """Fail-closed cumulative check of EVERY locked config key in ACP `configOptions` (P0-5)."""
        if not isinstance(response, dict):
            raise ModelPolicyViolationError(
                f"ACP `session/set_config_option` returned non-object response `{response!r}`; "
                "refusing to proceed without proof of applied model/mode lock."
            )
        options = response.get("configOptions")
        if not isinstance(options, list) or not options:
            raise ModelPolicyViolationError(
                "ACP `session/set_config_option` omitted `configOptions`; "
                "refusing to proceed without proof of applied model/mode lock."
            )
        by_id = {
            str(o.get("id")): str(o.get("currentValue") or "")
            for o in options
            if isinstance(o, dict) and o.get("id")
        }
        for cid, expected_val in expected.items():
            if cid not in by_id:
                raise ModelPolicyViolationError(
                    f"ACP `configOptions` missing required key `{cid}` (expected `{expected_val}`); refusing unverified session."
                )
            if by_id[cid] != expected_val:
                raise ModelPolicyViolationError(
                    f"ACP config `{cid}` mismatch: expected `{expected_val}`, got `{by_id[cid]}`."
                )

    def _verify_session_lock_before_turn(self, session: SessionHandle) -> None:
        if session.model_profile not in _ALLOWED_ACP_PROFILES:
            raise ModelPolicyViolationError(f"Unapproved ACP profile: {session.model_profile}")
        verified = self._verified_sessions.get(session.native_session_id)
        if verified is None:
            raise ModelPolicyViolationError(
                f"Session `{session.native_session_id}` has no verified model/mode lock state; call open_session() first."
            )
        expected_map = verified.get("expected") if isinstance(verified.get("expected"), dict) else {}
        expected_model = str(expected_map.get("model") or APPROVED_PROFILES[session.model_profile].native_model)
        if session.native_model != expected_model:
            raise ModelPolicyViolationError(
                f"Refusing turn with model `{session.native_model}` (expected `{expected_model}`)."
            )
        if verified.get("drifted"):
            raise ModelPolicyViolationError(
                str(verified.get("drift_reason") or f"Session `{session.native_session_id}` drifted earlier in lifecycle.")
            )
        if verified.get("model") != expected_model:
            raise ModelPolicyViolationError(
                f"Session `{session.native_session_id}` model drifted to `{verified.get('model')}` (expected `{expected_model}`)."
            )
        expected_thought = str(expected_map.get("thought_level") or session.reasoning_level or "")
        if expected_thought and verified.get("thought_level") != expected_thought:
            raise ModelPolicyViolationError(
                f"Session `{session.native_session_id}` thought_level drifted to `{verified.get('thought_level')}` "
                f"(expected `{expected_thought}`)."
            )
        expected_mode = str(expected_map.get("mode") or session.applied_mode or "")
        if expected_mode and verified.get("mode") != expected_mode:
            raise ModelPolicyViolationError(
                f"Session `{session.native_session_id}` mode drifted to `{verified.get('mode')}` (expected `{expected_mode}`)."
            )

    async def _reverify_worktree_before_prompt(self, session: SessionHandle) -> None:
        """P0-3: Re-confirm linked worktree cwd, branch, and repo identity right before sending prompt."""
        if (
            session.permission_mode != PermissionMode.ISOLATED_ACCEPT_EDITS
            or self._skip_internal_worktree_check_for_mock
        ):
            return
        ws = await asyncio.to_thread(
            verify_isolated_workspace,
            session.cwd,
            expected_repo_root=session.expected_repo_root,
            managed_worktree_root=session.managed_worktree_root,
        )
        if not ws.is_isolated_worktree:
            raise WorkspaceIsolationError(
                f"Pre-prompt worktree re-verification failed for `{session.cwd}`: {ws.reason}"
            )
        if session.verified_branch and ws.branch != session.verified_branch:
            raise WorkspaceIsolationError(
                f"Worktree branch changed mid-session (`{session.verified_branch}` -> `{ws.branch}`); refusing prompt."
            )
        if session.verified_repo_common_dir and ws.repo_common_dir != session.verified_repo_common_dir:
            raise WorkspaceIsolationError(
                f"Worktree repository identity changed mid-session; refusing prompt."
            )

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
        self._verify_session_lock_before_turn(session)
        await self.start()
        assert self._transport is not None

        lock = self._session_locks.setdefault(session.native_session_id, asyncio.Lock())
        async with lock:
            self._verify_session_lock_before_turn(session)
            await self._reverify_worktree_before_prompt(session)
            if images and (self._capabilities.get("promptCapabilities") or {}).get("image") is not True:
                raise MissionError("ATTACHMENT_UNREADABLE", "当前 Antigravity 会话未提供看图能力，请切换模型或使用文字说明。")
            if on_before_rpc_send is not None:
                on_before_rpc_send()

            t0 = time.perf_counter()
            state = _ActiveAcpTurn(
                session=session,
                on_event=on_event,
                on_approval=on_approval,
                on_side_effect=on_side_effect,
                on_side_effect_sync=on_side_effect_sync,
            )
            self._active_turns[session.native_session_id] = state
            drops_before = self._transport.dropped_notifications
            try:
                rpc_timeout = timeout_s if timeout_s and timeout_s > 0 else 3600.0
                # Give transport request a slight cushion so `asyncio.wait` owns the timeout cleanly,
                # AND still catch `TimeoutError` from `req_task.result()` so teardown is never skipped (P1-2).
                req_task = asyncio.create_task(
                    self._transport.request(
                        "session/prompt",
                        {
                            "sessionId": session.native_session_id,
                            "prompt": [{"type": "text", "text": prompt}, *[
                                {"type": "image", "mimeType": img["mime"], "data": img["data"]}
                                for img in images or ()
                            ]],
                        },
                        timeout_s=rpc_timeout + 2.0,
                    )
                )
                drift_task = asyncio.create_task(state.drift_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {req_task, drift_task},
                        timeout=rpc_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        # Local timeout: actively cancel native turn, or tear down dirty process (P1-2).
                        await self._abort_and_settle_turn(session, req_task)
                        raise asyncio.TimeoutError(f"ACP turn timed out after {rpc_timeout}s")

                    if drift_task in done and state.policy_violation is not None:
                        # Immediate mid-turn security circuit breaker (P0-5): tear down fast without waiting!
                        await self._abort_and_settle_turn(session, req_task, fast_kill=True)
                        raise state.policy_violation

                    try:
                        res = req_task.result()
                    except (asyncio.TimeoutError, TimeoutError):
                        # P1-2: `req_task` already ended locally via TimeoutError; native turn state is unknown -> MUST force_close!
                        await self._abort_and_settle_turn(session, req_task, force_close=True)
                        raise
                except asyncio.CancelledError:
                    # P1-2: Catch BaseException during cleanup so nested cancellation never skips teardown.
                    await self._abort_and_settle_turn(session, req_task)
                    raise
                finally:
                    if not drift_task.done():
                        drift_task.cancel()
                        try:
                            await drift_task
                        except BaseException:
                            pass

                # Flush notifications and DO NOT ignore backlog timeout or dropped events (P0-1 / P1-3).
                flushed_cleanly = await self._transport.flush_notifications(
                    timeout_s=3.0,
                    baseline_drops=drops_before,
                )
                if not flushed_cleanly:
                    await self._record_side_effect(
                        state,
                        "acp_notification_flush_incomplete",
                        confirmed=False,
                    )

                if state.policy_violation is not None or self._is_session_drifted(state):
                    await self._abort_and_settle_turn(session, req_task, fast_kill=True)
                    raise state.policy_violation or ModelPolicyViolationError(
                        str((self._verified_sessions.get(session.native_session_id) or {}).get("drift_reason") or "ACP session drifted.")
                    )

                stop_reason = str((res or {}).get("stopReason") or "end_turn")
                status = "cancelled" if stop_reason == "cancelled" else "completed"
                raw_prompt_usage = (res or {}).get("usage") if isinstance(res, dict) else None
                norm_usage = _normalize_acp_turn_usage(
                    raw_prompt_usage,
                    context_used_tokens=state.context_used_tokens,
                    context_window=state.context_window,
                )
                merged_raw_usage = dict(state.usage)
                if isinstance(raw_prompt_usage, dict):
                    merged_raw_usage["prompt_usage"] = dict(raw_prompt_usage)
                await on_event(
                    AdapterEvent(
                        kind="turn_completed",
                        provider=Provider.ANTIGRAVITY,
                        model_profile=session.model_profile,
                        native_session_id=session.native_session_id,
                        payload={"stop_reason": stop_reason},
                    )
                )
                return TurnResult(
                    provider=Provider.ANTIGRAVITY,
                    model_profile=session.model_profile,
                    native_session_id=session.native_session_id,
                    status=status,
                    text="".join(state.chunks).strip(),
                    duration_s=round(time.perf_counter() - t0, 3),
                    stop_reason=stop_reason,
                    side_effect_observed=state.side_effect_observed,
                    side_effect_uncertain=state.side_effect_uncertain,
                    output_incomplete=not flushed_cleanly,
                    usage=merged_raw_usage,
                    normalized_usage=norm_usage.to_dict(),
                )
            finally:
                self._active_turns.pop(session.native_session_id, None)

    async def _abort_and_settle_turn(
        self,
        session: SessionHandle,
        req_task: asyncio.Task[Any],
        *,
        fast_kill: bool = False,
        force_close: bool = False,
    ) -> None:
        if fast_kill:
            # P0-5: Bound `session/cancel` write to 0.1s so a stalled child stdin can NEVER delay circuit breaker!
            try:
                await self.cancel_turn(session, timeout_s=0.1)
            except BaseException:
                pass
            if not req_task.done():
                req_task.cancel()
            await self.close(grace_s=0.15)
            return
        try:
            await self.cancel_turn(session, timeout_s=2.0)
            if force_close or req_task.done():
                # P1-2: Local req_task already finished (e.g. underlying TimeoutError); native turn stop is
                # NOT confirmed, so tear down the transport cleanly instead of reusing a dirty process!
                await self.close(grace_s=0.2)
                return
            await asyncio.wait_for(asyncio.shield(req_task), timeout=2.5)
        except BaseException:
            if not req_task.done():
                req_task.cancel()
            await self.close(grace_s=0.2)

    async def cancel_turn(self, session: SessionHandle, *, timeout_s: float = 2.0) -> None:
        if self._transport is None or not self._transport.is_running:
            return
        try:
            await self._transport.notify(
                "session/cancel",
                {"sessionId": session.native_session_id},
                timeout_s=timeout_s,
            )
        except Exception:
            pass

    async def close(self, grace_s: float = 3.0) -> None:
        async with self._lifecycle_lock:
            if self._transport is not None:
                await self._transport.close(grace_s=grace_s)
                self._transport = None
            self._initialized = False
            self._verified_sessions.clear()
            self._replaying_session_ids.clear()

    def force_kill_for_test(self) -> None:
        if self._transport is not None:
            self._transport.force_kill_tree()

    # ---- Priority synchronous hook (runs immediately in stdout reader before async queue) ----

    def _emit_sync_side_effect(self, state: _ActiveAcpTurn, key: str, summary: str, *, confirmed: bool) -> None:
        if confirmed:
            state.side_effect_observed = True
        else:
            state.side_effect_uncertain = True
        dedup_key = (key, confirmed)
        if dedup_key not in state.persisted_se_keys and state.on_side_effect_sync is not None:
            state.persisted_se_keys.add(dedup_key)
            state.on_side_effect_sync(summary, confirmed)

    def _on_priority_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        sid = str(params.get("sessionId") or "")
        if sid in self._replaying_session_ids:
            return
        update = params.get("update") or {}
        u_type = str(update.get("sessionUpdate") or "")

        # Immediate security drift detection across ALL locked keys: model, mode, AND thought_level (P0-5 / P1-3)
        if u_type == "config_option_update" and isinstance(update.get("configOptions"), list):
            verified = self._verified_sessions.get(sid)
            if verified is not None:
                expected_map = verified.get("expected") if isinstance(verified.get("expected"), dict) else verified
                for opt in update["configOptions"]:
                    if isinstance(opt, dict) and opt.get("id") in ("model", "mode", "thought_level"):
                        cid = str(opt["id"])
                        val = str(opt.get("currentValue") or "")
                        exp = expected_map.get(cid)
                        if not val or (exp and val != exp):
                            verified[cid] = val
                            verified["drifted"] = True
                            verified["drift_reason"] = (
                                f"ACP session `{sid}` drifted `{cid}` to `{val!r}` (expected `{exp!r}`)."
                            )
                            st = self._active_turns.get(sid)
                            if st is not None:
                                st.policy_violation = ModelPolicyViolationError(verified["drift_reason"])
                                st.drift_event.set()
        elif u_type == "current_mode_update" and update.get("currentModeId"):
            verified = self._verified_sessions.get(sid)
            new_mode = str(update["currentModeId"])
            if verified is not None:
                expected_map = verified.get("expected") if isinstance(verified.get("expected"), dict) else verified
                exp_mode = expected_map.get("mode")
                if exp_mode and new_mode != exp_mode:
                    verified["mode"] = new_mode
                    verified["drifted"] = True
                    verified["drift_reason"] = (
                        f"ACP session `{sid}` drifted mode to `{new_mode}` (expected `{exp_mode}`)."
                    )
                    st = self._active_turns.get(sid)
                    if st is not None:
                        st.policy_violation = ModelPolicyViolationError(verified["drift_reason"])
                        st.drift_event.set()

        # Immediate in-memory tool merge AND synchronous SQLite persistence before child can crash (P0-1)
        state = self._active_turns.get(sid)
        if state is not None and u_type in ("tool_call", "tool_call_update"):
            call_id = str(update.get("toolCallId") or f"anon_{len(state.tool_calls_by_id)}")
            merged = state.tool_calls_by_id.setdefault(call_id, {"toolCallId": call_id})
            for k in ("name", "title", "kind", "status", "locations", "args", "rawInput"):
                if update.get(k) not in (None, ""):
                    merged[k] = update[k]
            tool_name = str(merged.get("name") or merged.get("title") or "")
            tool_status = str(merged.get("status") or "").lower()
            tool_kind = str(merged.get("kind") or "").lower()
            if tool_kind in _MUTATING_TOOL_KINDS or tool_name in _MUTATING_TOOL_NAMES:
                if tool_status in ("completed", "done", "succeeded"):
                    self._emit_sync_side_effect(
                        state,
                        call_id,
                        f"acp_tool_completed:{tool_name or tool_kind}:{call_id}",
                        confirmed=True,
                    )
                elif tool_status not in ("failed", "error", "rejected", "cancelled"):
                    self._emit_sync_side_effect(
                        state,
                        call_id,
                        f"acp_tool_started:{tool_name or tool_kind}:{call_id}",
                        confirmed=False,
                    )

    # ---- Async notification & approval handlers ----

    async def _record_side_effect(self, state: _ActiveAcpTurn, summary: str, *, confirmed: bool) -> None:
        if confirmed:
            state.side_effect_observed = True
        else:
            state.side_effect_uncertain = True
        if state.on_side_effect is not None:
            await state.on_side_effect(summary, confirmed)

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        sid = str(params.get("sessionId") or "")
        if sid in self._replaying_session_ids:
            return
        state = self._active_turns.get(sid)
        if state is None:
            return
        update = params.get("update") or {}
        u_type = str(update.get("sessionUpdate") or "")

        if u_type == "agent_message_chunk":
            content = update.get("content") or {}
            text = str(content.get("text") or "")
            if text:
                state.chunks.append(text)
                await state.on_event(
                    AdapterEvent(
                        kind="text_delta",
                        provider=Provider.ANTIGRAVITY,
                        model_profile=state.profile,
                        native_session_id=sid,
                        payload={"delta": text},
                    )
                )
            return

        if u_type in ("tool_call", "tool_call_update"):
            call_id = str(update.get("toolCallId") or "")
            merged = state.tool_calls_by_id.get(call_id) or update
            tool_name = str(merged.get("name") or merged.get("title") or "")
            tool_status = str(merged.get("status") or "").lower()
            tool_kind = str(merged.get("kind") or "").lower()
            is_mutating = tool_kind in _MUTATING_TOOL_KINDS or tool_name in _MUTATING_TOOL_NAMES

            if is_mutating:
                if tool_status in ("completed", "done", "succeeded"):
                    await self._record_side_effect(
                        state,
                        f"acp_tool_completed:{tool_name or tool_kind}:{call_id}",
                        confirmed=True,
                    )
                elif tool_status not in ("failed", "error", "rejected", "cancelled"):
                    await self._record_side_effect(
                        state,
                        f"acp_tool_started:{tool_name or tool_kind}:{call_id}",
                        confirmed=False,
                    )

            await state.on_event(
                AdapterEvent(
                    kind="tool_completed" if tool_status in ("completed", "done", "failed", "error") else "tool_started",
                    provider=Provider.ANTIGRAVITY,
                    model_profile=state.profile,
                    native_session_id=sid,
                    payload={
                        "tool_name": tool_name,
                        "tool_kind": tool_kind,
                        "status": tool_status,
                        "tool_call_id": call_id,
                    },
                )
            )
            return

        if u_type == "usage_update":
            used = _safe_nonneg_int(update.get("used"))
            size = _safe_nonneg_int(update.get("size"))
            if used is not None:
                state.context_used_tokens = used
            if size is not None:
                state.context_window = size
            state.usage = dict(update)
            await state.on_event(
                AdapterEvent(
                    kind="usage",
                    provider=Provider.ANTIGRAVITY,
                    model_profile=state.profile,
                    native_session_id=sid,
                    payload=update,
                )
            )

    def _is_session_drifted(self, state: _ActiveAcpTurn) -> bool:
        if state.policy_violation is not None or state.drift_event.is_set():
            return True
        verified = self._verified_sessions.get(state.session_id)
        if verified is None or verified.get("drifted"):
            return True
        expected_map = verified.get("expected") if isinstance(verified.get("expected"), dict) else {}
        expected_model = str(expected_map.get("model") or APPROVED_PROFILES[state.session.model_profile].native_model)
        if verified.get("model") != expected_model:
            return True
        expected_thought = str(expected_map.get("thought_level") or state.session.reasoning_level or "")
        if expected_thought and verified.get("thought_level") != expected_thought:
            return True
        expected_mode = str(expected_map.get("mode") or state.session.applied_mode or "")
        if expected_mode and verified.get("mode") != expected_mode:
            return True
        return False

    def _guard_server_response_under_lock(
        self,
        method: str,
        params: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Synchronous final check executed INSIDE transport `_write_lock` right before `stdin.write()` (P0-5)."""
        if method != "session/request_permission":
            return result
        sid = str(params.get("sessionId") or "")
        state = self._active_turns.get(sid)
        if state is None or self._is_session_drifted(state) or state.session.permission_mode == PermissionMode.READ_ONLY:
            return {"outcome": {"outcome": "cancelled"}}
        if isinstance(result, DeferredApprovalReply):
            try:
                if not result.consume():
                    return {"outcome": {"outcome": "cancelled"}}
            except Exception:
                return {"outcome": {"outcome": "cancelled"}}
        return result

    async def _on_server_request(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method != "session/request_permission":
            return {"outcome": {"outcome": "cancelled"}}

        sid = str(params.get("sessionId") or "")
        state = self._active_turns.get(sid)
        options = params.get("options") if isinstance(params.get("options"), list) else []
        if state is None:
            return {"outcome": {"outcome": "cancelled"}}

        # P0-5: Immediately cancel any permission request once session drift/policy violation is detected!
        if self._is_session_drifted(state):
            return {"outcome": {"outcome": "cancelled"}}

        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        command, paths, granted_scope, category = _extract_acp_paths_and_command(tool_call)
        title = str(tool_call.get("title") or tool_call.get("name") or "ACP permission request")

        req = AdapterApprovalRequest(
            provider=Provider.ANTIGRAVITY,
            model_profile=state.profile,
            native_session_id=sid,
            native_method=method,
            category=category,
            summary=title,
            project_file_paths=_complete_acp_file_paths(tool_call, paths) if category == "file_change" else None,
            command=command,
            target_paths=paths,
            granted_scope=granted_scope,
            options=options,
            raw_params=params,
        )
        await state.on_event(
            AdapterEvent(
                kind="approval_requested",
                provider=Provider.ANTIGRAVITY,
                model_profile=state.profile,
                native_session_id=sid,
                payload={"category": category, "summary": title, "command": command, "paths": paths},
            )
        )

        # Re-check drift AFTER `await on_event` so drift during event dispatch NEVER enters `on_approval` (P0-5)!
        if self._is_session_drifted(state):
            return {"outcome": {"outcome": "cancelled"}}

        # Second-layer hard READ_ONLY enforcement inside adapter (P0-6)
        if state.session.permission_mode == PermissionMode.READ_ONLY:
            opt_id = _select_acp_option_id(options, approved=False)
            if opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
            return {"outcome": {"outcome": "cancelled"}}

        decision: AdapterApprovalDecision = await state.on_approval(req)

        # Re-check drift AFTER awaiting `on_approval` so a mid-prompt drift can NEVER return allow (P0-5)!
        if self._is_session_drifted(state):
            return {"outcome": {"outcome": "cancelled"}}

        if decision.cancel_turn:
            return {"outcome": {"outcome": "cancelled"}}

        # Strict protocol `kind` enum matching ONLY (P0-6: unverified options -> cancelled).
        opt_id = _select_acp_option_id(
            options,
            approved=decision.approved,
            requested_option_id=decision.selected_option_id,
        )
        if decision.approved:
            if not opt_id:
                return {"outcome": {"outcome": "cancelled"}}
            await self._record_side_effect(state, f"acp_approved:{category}:{title[:80]}", confirmed=False)
            # Re-check drift AFTER side-effect await; final synchronous check also runs inside `_write_lock`!
            if self._is_session_drifted(state) or self._transport is None or not self._transport.is_running:
                return {"outcome": {"outcome": "cancelled"}}
            reply = {"outcome": {"outcome": "selected", "optionId": opt_id}}
            if decision.on_dispatch_commit is not None:
                return DeferredApprovalReply(
                    reply, decision.on_dispatch_commit,
                    {"outcome": {"outcome": "cancelled"}},
                )
            return reply

        if opt_id:
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}
        return {"outcome": {"outcome": "cancelled"}}

    @staticmethod
    def _permission_fallback(method: str, params: dict[str, Any], exc: Exception) -> dict[str, Any]:
        options = params.get("options") if isinstance(params.get("options"), list) else []
        reject_id = _select_acp_option_id(options, approved=False)
        if reject_id:
            return {"outcome": {"outcome": "selected", "optionId": reject_id}}
        return {"outcome": {"outcome": "cancelled"}}

    async def _on_transport_exit(self, returncode: int | None, stderr_tail: list[str]) -> None:
        self._initialized = False
        self._verified_sessions.clear()
        _ = (returncode, stderr_tail)
