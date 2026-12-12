"""Offline stream-json peer. Only writes the disposable workflow fixture after an allow reply."""
import json
from pathlib import Path
import sys
import time

sys.stdin.reconfigure(encoding="utf-8")
mode = sys.argv[1]


def send(**data):
    print(json.dumps(data), flush=True)


def receive():
    return json.loads(sys.stdin.readline())


def option(name):
    return sys.argv[sys.argv.index(name) + 1]


if "--version" in sys.argv:
    print("test-stream-json")
    sys.exit()
if sys.argv[2:5] == ["auth", "status", "--json"]:
    send(**({} if mode == "unknown" else {"loggedIn": mode != "logout"}))
    sys.exit(int(mode == "logout"))

assert option("--input-format") == option("--output-format") == "stream-json"
assert option("--permission-prompt-tool") == "stdio"
sid = option("--session-id")
init = receive()
assert init["type"] == "control_request" and init["request"]["subtype"] == "initialize"
models = [{"value": "sonnet", "supportsEffort": True, "supportedEffortLevels": ["medium", "high"]},
          {"value": "proxy/model", "supportsEffort": False}]
send(type="control_response", response={"subtype": "success", "request_id": init["request_id"],
     "response": {"models": [] if mode == "empty" else models}})
if mode == "scan":
    if sys.stdin.readline():
        Path("unexpected_prompt").touch()
    sys.exit()
user = receive()
assert user["session_id"] == sid and user["type"] == "user"
assert option("--model") == "sonnet" and option("--effort") in ("medium", "high")
tools = option("--tools").split(",")
assert ("Write" in tools) == (mode == "workflow")
send(type="system", subtype="init", session_id=sid, model="claude-sonnet-test")
prompt = user["message"]["content"]
if prompt == "hang":
    time.sleep(30)
if prompt == "closed":
    sys.exit()
if prompt == "wrong":
    send(type="assistant", session_id="other")
if prompt == "limit":
    send(type="result", subtype="error_during_execution", is_error=True, errors=["Rate limit exceeded: SECRET"])
    sys.exit()

answer = "已处理"
if mode == "workflow" or prompt == "forbidden":
    target = Path.cwd() / "app.py"
    args = {"file_path": str(target), "content": "VALUE = 42\n"}
    if mode == "workflow":
        send(type="assistant", message={"content": [{"type": "tool_use", "name": "Write", "id": "t", "input": args}]})
    send(type="control_request", request_id="r", request={"subtype": "can_use_tool", "tool_name": "Write",
                                                         "tool_use_id": "t", "input": args})
    reply = receive()["response"]
    assert reply["request_id"] == "r"
    allow = reply["response"]["behavior"] == "allow"
    if allow:
        assert mode == "workflow" and reply["response"]["updatedInput"] == args
        assert Path(".git").is_file() and target.read_text().strip() == "VALUE = 1"
        target.write_text(args["content"], encoding="utf8")
    else:
        answer = "denied"
    send(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "t", "is_error": not allow}]})
if prompt != "fallback":
    for chunk in [answer[:1], answer[1:]]:
        send(type="stream_event", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": chunk}})
send(type="assistant", message={"content": [{"type": "text", "text": answer}]})
send(type="result", subtype="success", is_error=False, session_id=sid,
     stop_reason="max_tokens" if prompt == "short" else "end_turn", result="" if prompt == "blank" else answer,
     usage={"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2})
