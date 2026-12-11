"""ACP v1 adapter for catalog-driven providers. One process is owned by one task."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Callable, Sequence

from nice.adapters.base import (
    AdapterApprovalRequest, AdapterEvent, ApprovalCallback, DeferredApprovalReply, EventCallback,
    HealthReport, ModelPolicyViolationError, SessionHandle, SideEffectCallback, SyncSideEffectCallback,
    TurnResult, WorkspaceIsolationError, enforce_live_model_spawn_guard,
)
from nice.adapters.jsonrpc import JsonRpcStdioTransport
from nice.config import DEFAULT_APPROVAL_TIMEOUT_S, DEFAULT_RPC_TIMEOUT_S, DEFAULT_TURN_TIMEOUT_S, ModelProfileName, PermissionMode, Provider
from nice.core.models import ActiveExecutionBinding, NormalizedUsage, ObservationKind, StagePolicySpec
from nice.core.workspace import verify_isolated_workspace
from nice.runtime.process import get_process_create_time_ns

_MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,80}")
_READ_MODES = ("plan", "read-only", "readonly", "ask")
_WRITE_MODES = ("default", "build", "code", "workspace-write", "agent")
_FILE_TOOLS = frozenset("write_file edit_file write_to_file replace_file_content multi_replace_file_content delete_file edit write patch apply_patch multiedit create_file str_replace_editor".split())
_SHELL_TOOLS = frozenset(("run_command", "shell", "bash", "execute"))
_DENIED = {"outcome": {"outcome": "cancelled"}}


@dataclass(frozen=True)
class AcpDialect:
    provider: Provider
    resolve_default_argv: Callable[[], list[str]]
    decode_model_id: Callable[[str], str] = str
    full_config_snapshots: bool = False


@dataclass
class _Choice:
    key: str
    current: str
    values: dict[str, str]
    legacy: bool = False


def _entries(items):
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("options"), list):
            yield from _entries(item["options"])
        elif isinstance(item.get("value"), str):
            yield item["value"], str(item.get("name") or item["value"])


def _choices(response):
    found = {}
    for opt in response.get("configOptions") or []:
        if not isinstance(opt, dict) or not isinstance(opt.get("id"), str):
            continue
        key = opt["id"]
        category = opt.get("category")
        role = ("reasoning" if category == "thought_level" or key in ("thought_level", "reasoning_effort", "reasoning", "effort")
                else category if category in ("model", "mode") else key)
        found[role] = _Choice(key, str(opt.get("currentValue") or ""), dict(_entries(opt.get("options"))))
    for role, legacy, key in (("model", "models", "Model"), ("mode", "modes", "Mode")):
        data = response.get(legacy)
        if role not in found and isinstance(data, dict):
            values = {v[role + "Id"]: str(v.get("name") or v[role+"Id"]) for v in data.get("available"+key+"s", [])
                      if isinstance(v, dict) and isinstance(v.get(role+"Id"), str)}
            found[role] = _Choice(role, str(data.get("current"+key+"Id") or ""), values, True)
    return found


def _usage(raw):
    fields = {}
    for name, keys in {
        "input_tokens": ("inputTokens", "input_tokens"), "output_tokens": ("outputTokens", "output_tokens"),
        "total_tokens": ("totalTokens", "total_tokens"), "cached_input_tokens": ("cachedReadTokens", "cached_input_tokens"),
        "cache_write_tokens": ("cachedWriteTokens", "cache_write_tokens"), "reasoning_tokens": ("thoughtTokens", "reasoning_tokens"),
    }.items():
        for key in keys:
            value = raw.get(key)
            if type(value) is int and value >= 0:
                fields[name] = value
                break
    return NormalizedUsage(observation=ObservationKind.OBSERVED if fields else ObservationKind.UNKNOWN, **fields).to_dict()


def _permission_option(options, approved):
    # A provider's explicit kind is authoritative. Never infer approval from arbitrary text.
    ids = [opt.get("optionId") for opt in options]
    if not all(isinstance(ident, str) and ident for ident in ids) or len(ids) != len(set(ids)):
        return None  # A reply only carries the ID; duplicate IDs cannot identify the intended scope.
    for kind in (("allow_once",) if approved else ("reject_once", "reject_always")):
        for opt in options:
            if opt.get("kind") == kind and isinstance(opt.get("optionId"), str):
                return opt["optionId"]
    for opt in options:
        ident = opt.get("optionId")
        if "kind" not in opt and isinstance(ident, str):
            tags = {ident.lower(), str(opt.get("name") or "").lower()}
            if approved and (tags & {"once", "allow_once", "allow once"}) and not any("always" in tag for tag in tags):
                return ident
            if not approved and tags & {"reject", "reject_once", "deny", "cancel", "no"}:
                return ident
    return None


def _tool_details(tool):
    args = tool.get("args") or tool.get("rawInput") or {}
    args = args if isinstance(args, dict) else {}
    command = next((args[k] for k in ("command", "cmd", "CommandLine") if isinstance(args.get(k), str)), None)
    paths = [args[k] for k in ("path","filePath","file_path","target_path","AbsolutePath","Path","TargetFile") if isinstance(args.get(k), str)]
    for loc in tool.get("locations") or ():
        if isinstance(loc, dict):
            loc = loc.get("path") or loc.get("uri")
        if isinstance(loc, str) and loc not in paths:
            paths.append(loc)
    kind, name = str(tool.get("kind") or "").lower(), str(tool.get("name") or tool.get("title") or "").lower()
    category = ("command_execution" if command or kind == "execute" or name in _SHELL_TOOLS else
                "file_change" if kind in {"edit","delete","write","move"} or name in _FILE_TOOLS else "permissions")
    scope = [args[k] for k in ("grantRoot","root","directory") if isinstance(args.get(k), str)]
    return category, command, paths, scope


def _dsh_repo_inspection(session, tool):
    """Recognize a completed provider observation, never an authorization to execute.

    DSH labels its native PowerShell call as generic "other". Match only these literal
    foreground workspace-inspection forms; no PowerShell evaluation or path arguments.
    """
    if (session.provider != Provider.DEEPSEEK_HARNESS or session.permission_mode != PermissionMode.READ_ONLY
            or tool.get("kind") != "other" or tool.get("title") != "pwsh" or tool.get("name", "pwsh") != "pwsh"):
        return False
    args = tool.get("rawInput")
    if (not isinstance(args, dict) or set(args) - {"command", "description"} or "args" in tool
            or not isinstance(args.get("command"), str)):
        return False
    allowed = {"git -C . log --oneline -3", "git -C . status --short", "Get-ChildItem"}
    return all(part.strip(" \t") in allowed for part in args["command"].split(";"))


@dataclass
class _Turn:
    session: SessionHandle
    event: EventCallback
    approve: ApprovalCallback
    side: SideEffectCallback | None
    sync_side: SyncSideEffectCallback | None
    text: list[str] = field(default_factory=list)
    tools: dict = field(default_factory=dict)
    ambiguous_tool_ids: set[str] = field(default_factory=set)
    uncertain: bool = False
    observed: bool = False
    cancelling: bool = False
    violation: str = ""

    def emit(self, kind, **payload):
        return self.event(AdapterEvent(kind, self.session.provider, self.session.model_profile,
                                       self.session.native_session_id, payload))


class SimpleAcpAdapter:
    dialect: AcpDialect

    def __init__(self, *, argv: Sequence[str] | None = None, cwd=None, env=None,
                 rpc_timeout_s=DEFAULT_RPC_TIMEOUT_S, approval_timeout_s=DEFAULT_APPROVAL_TIMEOUT_S):
        self._argv = list(argv) if argv is not None else None
        self._cwd = Path(cwd or Path.cwd()).resolve()
        self._env = env
        self._rpc_timeout = rpc_timeout_s
        self._approval_timeout = approval_timeout_s
        self._transport = None
        self._init = {}
        self._sessions = {}
        self._expected = {}
        self._model_keys = {}
        self._session_violations = {}
        self._turns = {}

    @property
    def provider(self):
        return self.dialect.provider

    async def start(self):
        if self._transport and self._transport.is_running and self._init:
            return
        await self.close()
        if self._argv is None:
            enforce_live_model_spawn_guard((), custom_argv=None)
        argv = enforce_live_model_spawn_guard(self._argv if self._argv is not None else self.dialect.resolve_default_argv(),
                                             custom_argv=self._argv, cwd=self._cwd)
        self._transport = JsonRpcStdioTransport(argv, cwd=self._cwd, env=self._env, on_notification=self._notification,
            on_priority_notification=self._priority_update, on_server_request=self._permission,
            server_response_guard=self._guard_reply, server_request_fallback=lambda *_: _DENIED,
            server_request_timeout_s=self._approval_timeout)
        try:
            await self._transport.start()
            self._init = await self._request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                                            "clientInfo": {"name":"nice", "version":"1"}})
            if self._init.get("protocolVersion") != 1:
                raise ModelPolicyViolationError("Unsupported ACP protocol version")
        except BaseException:
            await self.close()
            raise

    async def _request(self, method, params):
        result = await self._transport.request(method, params, timeout_s=self._rpc_timeout)
        if not isinstance(result, dict):
            raise ModelPolicyViolationError(f"Invalid ACP {method} response")
        return result

    async def _new(self, cwd):
        await self.start()
        r = await self._request("session/new", {"cwd": str(Path(cwd).resolve()), "mcpServers": []})
        if not isinstance(r.get("sessionId"), str) or not r["sessionId"]:
            raise ModelPolicyViolationError("ACP returned no session ID")
        return r["sessionId"], _choices(r)

    def _model_map(self, choice):
        models = {}
        for value, label in choice.values.items():
            model = self.dialect.decode_model_id(value)
            if _MODEL.fullmatch(model):
                if model in models and models[model][0] != value:
                    raise ModelPolicyViolationError("Ambiguous ACP model ID")
                models[model] = (value, label)
        return models

    async def discover_catalog(self, cwd):
        _, found = await self._new(cwd)
        model = found.get("model", _Choice("", "", {}))
        return {"models":[{"id":m, "label":v[1]} for m,v in self._model_map(model).items()],
                "current_model": self.dialect.decode_model_id(model.current),
                "reasoning_levels":list(found.get("reasoning", _Choice("", "", {})).values),
                "modes":list(found.get("mode", _Choice("", "", {})).values),
                "version":str((self._init.get("agentInfo") or {}).get("version") or "")}

    async def health_check(self):
        data = await self.discover_catalog(self._cwd)
        return HealthReport(self.provider, bool(data["models"]), data["version"], self.provider.value,
                            available_models=[v["id"] for v in data["models"]])

    async def open_session(self, *, cwd, model_profile, session_id=None, native_model=None, reasoning_level=None,
                           permission_mode=PermissionMode.STRICT_ASK, workspace_verified_isolated=False,
                           expected_repo_root=None, managed_worktree_root=None, stage_policy: StagePolicySpec | None=None,
                           require_protocol_evidence=False):
        if session_id:
            raise ModelPolicyViolationError("This provider requires a fresh ACP session")
        cwd = Path(cwd).resolve()
        if stage_policy:
            if stage_policy.provider != self.provider:
                raise ModelPolicyViolationError("Wrong provider for stage policy")
            native_model, reasoning_level = stage_policy.native_model, stage_policy.reasoning_level
            permission_mode = stage_policy.required_permission_mode
        ws = None
        if permission_mode == PermissionMode.ISOLATED_ACCEPT_EDITS or (expected_repo_root and permission_mode != PermissionMode.READ_ONLY):
            ws = await asyncio.to_thread(verify_isolated_workspace, cwd, expected_repo_root=expected_repo_root,
                                         managed_worktree_root=managed_worktree_root)
            if not ws.is_isolated_worktree:
                raise WorkspaceIsolationError(f"ACP write workspace is not isolated: {ws.reason}")
        sid, found = await self._new(cwd)
        model = found.get("model")
        if model is None:
            raise ModelPolicyViolationError("No ACP model catalog; cannot select requested model")
        native_model = native_model or self.dialect.decode_model_id(model.current)
        choice = self._model_map(model).get(native_model)
        if not choice:
            raise ModelPolicyViolationError(f"Model not in ACP catalog: {native_model}")
        locked = {}
        def canonical(key, value):
            if not isinstance(value, str):
                return None
            return self.dialect.decode_model_id(value) if key == model.key else value

        async def select(option, value):
            if canonical(option.key, value) != canonical(option.key, option.current):
                if option.legacy:
                    await self._request("session/set_model" if option.key == "model" else "session/set_mode",
                                        {"sessionId":sid, option.key+"Id":value})
                else:
                    reply = await self._request("session/set_config_option", {"sessionId":sid, "configId":option.key, "value":value})
                    updated = _choices(reply)
                    # Receipts can be omitted by some dialects; if present they must confirm selection.
                    if "configOptions" in reply:
                        snapshot = {v.key:v.current for v in updated.values()}
                        if any(canonical(key, snapshot.get(key)) != val for key,val in {**locked, option.key:canonical(option.key, value)}.items()):
                            raise ModelPolicyViolationError(f"ACP did not apply requested {option.key}")
                        # Setting model can change the advertised reasoning levels and their current value.
                        found.update(updated)
            locked[option.key] = canonical(option.key, value)
        await select(model, choice[0])
        reasoning = found.get("reasoning")
        if reasoning and reasoning_level:
            if reasoning_level not in reasoning.values:
                raise ModelPolicyViolationError(f"Unsupported ACP reasoning level: {reasoning_level}")
            await select(reasoning, reasoning_level)
        mode = found.get("mode")
        selected_mode = None
        if mode:
            selected_mode = next((m for m in (_READ_MODES if permission_mode == PermissionMode.READ_ONLY else _WRITE_MODES)
                                  if m in mode.values), None)
            if selected_mode:
                await select(mode, selected_mode)
        self._model_keys[sid] = model.key
        actual_effort = (reasoning_level or reasoning.current) if reasoning else ""
        binding = ActiveExecutionBinding(stage_policy=stage_policy, bound_repo_common_dir=str(ws.repo_common_dir) if ws else "",
            bound_workspace_path=str(cwd), bound_branch=ws.branch if ws else None, native_session_id=sid,
            effective_model=native_model, effective_reasoning=actual_effort, effective_sandbox_or_mode=selected_mode or permission_mode.value
        ) if stage_policy else None
        handle = SessionHandle(self.provider, model_profile, sid, native_model, actual_effort, cwd, permission_mode,
                               applied_mode=selected_mode, active_binding=binding, expected_repo_root=expected_repo_root,
                               managed_worktree_root=managed_worktree_root, verified_branch=ws.branch if ws else None,
                               verified_repo_common_dir=ws.repo_common_dir if ws else None)
        self._sessions[sid], self._expected[sid] = handle, locked
        return handle


    def get_transport_identity(self):
        pid = self._transport.pid if self._transport else None
        return (pid, get_process_create_time_ns(pid)) if pid else None

    async def run_turn(self, session, prompt, *, on_event, on_approval, on_side_effect=None,
                       on_side_effect_sync=None, on_before_rpc_send=None, timeout_s=DEFAULT_TURN_TIMEOUT_S):
        sid = session.native_session_id
        if self._sessions.get(sid) is not session or sid in self._turns or not self._transport or not self._transport.is_running:
            raise ModelPolicyViolationError("ACP session is stale, busy or not owned by this process")
        if sid in self._session_violations:
            raise ModelPolicyViolationError(self._session_violations[sid])
        if session.verified_branch:
            ws = await asyncio.to_thread(verify_isolated_workspace, session.cwd, expected_repo_root=session.expected_repo_root,
                                         managed_worktree_root=session.managed_worktree_root)
            if not ws.is_isolated_worktree or ws.branch != session.verified_branch or ws.repo_common_dir != session.verified_repo_common_dir:
                raise WorkspaceIsolationError("ACP write worktree identity changed")
        state = _Turn(session, on_event, on_approval, on_side_effect, on_side_effect_sync)
        self._turns[sid] = state
        drops = self._transport.dropped_notifications
        start = time.monotonic()
        try:
            result = await self._transport.request("session/prompt", {"sessionId":sid, "prompt":[{"type":"text", "text":prompt}]},
                                                   timeout_s=timeout_s or DEFAULT_TURN_TIMEOUT_S, before_send=on_before_rpc_send)
            flushed = await self._transport.flush_notifications(timeout_s=3, baseline_drops=drops)
            if state.violation:
                raise ModelPolicyViolationError(state.violation)
            result = result if isinstance(result, dict) else {}
            stop = result.get("stopReason")
            status = "cancelled" if state.cancelling or stop in {"cancelled", "canceled"} else "completed" if stop == "end_turn" else "failed"
            raw = result.get("usage")
            raw = raw if isinstance(raw, dict) else {}
            await state.emit("turn_completed", stop_reason=stop)
            return TurnResult(self.provider, session.model_profile, sid, status, "".join(state.text), time.monotonic()-start,
                stop_reason=stop, output_incomplete=not flushed or status != "completed",
                error=f"ACP stopReason: {stop}" if status=="failed" else None, usage=raw, normalized_usage=_usage(raw),
                side_effect_observed=state.observed, side_effect_uncertain=state.uncertain or not flushed)
        except (TimeoutError, asyncio.CancelledError):
            try:
                await self.cancel_turn(session)
            finally:
                # A local timeout/cancel gives no reusable native turn completion evidence.
                await self.close(grace_s=.5)
            raise
        finally:
            self._turns.pop(sid, None)

    async def cancel_turn(self, session, *, timeout_s=2.0):
        state = self._turns.get(session.native_session_id)
        if state:
            state.cancelling = True
            if self._transport and self._transport.is_running:
                await self._transport.notify("session/cancel", {"sessionId":session.native_session_id}, timeout_s=timeout_s)

    async def close(self, grace_s=1.0):
        transport, self._transport = self._transport, None
        self._init = {}
        for state in self._turns.values():
            state.cancelling = True
        self._sessions.clear()
        self._expected.clear()
        self._model_keys.clear()
        self._session_violations.clear()
        if transport:
            await transport.close(grace_s=grace_s)

    def _priority_update(self, method, params):
        if method != "session/update":
            return
        sid = params.get("sessionId")
        state = self._turns.get(sid)
        session = self._sessions.get(sid)
        if not session:
            return
        update = params.get("update") or {}
        tag = update.get("sessionUpdate")
        violation = ""
        if tag == "config_option_update":
            expected = self._expected[sid]
            seen = set()
            for opt in update.get("configOptions") or ():
                if not isinstance(opt, dict) or opt.get("id") not in expected:
                    continue
                key = opt["id"]
                value = opt.get("currentValue")
                if key == self._model_keys[sid]:
                    value = self.dialect.decode_model_id(value) if isinstance(value, str) else None
                if value != expected[key] or key in seen:
                    violation = f"ACP selection changed or unverified: {key}"
                seen.add(key)
            if self.dialect.full_config_snapshots and seen != expected.keys():
                violation = "ACP selection update missing locked option"
        if tag == "current_mode_update" and session.applied_mode and update.get("currentModeId") != session.applied_mode:
            violation = "ACP selection changed: mode"
        if violation:
            self._session_violations.setdefault(sid, violation)
        if not state:
            return
        if violation and not state.violation:
            state.violation = violation
        if tag in ("tool_call","tool_call_update"):
            tid = update.get("toolCallId") or ""
            tool = state.tools.setdefault(tid, {})
            if tid and tag == "tool_call" and tool:
                state.ambiguous_tool_ids.add(tid)
            tool.update(update)
            category, *_ = _tool_details(tool)
            if category in ("file_change","command_execution"):
                if tid and tid not in state.ambiguous_tool_ids and _dsh_repo_inspection(session, tool):
                    return
                status = tool.get("status")
                if status in {"failed","error","cancelled","rejected"}:
                    return
                confirmed = status in {"done","completed","succeeded"}
                if confirmed:
                    state.observed = True
                else:
                    state.uncertain = True
                if state.sync_side:
                    state.sync_side(str(tool.get("title") or category), confirmed)
                if state.session.permission_mode == PermissionMode.READ_ONLY and confirmed:
                    state.violation = "ACP read-only violation: provider completed a potentially mutating tool"

    async def _notification(self, method, params):
        if method != "session/update":
            return
        state = self._turns.get(params.get("sessionId"))
        if not state:
            return
        update = params.get("update") or {}
        tag = update.get("sessionUpdate")
        if tag == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                state.text.append(content["text"])
                await state.emit("text_delta", delta=content["text"])
        elif tag in ("tool_call", "tool_call_update"):
            tool = state.tools.get(update.get("toolCallId") or "", update)
            category = _tool_details(tool)[0]
            await state.emit("tool_started" if tag == "tool_call" else "tool_output", tool_call_id=update.get("toolCallId"), category=category)
            tid = update.get("toolCallId")
            if tid and tid not in state.ambiguous_tool_ids and _dsh_repo_inspection(state.session, tool):
                return
            if state.side and category in ("command_execution", "file_change") and update.get("status") not in {"failed","cancelled","rejected","error"}:
                await state.side(str(tool.get("title") or category), update.get("status") in {"done","completed","succeeded"})

    def _guard_reply(self, method, params, result):
        if isinstance(result, DeferredApprovalReply):
            try:
                return dict(result) if result.consume() else result.denial
            except Exception:
                return result.denial
        return result

    async def _permission(self, req_id, method, params):
        sid = params.get("sessionId")
        state = self._turns.get(sid)
        if method != "session/request_permission" or not state or state.violation or state.cancelling:
            return _DENIED
        opts = [o for o in params.get("options", []) if isinstance(o, dict)]
        def reply(ident):
            return {"outcome":{"outcome":"selected","optionId":ident}} if ident else _DENIED
        deny = reply(_permission_option(opts, False))
        tool = params.get("toolCall") or {}
        if not isinstance(tool, dict):
            return deny
        tid = tool.get("toolCallId")
        if tid is not None:
            if not isinstance(tid, str) or not tid or tid in state.ambiguous_tool_ids:
                return deny
            prior = state.tools.get(tid, {})
            # dsh sends only the call ID after draining the corresponding ACP update.
            # Never borrow details from a different turn or a similarly named tool.
            if set(tool) == {"toolCallId"} and (
                not prior or prior.get("status") in {"completed", "failed", "cancelled", "rejected", "done", "succeeded"}
                or not (prior.get("name") or prior.get("title") or prior.get("kind"))
            ):
                return deny
            keys = ("kind", "name", "title", "rawInput", "args", "locations")
            if any(k in prior and k in tool and prior[k] != tool[k] for k in keys):
                return deny
            tool = {**{k: prior[k] for k in keys if k in prior}, **tool}
            if "rawInput" in tool and "args" in tool and tool["rawInput"] != tool["args"]:
                return deny
        category, command, paths, scope = _tool_details(tool)
        # A request for explicit permission cannot be a transparent passive read.
        # Keep it denied in read-only sessions, even with unknown or misleading tool names.
        if state.session.permission_mode == PermissionMode.READ_ONLY:
            return deny
        title = str(tool.get("title") or tool.get("name") or "ACP permission request")
        if not _permission_option(opts, True):
            await state.emit("warning", message="Provider did not offer an unambiguous one-time permission; declined.")
            return deny
        request = AdapterApprovalRequest(self.provider, state.session.model_profile, sid, method, category, title,
            cwd=str(state.session.cwd), command=command, target_paths=paths, granted_scope=scope, options=opts, raw_params=params)
        await state.emit("approval_requested", category=category, summary=title, command=command, paths=paths)
        decision = await state.approve(request)
        if decision.cancel_turn or not decision.approved:
            return deny
        chosen = _permission_option(opts, True)
        if not chosen:
            return deny
        state.uncertain = True
        if state.sync_side:
            state.sync_side(title, False)
        if state.side:
            await state.side(title, False)
        def commit():
            return (self._turns.get(sid) is state and not state.cancelling and not state.violation
                    and self._sessions.get(sid) is state.session and
                    (decision.on_dispatch_commit is None or decision.on_dispatch_commit()))
        return DeferredApprovalReply(reply(chosen), commit, deny)
