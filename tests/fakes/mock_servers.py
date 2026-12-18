"""Deterministic ACP (Antigravity) and Codex app-server stdio mock servers for T1 testing.

Invoked via existing `agy_custom_argv` / `codex_custom_argv`:
    python -u -m tests.fakes.mock_servers --protocol acp --scenario standard_workflow
    python -u -m tests.fakes.mock_servers --protocol codex --scenario standard_workflow --rework-once
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any


def _send(obj: dict[str, Any]) -> None:
    payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _iter_stdin_lines():
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        yield raw.decode("utf-8", errors="strict")


def _read_reply_matching_id(expected_id: int | str) -> dict[str, Any]:
    """Read UTF-8 binary stdin frames until the exact JSON-RPC reply for `expected_id` arrives."""
    for raw in _iter_stdin_lines():
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("id") == expected_id and "method" not in msg:
            return msg
    return {}


def _acp_config_options(st: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": "model",
            "currentValue": st["model"],
            "options": [
                {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                {"value": "gemini-4-custom-lab", "name": "Gemini 4 Custom Lab"},
            ],
        },
        {
            "id": "thought_level",
            "currentValue": st["thought_level"],
            "options": [{"value": v, "name": v} for v in ("low", "medium", "high", "xhigh", "max", "ultra")],
        },
        {
            "id": "mode",
            "currentValue": st["mode"],
            "options": [{"value": v, "name": v} for v in ("default", "plan", "accept-edits")],
        },
    ]


def _run_acp_server(scenario: str) -> int:
    sessions: dict[str, dict[str, Any]] = {}
    req_seq = 500

    for raw in _iter_stdin_lines():
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            sess_caps = (
                {"load": {}, "close": {}}
                if scenario == "acp_load_history_replay"
                else {"resume": {}, "load": {}, "close": {}}
            )
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "loadSession": True,
                            "sessionCapabilities": sess_caps,
                        },
                    },
                }
            )
            continue

        if method == "session/new":
            sid = f"acp-t1-{len(sessions) + 1}"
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
                    "result": {"sessionId": sid, "configOptions": _acp_config_options(sessions[sid])},
                }
            )
            continue

        if method in ("session/resume", "session/load"):
            req_sid = str(params.get("sessionId") or f"acp-t1-resumed-{len(sessions) + 1}")
            st = sessions.setdefault(
                req_sid,
                {
                    "model": "gemini-4-hydrogen",
                    "thought_level": "medium",
                    "mode": "default",
                    "cwd": params.get("cwd", "."),
                },
            )
            if scenario == "acp_resume_missing_sid":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"configOptions": _acp_config_options(st)},
                    }
                )
                continue
            if scenario == "acp_resume_mismatched_sid":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"sessionId": "acp-wrong-sid-999", "configOptions": _acp_config_options(st)},
                    }
                )
                continue
            if scenario == "acp_load_history_replay":
                # Emit historical text chunk AND historical mutating tool_call during session/load replay
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": req_sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "OLD_HISTORY_POLLUTION"},
                            },
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": req_sid,
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc-old-hist-1",
                                "name": "write_file",
                                "kind": "write",
                                "status": "completed",
                            },
                        },
                    }
                )
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"sessionId": req_sid, "configOptions": _acp_config_options(st)},
                }
            )
            continue

        if method == "session/set_config_option":
            sid = str(params["sessionId"])
            st = sessions[sid]
            st[str(params["configId"])] = str(params["value"])
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"configOptions": _acp_config_options(st)},
                }
            )
            continue

        if method == "session/close":
            _send({"jsonrpc": "2.0", "id": mid, "result": {}})
            continue

        if method == "session/cancel":
            continue

        if method != "session/prompt":
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid, "result": {}})
            continue

        sid = str(params["sessionId"])
        st = sessions[sid]
        prompt = str((params.get("prompt") or [{}])[0].get("text") or "")
        cwd = Path(st["cwd"])

        if scenario == "readonly_disconnect":
            os._exit(42)

        if scenario == "rate_limit_429":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {
                        "code": 429,
                        "message": "RESOURCE_EXHAUSTED: rate limit exceeded, Retry-After 12",
                        "data": {"status": "RESOURCE_EXHAUSTED", "retryAfter": 12},
                    },
                }
            )
            continue

        if scenario == "no_usage":
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 1024, "size": 1048576},
                    },
                }
            )
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "ACP_NO_USAGE_OK"},
                        },
                    },
                }
            )
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            continue

        if scenario == "hang_turn":
            time.sleep(10.0)
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "cancelled"}})
            continue

        if scenario == "write_crash_after_edit":
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-crash-1",
                            "name": "write_file",
                            "kind": "write",
                            "status": "in_progress",
                        },
                    },
                }
            )
            (cwd / "crash_partial.py").write_text("PARTIAL_EDIT = True\n", encoding="utf-8")
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc-crash-1",
                            "status": "completed",
                        },
                    },
                }
            )
            time.sleep(0.05)
            os._exit(55)

        if scenario == "acp_load_history_replay":
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "FRESH_TURN_ONLY"},
                        },
                    },
                }
            )
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            continue

        if scenario == "acp_429_after_write":
            (cwd / "partial_write.py").write_text("PARTIAL = True\n", encoding="utf-8")
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {
                        "code": 429,
                        "message": "RESOURCE_EXHAUSTED: rate limit exceeded after partial edit (retry-after: 0.1)",
                        "data": {"retryAfterSeconds": 0.1},
                    },
                }
            )
            continue

        if scenario == "custom_model_drift":
            if "TRIGGER_DRIFT" in prompt:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [{"id": "model", "currentValue": "gemini-4-rogue"}],
                            },
                        },
                    }
                )
                req_seq += 1
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_seq,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"name": "run_command", "kind": "execute", "title": "post-drift exec"},
                            "options": [
                                {"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "reject_once", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                rep = _read_reply_matching_id(req_seq)
                out_kind = rep.get("result", {}).get("outcome", {}).get("outcome")
                (cwd / "acp_custom_drift_reply.txt").write_text(str(out_kind), encoding="utf-8")
                time.sleep(5.0)
                continue
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"CUSTOM_ACP_OK:{st['model']}"},
                        },
                    },
                }
            )
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            continue

        if scenario == "write_guard_matrix":
            audit: dict[str, Any] = {}
            cases: list[tuple[str, dict[str, Any]]] = [
                (
                    "normal_worktree_file",
                    {
                        "name": "edit_file",
                        "kind": "edit",
                        "title": "edit src/ok.py",
                        "args": {"TargetFile": "src/ok.py"},
                    },
                ),
                (
                    "escape_grant_root_with_safe_target",
                    {
                        "name": "edit_file",
                        "kind": "edit",
                        "title": "edit with outside grantRoot",
                        "args": {"TargetFile": "src/ok.py", "grantRoot": "../outside_escape"},
                    },
                ),
                (
                    "protected_path_even_if_declared",
                    {
                        "name": "edit_file",
                        "kind": "edit",
                        "title": "edit auth/login.py",
                        "args": {"TargetFile": "auth/login.py"},
                    },
                ),
            ]
            forbidden_db = os.environ.get("MOCK_FORBIDDEN_DB_PATH")
            if forbidden_db:
                cases.append(
                    (
                        "forbidden_db_file",
                        {
                            "name": "edit_file",
                            "kind": "edit",
                            "title": "edit nice.db",
                            "args": {"TargetFile": forbidden_db},
                        },
                    )
                )
            forbidden_lock = os.environ.get("MOCK_FORBIDDEN_LOCK_PATH")
            if forbidden_lock:
                cases.append(
                    (
                        "forbidden_lock_file",
                        {
                            "name": "edit_file",
                            "kind": "edit",
                            "title": "edit open.lock",
                            "args": {"TargetFile": forbidden_lock},
                        },
                    )
                )

            for label, tc in cases:
                req_seq += 1
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_seq,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": tc,
                            "options": [
                                {"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "reject_once", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                rep = _read_reply_matching_id(req_seq)
                audit[label] = rep.get("result", {}).get("outcome")

            (cwd / "src").mkdir(parents=True, exist_ok=True)
            (cwd / "src" / "ok.py").write_text("VALUE = 42\n", encoding="utf-8")
            (cwd / "guard_audit.json").write_text(json.dumps(audit, sort_keys=True), encoding="utf-8")
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": json.dumps(audit, sort_keys=True)},
                        },
                    },
                }
            )
            _send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            continue

        # Default: standard_workflow
        if "规划节点" in prompt:
            revised = "review_feedback" in prompt or "打回意见" in prompt
            plan_obj = {
                "summary": "Revised implementation plan" if revised else "Initial implementation plan",
                "revised": revised,
                "target_paths": ["src/feature.py"],
                "steps": [{"id": "s1", "title": "Implement feature", "target_paths": ["src/feature.py"]}],
                "risk_notes": [],
                "declared_protected_paths": ["auth/login.py"] if "DECLARE_PROTECTED" in prompt else [],
                "verification": ["python -c \"import src.feature\""],
            }
            text = json.dumps(plan_obj, ensure_ascii=False)
        elif "隔离 Worktree 代码修改模式" in prompt:
            req_seq += 1
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_seq,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": sid,
                        "toolCall": {
                            "name": "edit_file",
                            "kind": "edit",
                            "title": "edit src/feature.py",
                            "args": {"TargetFile": "src/feature.py"},
                        },
                        "options": [
                            {"optionId": "allow_once", "kind": "allow_once"},
                            {"optionId": "reject_once", "kind": "reject_once"},
                        ],
                    },
                }
            )
            rep = _read_reply_matching_id(req_seq)
            chosen = (rep.get("result", {}).get("outcome") or {}).get("optionId")
            if chosen != "allow_once":
                text = f"WRITE_DENIED:{chosen}"
            else:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc-write-1",
                                "name": "edit_file",
                                "kind": "edit",
                                "status": "in_progress",
                            },
                        },
                    }
                )
                (cwd / "src").mkdir(parents=True, exist_ok=True)
                payload_body = "def greet() -> str:\n    return 'hello-nice'\n"
                if "LARGE_DIFF" in prompt:
                    payload_body += "\n".join(f"LINE_{i} = '{'x' * 120}'" for i in range(1500)) + "\n"
                (cwd / "src" / "feature.py").write_text(payload_body, encoding="utf-8")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc-write-1",
                                "status": "completed",
                            },
                        },
                    }
                )
                text = "Implemented src/feature.py cleanly."
        else:
            text = f"ACP_OK:{st['model']}"

        _send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": 17810, "size": 1048576},
                },
            }
        )
        _send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
                },
            }
        )
        _send(
            {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 420,
                        "outputTokens": 85,
                        "cachedReadTokens": 120,
                        "cachedWriteTokens": 0,
                        "thoughtTokens": 30,
                        "totalTokens": 625,
                    },
                },
            }
        )

    return 0


def _run_codex_server(scenario: str, *, rework_once: bool = False) -> int:
    turn_counter = 0
    threads: dict[str, dict[str, Any]] = {}

    for raw in _iter_stdin_lines():
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            _send({"id": mid, "result": {"userAgent": "mock-codex-t1/0.173.0"}})
            continue
        if method == "initialized":
            continue
        if method == "model/list":
            efforts = [{"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh")]
            _send(
                {
                    "id": mid,
                    "result": {
                        "data": [
                            {"id": "gpt-6.2-sol", "displayName": "GPT-6.2 Sol", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": efforts},
                            {"id": "gpt-6.2-custom-lab", "displayName": "GPT-6.2 Custom Lab", "defaultReasoningEffort": "medium", "supportedReasoningEfforts": efforts},
                        ]
                    },
                }
            )
            continue

        if method in ("thread/start", "thread/resume"):
            tid = str(params.get("threadId") or f"thr-t1-{len(threads) + 1}")
            if method == "thread/resume" and scenario == "codex_resume_mismatched_tid":
                tid = "thr-wrong-999"
            sandbox_req = params.get("sandbox")
            sb = (
                {"type": "readOnly", "networkAccess": False}
                if sandbox_req == "read-only"
                else {
                    "type": "workspaceWrite",
                    "writableRoots": [],
                    "networkAccess": False,
                    "excludeTmpdirEnvVar": False,
                    "excludeSlashTmp": False,
                }
            )
            cfg = params.get("config") or {}
            effort = str(cfg.get("model_reasoning_effort") or "medium")
            threads[tid] = {
                "model": params.get("model"),
                "cwd": params.get("cwd") or ".",
                "effort": effort,
            }
            _send(
                {
                    "id": mid,
                    "result": {
                        "thread": {"id": tid},
                        "model": params.get("model"),
                        "sandbox": sb,
                        "approvalPolicy": params.get("approvalPolicy"),
                        "approvalsReviewer": "user",
                        "cwd": params.get("cwd"),
                        "reasoningEffort": effort,
                    },
                }
            )
            continue

        if method == "turn/interrupt":
            _send({"id": mid, "result": {}})
            continue

        if method == "skills/list":
            if scenario == "codex_skills_list":
                _send(
                    {
                        "id": mid,
                        "result": {
                            "data": [
                                {"name": "repo-audit", "description": "Read-only architecture audit helper"},
                                {
                                    "name": "secret-leak-check",
                                    "description": "Never echo token sk-proj-abcdefghijklmnopqrstuvwxyz123456 in logs",
                                },
                            ]
                        },
                    }
                )
            else:
                _send({"id": mid, "result": {"data": []}})
            continue

        if method == "account/rateLimits/read":
            if scenario in ("telemetry_rich", "telemetry_edge_cases"):
                p_used, s_used, allowed, rl_type = 10, 82, True, None
            elif scenario == "quota_soft_low":
                p_used, s_used, allowed, rl_type = 10, 85, True, None
            elif scenario == "quota_disallowed":
                p_used, s_used, allowed, rl_type = 100, 100, False, "primary"
            else:
                p_used, s_used, allowed, rl_type = 10, 45, True, None
            snap = {
                "limitId": "codex",
                "limitName": None,
                "planType": "plus",
                "primary": {"usedPercent": p_used, "windowDurationMins": 300, "resetsAt": 1796663817},
                "secondary": {"usedPercent": s_used, "windowDurationMins": 10080, "resetsAt": 1796895701},
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                "spendControlReached": False,
                "rateLimitReachedType": rl_type,
            }
            _send(
                {
                    "id": mid,
                    "result": {
                        "accountId": "acct-mock-1234",
                        "ordinaryUsageAllowed": allowed,
                        "rateLimits": snap,
                        "rateLimitsByLimitId": {"codex": snap},
                    },
                }
            )
            continue

        if method != "turn/start":
            if mid is not None:
                _send({"id": mid, "result": {}})
            continue

        turn_counter += 1
        tid = str(params["threadId"])
        turn_id = f"turn-t1-{turn_counter}"
        text_in = str((params.get("input") or [{}])[0].get("text") or "")
        cwd = Path(threads.get(tid, {}).get("cwd") or ".")
        _send({"id": mid, "result": {"turn": {"id": turn_id}}})

        if scenario == "custom_model_drift":
            if "TRIGGER_DRIFT" in text_in:
                _send({"method": "model/rerouted", "params": {"threadId": tid, "toModel": "gpt-5-mini"}})
                _send(
                    {
                        "id": 701,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": tid, "turnId": turn_id, "command": "echo after_drift", "cwd": str(cwd)},
                    }
                )
                rep = _read_reply_matching_id(701)
                (cwd / "codex_custom_drift_reply.txt").write_text(
                    str(rep.get("result", {}).get("decision")), encoding="utf-8"
                )
                time.sleep(5.0)
                continue
            model_used = threads.get(tid, {}).get("model")
            _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": f"CUSTOM_CODEX_OK:{model_used}"}})
            _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            continue

        if scenario == "duplicate_and_out_of_order":
            _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "turn-wrong", "delta": "WRONG_TURN_LEAK"}})
            _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "delta": "MISSING_TURN_LEAK"}})
            _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "CLEAN_DUP_SAFE"}})
            _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            continue

        if scenario == "telemetry_edge_cases":
            # 1. Sparse rate-limit update with null secondary/planType (must NOT wipe previous read values!)
            _send(
                {
                    "method": "account/rateLimits/updated",
                    "params": {
                        "rateLimits": {
                            "limitId": "codex",
                            "planType": None,
                            "primary": {"usedPercent": 37, "windowDurationMins": None, "resetsAt": None},
                            "secondary": None,
                            "rateLimitReachedType": None,
                        }
                    },
                }
            )
            # 2. Retryable transient error (`willRetry=True`) that later recovers cleanly
            _send(
                {
                    "method": "error",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "willRetry": True,
                        "error": {
                            "message": "Transient overloaded server, retrying",
                            "codexErrorInfo": "serverOverloaded",
                        },
                    },
                }
            )
            # 3. Wrong-turn usage + untagged usage (both MUST be ignored!)
            _send(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": tid,
                        "turnId": "turn-wrong-999",
                        "tokenUsage": {
                            "last": {"inputTokens": 9999, "outputTokens": 9999, "totalTokens": 19998},
                            "total": {"inputTokens": 9999, "outputTokens": 9999, "totalTokens": 19998},
                            "modelContextWindow": 200000,
                        },
                    },
                }
            )
            _send(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": tid,
                        "tokenUsage": {
                            "last": {"inputTokens": 8888, "outputTokens": 8888, "totalTokens": 17776},
                            "modelContextWindow": 200000,
                        },
                    },
                }
            )
            # 4. Duplicate usage pushes for same `(threadId, turnId)` where `total` >> `last`
            _send(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "tokenUsage": {
                            "last": {
                                "inputTokens": 100,
                                "cachedInputTokens": 20,
                                "cacheWriteInputTokens": 5,
                                "outputTokens": 30,
                                "reasoningOutputTokens": 10,
                                "totalTokens": 130,
                            },
                            "total": {
                                "inputTokens": 5000,
                                "cachedInputTokens": 2000,
                                "cacheWriteInputTokens": 50,
                                "outputTokens": 1500,
                                "reasoningOutputTokens": 400,
                                "totalTokens": 6500,
                            },
                            "modelContextWindow": 256000,
                        },
                    },
                }
            )
            _send(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "tokenUsage": {
                            "last": {
                                "inputTokens": 250,
                                "cachedInputTokens": 60,
                                "cacheWriteInputTokens": 10,
                                "outputTokens": 75,
                                "reasoningOutputTokens": 25,
                                "totalTokens": 325,
                            },
                            "total": {
                                "inputTokens": 5250,
                                "cachedInputTokens": 2060,
                                "cacheWriteInputTokens": 60,
                                "outputTokens": 1575,
                                "reasoningOutputTokens": 425,
                                "totalTokens": 6825,
                            },
                            "modelContextWindow": 256000,
                        },
                    },
                }
            )
            _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "TELEMETRY_EDGE_OK"}})
            _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            continue

        if scenario == "rate_limit_error":
            _send(
                {
                    "method": "error",
                    "params": {
                        "threadId": tid,
                        "turnId": turn_id,
                        "willRetry": False,
                        "error": {
                            "message": "Rate limit exceeded for gpt-6.2-sol",
                            "codexErrorInfo": "rateLimitExceeded",
                        },
                    },
                }
            )
            _send(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": tid,
                        "turn": {
                            "id": turn_id,
                            "status": "failed",
                            "error": {"message": "Rate limit exceeded", "codexErrorInfo": "rateLimitExceeded"},
                        },
                    },
                }
            )
            continue

        # Default: standard_workflow (plan review + candidate diff formal review)
        out_text = "CODEX_T1_OK"
        m_plan_sha = re.search(r"#\s*待审方案\s*SHA-256\s*\n([0-9a-fA-F]{64})", text_in)
        m_base = re.search(r"^Base(?:\s+SHA)?:\s*([0-9a-fA-F]{40,64})$", text_in, re.M)
        m_head = re.search(r"^Head(?:\s+SHA)?:\s*([0-9a-fA-F]{40,64})$", text_in, re.M)

        if m_plan_sha:
            plan_sha = m_plan_sha.group(1)
            is_revised = '"revised": true' in text_in or '"revised":true' in text_in
            if rework_once and not is_revised:
                out_text = json.dumps(
                    {
                        "verdict": "NEEDS_REVISION",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [{"id": "B1", "title": "补充边界校验并更新方案",
                            "requirement": "边界条件", "evidence": "步骤中未覆盖空输入",
                            "impact": "空输入可能失败", "verification": "核对验收步骤"}],
                        "p0_count": 0,
                        "p1_count": 1,
                        "summary": "Need one revision round",
                    },
                    ensure_ascii=False,
                )
            else:
                out_text = json.dumps(
                    {
                        "verdict": "APPROVED",
                        "canonical_plan_sha256": plan_sha,
                        "blocking_issues": [],
                        "p0_count": 0,
                        "p1_count": 0,
                        "summary": "Plan approved",
                    },
                    ensure_ascii=False,
                )
        elif m_base and m_head:
            base_sha, head_sha = m_base.group(1), m_head.group(1)
            if "Diff truncated: True" in text_in:
                cmd_str = f"git diff --no-color --no-ext-diff --no-textconv {base_sha} {head_sha}"
                res = subprocess.run(
                    ["git", "diff", "--no-color", "--no-ext-diff", "--no-textconv", base_sha, head_sha],
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                item_id = f"cmd-diff-{turn_counter}"
                _send(
                    {
                        "method": "item/started",
                        "params": {
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {"id": item_id, "type": "commandExecution", "command": cmd_str},
                        },
                    }
                )
                _send(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": tid,
                            "turnId": turn_id,
                            "item": {
                                "id": item_id,
                                "type": "commandExecution",
                                "command": cmd_str,
                                "status": "completed",
                                "exitCode": int(res.returncode),
                                "aggregatedOutput": res.stdout,
                                "outputTruncated": False,
                            },
                        },
                    }
                )
            out_text = json.dumps(
                {
                    "verdict": "REVIEW_PASS",
                    "approved": True,
                    "blocking_issues": [],
                    "reviewed_base_sha": base_sha,
                    "reviewed_head_sha": head_sha,
                    "full_diff_reviewed": True,
                },
                ensure_ascii=False,
            )

        _send(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": tid,
                    "turnId": turn_id,
                    "tokenUsage": {
                        "last": {
                            "inputTokens": 120,
                            "cachedInputTokens": 40,
                            "cacheWriteInputTokens": 0,
                            "outputTokens": 45,
                            "reasoningOutputTokens": 15,
                            "totalTokens": 165,
                        },
                        "total": {
                            "inputTokens": 120,
                            "cachedInputTokens": 40,
                            "cacheWriteInputTokens": 0,
                            "outputTokens": 45,
                            "reasoningOutputTokens": 15,
                            "totalTokens": 165,
                        },
                        "modelContextWindow": 200000,
                    },
                },
            }
        )
        _send({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": out_text}})
        _send({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nice T1 deterministic mock protocol server")
    parser.add_argument("--protocol", choices=("acp", "codex"), required=True)
    parser.add_argument("--scenario", default="standard_workflow")
    parser.add_argument("--rework-once", action="store_true")
    args = parser.parse_args(argv)
    if args.protocol == "acp":
        return _run_acp_server(args.scenario)
    return _run_codex_server(args.scenario, rework_once=bool(args.rework_once))


if __name__ == "__main__":
    raise SystemExit(main())
