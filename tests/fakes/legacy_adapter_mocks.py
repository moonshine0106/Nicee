"""Controlled binary-UTF-8 stdio mock servers migrated from `tests/test_adapters_mock.py`
so `NICE_ALLOW_LIVE_MODELS=0` never needs to allow arbitrary `python -c` execution.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from collections.abc import Callable
from typing import Any


def _send(obj: dict[str, Any]) -> None:
    data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _readline_utf8() -> str:
    raw = sys.stdin.buffer.readline()
    if not raw:
        return ""
    return raw.decode("utf-8", errors="strict")


def _read_response(request_id: int, *, read_line: Callable[[], str] = _readline_utf8) -> dict[str, Any] | None:
    """Read the matching JSON-RPC reply, or EOF if Nice closes the transport first."""
    while line := read_line():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("id") == request_id and "method" not in msg:
            return msg
    return None


def _run_acp(behavior: str) -> int:
    sessions: dict[str, dict[str, Any]] = {}

    def config_opts(st: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": "model",
                "currentValue": st["model"],
                "options": [{"value": "gemini-4-neon"}, {"value": "gemini-4-hydrogen"}],
            },
            {"id": "thought_level", "currentValue": st["thought_level"]},
            {"id": "mode", "currentValue": st["mode"]},
        ]

    while True:
        raw_line = _readline_utf8()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                    },
                }
            )
        elif method == "session/new":
            sid = f"acp-ses-{len(sessions) + 1}"
            sessions[sid] = {
                "model": "gemini-4-neon",
                "thought_level": "high",
                "mode": "default",
                "cwd": params.get("cwd", "."),
            }
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"sessionId": sid, "configOptions": config_opts(sessions[sid])},
                }
            )
        elif method == "session/resume":
            sid = params["sessionId"]
            st = sessions.setdefault(
                sid,
                {
                    "model": "gemini-4-hydrogen",
                    "thought_level": "medium",
                    "mode": "default",
                    "cwd": params.get("cwd", "."),
                },
            )
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"sessionId": sid, "configOptions": config_opts(st)},
                }
            )
        elif method == "session/set_config_option":
            sid = params["sessionId"]
            st = sessions[sid]
            cid = params["configId"]
            val = params["value"]
            if behavior == "missing_config_opts":
                _send({"jsonrpc": "2.0", "id": mid, "result": {}})
                continue
            if behavior == "wrong_model" and cid == "model":
                st["model"] = "gemini-4-carbon"
            elif behavior == "revert_model_on_mode" and cid == "mode":
                st[cid] = val
                st["model"] = "gemini-4-carbon"
            else:
                st[cid] = val
            _send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": config_opts(st)}})
        elif method == "session/prompt":
            sid = params["sessionId"]
            prompt = params["prompt"][0]["text"]
            cwd = Path(sessions[sid]["cwd"])
            if "REAL_FILE_EDIT_THEN_INSTANT_CRASH" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc-real",
                                "name": "edit_file",
                                "kind": "edit",
                                "status": "in_progress",
                            },
                        },
                    }
                )
                (cwd / "real_target.py").write_text("MUTATED = True\n", encoding="utf-8")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc-real",
                                "status": "completed",
                            },
                        },
                    }
                )
                barrier = cwd / "crash_now.flag"
                deadline = time.time() + 5.0
                while not barrier.exists() and time.time() < deadline:
                    time.sleep(0.01)
                os._exit(55)
            elif "DRIFT_THEN_ASK_PERM" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [{"id": "model", "currentValue": "gemini-4-carbon"}],
                            },
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 996,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"name": "run_command", "kind": "execute", "title": "after drift"},
                            "options": [
                                {"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "reject_once", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                reply = _read_response(996)
                if reply is None:
                    return 0
                out_kind = (reply.get("result") or {}).get("outcome", {}).get("outcome")
                # Publish the result atomically: Nice may terminate this process mid-write.
                reply_path = cwd / "acp_drift_perm_reply.txt"
                staging = reply_path.with_suffix(".tmp")
                staging.write_text(str(out_kind), encoding="utf-8")
                staging.replace(reply_path)
                time.sleep(5.0)
            elif "DRIFT_THOUGHT_MID_TURN" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [{"id": "thought_level", "currentValue": "low"}],
                            },
                        },
                    }
                )
                time.sleep(10.0)
            elif "DRIFT_MID_TURN" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [{"id": "model", "currentValue": "gemini-4-carbon"}],
                            },
                        },
                    }
                )
                time.sleep(10.0)
            elif "ASK_DUPLICATE_OPTION_ID" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 997,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"name": "run_command", "kind": "execute", "title": "dup id"},
                            "options": [
                                {"optionId": "dup_id", "kind": "allow_once"},
                                {"optionId": "dup_id", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                reply = json.loads(_readline_utf8())
                out_kind = reply.get("result", {}).get("outcome", {}).get("outcome")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"DUP_OUTCOME:{out_kind}"},
                            },
                        },
                    }
                )
            elif "ASK_MISSING_KIND_OPTION" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 998,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"name": "run_command", "kind": "execute", "title": "echo hi"},
                            "options": [
                                {"optionId": "allow_once", "name": "Allow without kind"},
                                {"optionId": "reject_once", "name": "Deny without kind"},
                            ],
                        },
                    }
                )
                reply = json.loads(_readline_utf8())
                out_kind = reply.get("result", {}).get("outcome", {}).get("outcome")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"OUTCOME:{out_kind}"},
                            },
                        },
                    }
                )
            elif "NEON_FAKE_REVIEW_PASS" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "Neon plan looks fine.\nVERDICT: REVIEW_PASS"},
                            },
                        },
                    }
                )
            elif "ASK_PERM" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 999,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {
                                "name": "edit_file",
                                "kind": "edit",
                                "title": "edit external file",
                                "locations": [{"path": "../outside.py"}],
                            },
                            "options": [
                                {"optionId": "allow_always", "kind": "allow_always"},
                                {"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "reject_once", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                reply = json.loads(_readline_utf8())
                chosen = reply.get("result", {}).get("outcome", {}).get("optionId")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"CHOSEN:{chosen}"},
                            },
                        },
                    }
                )
            elif "HANG_TURN" in prompt:
                time.sleep(10.0)
            else:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"MODEL:{sessions[sid]['model']}"},
                            },
                        },
                    }
                )
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
    return 0


def _run_codex(behavior: str) -> int:
    turn_counter = 0
    while True:
        raw_line = _readline_utf8()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            _send({"id": mid, "result": {"userAgent": "mock-codex"}})
        elif method == "initialized":
            pass
        elif method == "model/list":
            _send({"id": mid, "result": {"data": [{"id": "gpt-6.2-sol", "isDefault": True}]}})
        elif method in ("thread/start", "thread/resume"):
            tid = params.get("threadId") or "thr-mock-1"
            sb = (
                {"type": "readOnly", "networkAccess": False}
                if params.get("sandbox") == "read-only"
                else {
                    "type": "workspaceWrite",
                    "writableRoots": [],
                    "networkAccess": False,
                    "excludeTmpdirEnvVar": False,
                    "excludeSlashTmp": False,
                }
            )
            base: dict[str, Any] = {
                "thread": {"id": tid},
                "model": params.get("model"),
                "sandbox": sb,
                "approvalPolicy": params.get("approvalPolicy"),
                "approvalsReviewer": "user",
                "cwd": params.get("cwd"),
            }
            if behavior == "missing_model":
                base.pop("model")
            elif behavior == "missing_sandbox":
                base.pop("sandbox")
            elif behavior == "unparseable_sandbox":
                base["sandbox"] = {"type": "mysteryMode"}
            elif behavior == "sandbox_network_enabled":
                base["sandbox"] = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": True}
            elif behavior == "sandbox_writable_escape":
                base["sandbox"] = {"type": "workspaceWrite", "writableRoots": ["../outside_root"], "networkAccess": False}
            elif behavior == "sandbox_danger_full":
                base["sandbox"] = {"type": "dangerFullAccess"}
            elif behavior == "sandbox_missing_network":
                base["sandbox"] = {"type": "workspaceWrite", "writableRoots": [], "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}
            elif behavior == "sandbox_missing_writable_roots":
                base["sandbox"] = {"type": "workspaceWrite", "networkAccess": False, "excludeTmpdirEnvVar": False, "excludeSlashTmp": False}
            elif behavior == "sandbox_missing_exclude_flags":
                base["sandbox"] = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False}
            elif behavior == "missing_reviewer":
                base.pop("approvalsReviewer")
            elif behavior == "null_reviewer":
                base["approvalsReviewer"] = None
            elif behavior == "missing_cwd":
                base.pop("cwd")
            elif behavior == "auto_reviewer":
                base["approvalsReviewer"] = "auto_review"
            elif behavior == "missing_approval":
                base.pop("approvalPolicy")
            elif behavior == "nonstring_approval":
                base["approvalPolicy"] = {"granular": {"rules": True}}
            _send({"id": mid, "result": base})
        elif method == "turn/start":
            turn_counter += 1
            tid = params["threadId"]
            turn_id = f"turn-{turn_counter}"
            text = params["input"][0]["text"]
            if "UNBOUND_PRE_TURN_APPROVAL" in text:
                _send(
                    {
                        "id": 88,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": tid, "command": "echo premature", "cwd": "."},
                    }
                )
                rep = json.loads(_readline_utf8())
                dec = rep.get("result", {}).get("decision")
                _send({"id": mid, "result": {"turn": {"id": turn_id}}})
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"PRE_TURN_DEC:{dec}"}})
                _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
                continue
            _send({"id": mid, "result": {"turn": {"id": turn_id}}})
            if "REROUTE" in text:
                _send({"method": "model/rerouted", "params": {"threadId": tid, "toModel": "gpt-5-mini"}})
                continue
            if "NESTED_DRIFT_THEN_ASK_APPROVAL" in text:
                _send(
                    {
                        "method": "thread/settings/updated",
                        "params": {
                            "threadId": tid,
                            "threadSettings": {
                                "model": "gpt-6.2-sol",
                                "modelProvider": "openai",
                                "approvalPolicy": "never",
                                "approvalsReviewer": "user",
                                "cwd": ".",
                                "collaborationMode": {"mode": "default", "settings": {"model": "gpt-6.2-sol"}},
                                "sandboxPolicy": {
                                    "type": "workspaceWrite",
                                    "writableRoots": [],
                                    "networkAccess": False,
                                    "excludeTmpdirEnvVar": False,
                                    "excludeSlashTmp": False,
                                },
                            },
                        },
                    }
                )
                _send(
                    {
                        "id": 89,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": tid, "turnId": turn_id, "command": "echo after_drift", "cwd": "."},
                    }
                )
                rep_line = _readline_utf8()
                if rep_line:
                    rep = json.loads(rep_line)
                    with open("codex_drift_approval_reply.txt", "w", encoding="utf-8") as fh:
                        fh.write(str(rep.get("result", {}).get("decision")))
                time.sleep(5.0)
                continue
            if "NESTED_SETTINGS_DRIFT_APPROVAL" in text:
                _send(
                    {
                        "method": "thread/settings/updated",
                        "params": {
                            "threadId": tid,
                            "threadSettings": {
                                "model": "gpt-6.2-sol",
                                "modelProvider": "openai",
                                "approvalPolicy": "never",
                                "approvalsReviewer": "user",
                                "cwd": ".",
                                "collaborationMode": {"mode": "default", "settings": {"model": "gpt-6.2-sol"}},
                                "sandboxPolicy": {
                                    "type": "workspaceWrite",
                                    "writableRoots": [],
                                    "networkAccess": False,
                                    "excludeTmpdirEnvVar": False,
                                    "excludeSlashTmp": False,
                                },
                            },
                        },
                    }
                )
                time.sleep(10.0)
                continue
            if "NESTED_SETTINGS_DRIFT_SANDBOX_NET" in text:
                _send(
                    {
                        "method": "thread/settings/updated",
                        "params": {
                            "threadId": tid,
                            "threadSettings": {
                                "model": "gpt-6.2-sol",
                                "modelProvider": "openai",
                                "approvalPolicy": "untrusted",
                                "approvalsReviewer": "user",
                                "cwd": ".",
                                "collaborationMode": {"mode": "default", "settings": {"model": "gpt-6.2-sol"}},
                                "sandboxPolicy": {
                                    "type": "workspaceWrite",
                                    "writableRoots": [],
                                    "networkAccess": True,
                                    "excludeTmpdirEnvVar": False,
                                    "excludeSlashTmp": False,
                                },
                            },
                        },
                    }
                )
                time.sleep(10.0)
                continue
            if "QUEUE_FLOOD_TURN_COMPLETED" in text:
                for _ in range(4300):
                    _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "x"}})
                _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
                continue
            if "STALE_TURN_EVENT" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-999", "delta": "STALE_LEAK"}})
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "delta": "MISSING_TURNID_LEAK"}})
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "CLEAN_TURN"}})
                _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
                continue
            if "ASK_SPECIAL_AND_GLOB_PERMS" in text:
                replies = []
                for req_id, perm_payload in (
                    (71, {"fileSystem": {"entries": [{"access": "write", "path": {"type": "special", "value": {"kind": "root"}}}]}}),
                    (72, {"fileSystem": {"entries": [{"access": "write", "path": {"type": "glob_pattern", "pattern": "../**"}}]}}),
                    (73, {"network": {"enabled": True}}),
                ):
                    _send(
                        {
                            "id": req_id,
                            "method": "item/permissions/requestApproval",
                            "params": {"threadId": tid, "turnId": turn_id, "permissions": perm_payload},
                        }
                    )
                    rep = json.loads(_readline_utf8())
                    replies.append(rep.get("result") or {})
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"SG_REPLIES:{json.dumps(replies, sort_keys=True)}"}})
            elif "ASK_NESTED_PERMS" in text:
                _send(
                    {
                        "id": 7,
                        "method": "item/permissions/requestApproval",
                        "params": {
                            "threadId": tid,
                            "turnId": turn_id,
                            "permissions": {"fileSystem": {"write": ["../outside_secret"]}},
                        },
                    }
                )
                rep = json.loads(_readline_utf8())
                res_obj = rep.get("result") or {}
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"PERM_REPLY:{json.dumps(res_obj, sort_keys=True)}"}})
            elif "ASK_APPROVAL" in text:
                _send(
                    {
                        "id": 0,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": tid, "turnId": turn_id, "command": "pytest -q", "cwd": "."},
                    }
                )
                rep = json.loads(_readline_utf8())
                dec = rep.get("result", {}).get("decision")
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"DECISION:{dec}"}})
            elif "EMIT_DUP_JSON_VERDICT" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": '{"verdict": "REVIEW_BLOCK", "verdict": "REVIEW_PASS"}'}})
            elif "EMIT_BAD_BLOCKING_TYPE_JSON" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": '{"verdict": "REVIEW_PASS", "blocking_issues": "none"}'}})
            elif "EMIT_BAD_APPROVED_TYPE_JSON" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": '{"verdict": "REVIEW_PASS", "approved": "true"}'}})
            elif "EMIT_MIXED_PROSE_DEFER_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "建议暂缓合并。\nVERDICT: REVIEW_PASS"}})
            elif "EMIT_JSON_EXTRA_PROSE_KEY" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": '{"verdict": "REVIEW_PASS", "summary": "建议暂缓合并"}'}})
            elif "EMIT_CONFLICTING_BODY_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "存在严重安全漏洞，不批准此次合并。\nVERDICT: REVIEW_PASS"}})
            elif "EMIT_INCOMPLETE_FLOOD_PASS" in text:
                for _ in range(4300):
                    _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "x"}})
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "\nVERDICT: REVIEW_PASS"}})
            elif "EMIT_JSON_STRUCTURED_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": '{"verdict": "REVIEW_PASS", "approved": true, "blocking_issues": []}'}})
            elif "EMIT_UNSTRUCTURED_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "Audit complete. REVIEW_PASS."}})
            elif "EMIT_NEGATED_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "存在高危缺陷，不能给出 REVIEW_PASS，也不要输出 VERDICT: REVIEW_PASS。"}})
            elif "EMIT_CONFLICTING_VERDICT" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "VERDICT: REVIEW_BLOCK\nVERDICT: REVIEW_PASS"}})
            elif "EMIT_STRUCTURED_PASS" in text:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "VERDICT: REVIEW_PASS"}})
            else:
                _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "SOL_STREAM_OK"}})
            _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
    return 0


def _run_codex_dag_approval() -> int:
    cwds: dict[str, str] = {}
    while True:
        raw_line = _readline_utf8()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            _send({"id": mid, "result": {"userAgent": "codex-test/1.0"}})
        elif method in ("initialized", "account/rateLimits/updated"):
            pass
        elif method == "model/list":
            _send(
                {
                    "id": mid,
                    "result": {
                        "data": [
                            {
                                "id": "gpt-6.2-sol",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "medium"},
                                    {"reasoningEffort": "high"},
                                ],
                            }
                        ]
                    },
                }
            )
        elif method == "thread/start":
            cwds["th1"] = str(params.get("cwd", "."))
            sb = (
                {"type": "readOnly", "networkAccess": False}
                if params.get("sandbox") == "read-only"
                else {
                    "type": "workspaceWrite",
                    "writableRoots": [],
                    "networkAccess": False,
                    "excludeTmpdirEnvVar": False,
                    "excludeSlashTmp": False,
                }
            )
            _send(
                {
                    "id": mid,
                    "result": {
                        "thread": {"id": "th1"},
                        "model": params.get("model"),
                        "sandbox": sb,
                        "approvalPolicy": params.get("approvalPolicy"),
                        "approvalsReviewer": params.get("approvalsReviewer"),
                        "cwd": params.get("cwd"),
                        "reasoningEffort": (params.get("config") or {}).get("model_reasoning_effort") or "medium",
                    },
                }
            )
        elif method == "turn/start":
            _send({"id": mid, "result": {"turn": {"id": "turn1", "status": "inProgress"}}})
            cwd = Path(cwds["th1"])
            target_file = str((cwd / "app.py").resolve())
            _send(
                {
                    "method": "item/started",
                    "params": {
                        "threadId": "th1",
                        "turnId": "turn1",
                        "item": {"id": "fc1", "type": "fileChange", "changes": [{"path": target_file, "kind": "update"}]},
                    },
                }
            )
            _send(
                {
                    "id": 77,
                    "method": "item/fileChange/requestApproval",
                    "params": {"threadId": "th1", "turnId": "turn1", "itemId": "fc1", "reason": "Edit app.py in DAG node"},
                }
            )
            reply = json.loads(_readline_utf8())
            if (reply.get("result") or {}).get("decision") == "accept":
                (cwd / "app.py").write_text("VALUE = 888\n", encoding="utf-8")
            _send({"method": "item/completed", "params": {"threadId": "th1", "turnId": "turn1", "item": {"id": "fc1", "type": "fileChange", "status": "completed"}}})
            _send({"method": "item/completed", "params": {"threadId": "th1", "turnId": "turn1", "item": {"id": "msg1", "type": "agentMessage", "text": "Applied approved edit to app.py"}}})
            _send({"method": "turn/completed", "params": {"threadId": "th1", "turnId": "turn1", "turn": {"id": "turn1", "status": "completed"}}})
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", choices=("acp", "codex"), required=True)
    parser.add_argument("--behavior", default="normal")
    args = parser.parse_args(argv)
    if args.protocol == "acp":
        return _run_acp(args.behavior)
    if args.behavior == "dag_approval":
        return _run_codex_dag_approval()
    return _run_codex(args.behavior)


if __name__ == "__main__":
    raise SystemExit(main())
