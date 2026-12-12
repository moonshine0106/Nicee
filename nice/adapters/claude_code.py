"""Claude Code's stream-json protocol. Each process owns a single Nice turn."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import time
import uuid

from nice.adapters.base import (
    AdapterApprovalDecision, AdapterApprovalRequest, AdapterEvent, HealthReport, ModelPolicyViolationError,
    SessionHandle, TransportClosedError, TurnResult, WorkspaceIsolationError, classify_provider_error,
    enforce_live_model_spawn_guard,
)
from nice.config import DEFAULT_RPC_TIMEOUT_S, DEFAULT_TURN_TIMEOUT_S, PermissionMode, Provider
from nice.core.models import NormalizedUsage, ObservationKind
from nice.core.workspace import verify_isolated_workspace
from nice.runtime.process import get_process_create_time_ns, resolve_claude_executable, spawn_managed_process


_READ = ("Read", "Glob", "Grep")
_WRITE = ("Edit", "Write", "Bash")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._:/-]{0,79}")


def _catalog(data):
    result = {}
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        model = item.get("value")
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            continue
        levels = item.get("supportedEffortLevels")
        supported = tuple(x for x in _EFFORTS if isinstance(levels, list) and x in levels)
        # "off" omits --effort, leaving the CLI's own default intact.
        result[model] = supported if supported and item.get("supportsEffort") is not False else ("off",)
    return result


def _usage(raw):
    fields = {}
    for key, name in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
                      ("cache_read_input_tokens", "cached_input_tokens"),
                      ("cache_creation_input_tokens", "cache_write_tokens")):
        if type(raw.get(key)) is int and raw[key] >= 0:
            fields[name] = raw[key]
    if "input_tokens" in fields and "output_tokens" in fields:
        fields["total_tokens"] = sum(fields.values())
    return NormalizedUsage(observation=ObservationKind.OBSERVED if fields else ObservationKind.UNKNOWN,
                           **fields).to_dict()


class ClaudeCodeAdapter:
    provider = Provider.CLAUDE_CODE

    def __init__(self, *, cwd, argv=None, env=None, rpc_timeout_s=DEFAULT_RPC_TIMEOUT_S):
        self.cwd = Path(cwd).resolve()
        self.argv = argv
        self.env = env
        self.rpc_timeout_s = rpc_timeout_s
        self._child = self._session = None
        self._cancelled = False
        self._busy = False

    def command(self):
        return enforce_live_model_spawn_guard(
            self.argv or resolve_claude_executable(), custom_argv=self.argv, cwd=self.cwd,
        )

    async def start(self):
        # The tool set, model and session ID are process arguments, known only at open_session.
        self.command()

    def get_transport_identity(self):
        if self._child:
            return self._child.pid, get_process_create_time_ns(self._child.pid)
        return None

    async def _send(self, data, before_send=None):
        buf = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        writer = self._child.stdin
        if self._cancelled or writer.is_closing():
            raise TransportClosedError("Claude Code 会话已关闭")
        if before_send:
            before_send()
        writer.write(buf)
        await writer.drain()

    async def _read(self):
        line = await self._child.stdout.readline()
        if not line:
            raise TransportClosedError("Claude Code 在返回完整结果前退出")
        try:
            msg = json.loads(line)
            if isinstance(msg, dict) and isinstance(msg.get("type"), str):
                return msg
        except ValueError:
            pass
        raise TransportClosedError("Claude Code 返回了无效的 stream-json 消息")

    async def _initialize(self, cwd, sid, *, write=False, model=None, effort=None):
        if self._child:
            raise ModelPolicyViolationError("Claude Code 会话已占用")
        tools = _READ + _WRITE if write else _READ
        cmd = [*self.command(), "-p", "--verbose", "--input-format", "stream-json", "--output-format",
               "stream-json", "--include-partial-messages", "--permission-prompt-tool", "stdio",
               "--permission-mode", "default", "--tools", ",".join(tools), "--strict-mcp-config",
               "--no-session-persistence", "--session-id", sid]
        if model and model != "default":
            cmd.extend(["--model", model])
        if effort and effort != "off":
            cmd.extend(["--effort", effort])
        self._cancelled = False
        self._child = await spawn_managed_process(cmd, cwd=cwd, env=self.env, stderr=asyncio.subprocess.DEVNULL)
        request_id = uuid.uuid4().hex
        async with asyncio.timeout(self.rpc_timeout_s):
            await self._send({"type": "control_request", "request_id": request_id,
                              "request": {"subtype": "initialize", "hooks": {}}})
            while True:
                msg = await self._read()
                if msg["type"] == "system":
                    continue
                reply = msg.get("response") or {}
                if (msg["type"] != "control_response" or reply.get("request_id") != request_id
                        or reply.get("subtype") != "success" or not isinstance(reply.get("response"), dict)):
                    raise TransportClosedError("Claude Code 初始化失败，请检查 CLI 版本与配置")
                return _catalog(reply["response"])

    async def discover_catalog(self):
        try:
            return await self._initialize(self.cwd, str(uuid.uuid4()))
        finally:
            await self.close(grace_s=0)

    async def health_check(self):
        from nice.core.discovery import discover_claude_models

        info = await discover_claude_models(self.cwd, custom_argv=self.argv, timeout_s=self.rpc_timeout_s)
        return HealthReport(self.provider, info.ok, info.cli_version, info.executable,
                            available_models=[m.id for m in info.models if m.available], error=info.error)

    async def open_session(self, *, cwd, model_profile, session_id=None, native_model=None, reasoning_level=None,
                           permission_mode=PermissionMode.READ_ONLY, stage_policy=None, expected_repo_root=None,
                           managed_worktree_root=None, workspace_verified_isolated=False, require_protocol_evidence=False):
        if session_id or self._child:
            raise ModelPolicyViolationError("Claude Code 每个节点使用独立会话")
        if stage_policy:
            if stage_policy.provider != self.provider:
                raise ModelPolicyViolationError("Claude Code 节点与任务配置不匹配")
            native_model, reasoning_level = stage_policy.native_model, stage_policy.reasoning_level
            permission_mode = stage_policy.required_permission_mode
        if not _MODEL.fullmatch(native_model or "") or reasoning_level not in (*_EFFORTS, "off"):
            raise ModelPolicyViolationError("Claude Code 模型或推理档位无效")
        cwd = Path(cwd).resolve()
        write = permission_mode != PermissionMode.READ_ONLY
        ws = None
        if write:
            if not expected_repo_root or not managed_worktree_root:
                raise WorkspaceIsolationError("Claude Code 写入需要受管工作树")
            ws = await asyncio.to_thread(verify_isolated_workspace, cwd, expected_repo_root=expected_repo_root,
                                         managed_worktree_root=managed_worktree_root)
            if not ws.is_isolated_worktree:
                raise WorkspaceIsolationError("Claude Code 工作树校验失败")
        sid = str(uuid.uuid4())
        try:
            catalog = await self._initialize(cwd, sid, write=write, model=native_model, effort=reasoning_level)
            if reasoning_level not in catalog.get(native_model, ()):
                raise ModelPolicyViolationError("Claude Code 当前未提供所选模型或档位，请重新扫描 CLI")
        except BaseException:
            await self.close(grace_s=0)
            raise
        self._session = SessionHandle(self.provider, model_profile, sid, native_model, reasoning_level, cwd,
            permission_mode, applied_mode="default", expected_repo_root=expected_repo_root,
            managed_worktree_root=managed_worktree_root, verified_branch=ws.branch if ws else None,
            verified_repo_common_dir=ws.repo_common_dir if ws else None)
        return self._session

    async def _permission(self, msg, session, approve, mark_effect):
        rid = msg.get("request_id")
        request = msg.get("request") or {}
        if not isinstance(rid, str) or not rid:
            raise TransportClosedError("Claude Code 审批缺少请求标识")
        if request.get("subtype") != "can_use_tool":
            await self._send({"type": "control_response", "response": {
                "subtype": "error", "request_id": rid, "error": "Unsupported control request"}})
            return
        name = request.get("tool_name")
        args = request.get("input")
        decision = AdapterApprovalDecision(False, reason="Nice 未允许此操作")
        if (isinstance(args, dict)
                and name in _WRITE + _READ and session.permission_mode != PermissionMode.READ_ONLY):
            path = args.get("file_path") or args.get("path")
            command = args.get("command") if name == "Bash" else None
            category = "command_execution" if name == "Bash" else "file_change" if name in _WRITE else "permissions"
            paths = [path] if isinstance(path, str) and path.strip() else []
            if name != "Bash" or (isinstance(command, str) and command.strip()):
                decision = await approve(AdapterApprovalRequest(
                    self.provider, session.model_profile, session.native_session_id, "can_use_tool", category,
                    f"Claude Code · {name}", cwd=str(session.cwd), command=command, target_paths=paths,
                    project_file_paths=tuple(paths) if category == "file_change" and paths else None,
                ))
        allowed = decision.approved and not decision.cancel_turn and not self._cancelled
        if allowed and name in _WRITE:
            await mark_effect(name, False)
        if allowed and decision.on_dispatch_commit:
            allowed = not self._cancelled and decision.on_dispatch_commit()
        body = ({"behavior": "allow", "updatedInput": args} if allowed else
                {"behavior": "deny", "message": decision.reason or "Nice 拒绝了这次操作"})
        await self._send({"type": "control_response", "response": {
            "subtype": "success", "request_id": rid, "response": body}})
        if decision.cancel_turn:
            await self.cancel_turn(session)

    async def run_turn(self, session, prompt, *, on_event, on_approval, on_side_effect=None,
                       on_side_effect_sync=None, on_before_rpc_send=None, timeout_s=DEFAULT_TURN_TIMEOUT_S):
        if session is not self._session or not self._child or self._busy or self._cancelled:
            raise ModelPolicyViolationError("Claude Code 会话无效或已使用")
        self._busy = True
        started = time.monotonic()
        sid = session.native_session_id
        observed = uncertain = False
        streamed = False
        tools = {}

        async def emit(kind, **payload):
            await on_event(AdapterEvent(kind, self.provider, session.model_profile, sid, payload))

        async def effect(name, confirmed):
            nonlocal observed, uncertain
            observed |= confirmed
            uncertain |= not confirmed
            if on_side_effect_sync:
                on_side_effect_sync(name, confirmed)
            if on_side_effect:
                await on_side_effect(name, confirmed)

        try:
            if session.verified_branch:
                ws = await asyncio.to_thread(verify_isolated_workspace, session.cwd,
                    expected_repo_root=session.expected_repo_root, managed_worktree_root=session.managed_worktree_root)
                if not ws.is_isolated_worktree or ws.branch != session.verified_branch or ws.repo_common_dir != session.verified_repo_common_dir:
                    raise WorkspaceIsolationError("Claude Code 工作树已变更")
            async with asyncio.timeout(timeout_s or DEFAULT_TURN_TIMEOUT_S):
                await self._send({"type": "user", "session_id": sid, "parent_tool_use_id": None,
                                  "message": {"role": "user", "content": prompt}}, on_before_rpc_send)
                while not self._cancelled:
                    msg = await self._read()
                    if msg.get("session_id") and msg["session_id"] != sid:
                        raise ModelPolicyViolationError("Claude Code 会话标识不匹配")
                    kind = msg["type"]
                    if kind == "system" and msg.get("subtype") == "init":
                        # CLI aliases can resolve to versioned IDs or a locally configured backend.
                        if (session.native_model not in {"default", "sonnet", "opus", "haiku", "opusplan"}
                                and msg.get("model") and msg["model"] != session.native_model):
                            raise ModelPolicyViolationError("Claude Code 返回的模型与所选模型不匹配")
                    elif kind == "control_request":
                        await self._permission(msg, session, on_approval, effect)
                    elif kind == "stream_event":
                        event = msg.get("event") or {}
                        delta = event.get("delta") or {}
                        if event.get("type") == "message_start":
                            streamed = False
                        if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                            streamed = True
                            await emit("text_delta", delta=delta["text"])
                    elif kind == "assistant":
                        parts = msg.get("message", {}).get("content", [])
                        last_text = "".join(b["text"] for b in parts if b.get("type") == "text")
                        if last_text and not streamed:
                            await emit("text_delta", delta=last_text)
                        streamed = False
                        for block in parts:
                            if block.get("type") == "tool_use":
                                name = block.get("name")
                                if name not in _READ and (session.permission_mode == PermissionMode.READ_ONLY or name not in _WRITE):
                                    raise ModelPolicyViolationError("Claude Code 请求了当前节点未开放的工具")
                                tools[block["id"]] = name
                                await emit("tool_started", name=name, tool_call_id=block["id"])
                    elif kind == "user":
                        for block in msg.get("message", {}).get("content", []):
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                name = tools.pop(block.get("tool_use_id"), None)
                                if not name:
                                    continue
                                ok = not block.get("is_error")
                                if name in _WRITE:
                                    await effect(name, ok)
                                await emit("tool_completed", name=name, success=ok)
                    elif kind == "result":
                        raw = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                        stop = msg.get("stop_reason")
                        ok = (msg.get("subtype") == "success" and msg.get("is_error") is False
                              and not tools and stop in (None, "end_turn", "stop_sequence"))
                        text = msg.get("result")
                        ok = ok and isinstance(text, str) and bool(text.strip())
                        limited, code, _ = classify_provider_error(message=str(msg.get("errors") or text)) if not ok else (False, "", None)
                        await emit("turn_completed", stop_reason=stop)
                        return TurnResult(self.provider, session.model_profile, sid, "completed" if ok else "failed",
                            text if ok else "", time.monotonic() - started, stop_reason=stop, usage=raw,
                            normalized_usage=_usage(raw), output_incomplete=not ok,
                            error=None if ok else "Claude Code 未完成本次请求，请检查登录、模型配置和额度",
                            error_code=code or None, rate_limited=limited, side_effect_observed=observed,
                            side_effect_uncertain=uncertain or any(n in _WRITE for n in tools))
        except (TransportClosedError, BrokenPipeError, ConnectionResetError):
            if not self._cancelled:
                raise
        finally:
            await self.close(grace_s=0)
            self._busy = False
        return TurnResult(self.provider, session.model_profile, sid, "cancelled", "", time.monotonic() - started,
                          output_incomplete=True, side_effect_observed=observed, side_effect_uncertain=uncertain)

    async def cancel_turn(self, session, *, timeout_s=2.0):
        if session is self._session and self._child:
            self._cancelled = True
            self._child.terminate_tree()

    async def close(self, grace_s=1.0):
        child, self._child = self._child, None
        self._session = None
        if child:
            await child.shutdown(grace_s=grace_s)
