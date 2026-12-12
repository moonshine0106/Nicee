"""Offline ACP fixture for the public protocol; never launches another executable."""
import json
import os
from pathlib import Path
import sys

dialect = sys.argv[1]
sid = "fixture-acp"
dsh = dialect == "dsh"
models = ['[ "deepseek-official", "flash" ]', '["deepseek-official","pro"]'] if dsh else ["local/fast", "local/smart"]
current = {"model": models[0], "dialect-effort": "high", "mode":"build"}
config_trace = []

def write(**msg):
    print(json.dumps({"jsonrpc":"2.0", **msg}), flush=True)

def result(i,r):
    write(id=i,result=r)

def options():
    m = [{"name":"Flash" if i==0 else "Pro", "value":v} for i,v in enumerate(models)]
    out = [{"id":"model","category":"model","type":"select","currentValue":current["model"],
            "options":[{"group":"official","options":[{"group":"inner","options":m}]}] if dsh else m},
           {"id":"dialect-effort","category":"thought_level","type":"select","currentValue":current["dialect-effort"],
            "options":[{"value":v} for v in ("off","high")]}]
    if not dsh:
        out.append({"id":"mode","category":"mode","currentValue":current["mode"],"options":[{"value":v} for v in ("build","plan")]})
    return out

pending = None
for line in sys.stdin:
    msg = json.loads(line)
    method, i, p = msg.get("method"), msg.get("id"), msg.get("params",{})
    if method == "initialize":
        result(i, {"protocolVersion":1,"agentInfo":{"version":"0.0-test"}})
    elif method == "session/new":
        result(i, {"sessionId":sid, "configOptions":options()})
    elif method == "session/set_config_option":
        current[p["configId"]] = p["value"]
        config_trace.append(p["configId"])
        result(i, {"configOptions":options()})
    elif method == "session/prompt":
        prompt=p["prompt"][0]["text"]
        def update(**event):
            write(method="session/update",params={"sessionId":sid,"update":event})
        if prompt.startswith("snapshot"):
            import copy
            config=copy.deepcopy(options())
            if prompt == "snapshot equivalent":
                config[0]["currentValue"] = json.dumps(json.loads(config[0]["currentValue"]), separators=(", ",": "))
            elif prompt == "snapshot old":
                config[0]["currentValue"] = models[0]
            elif prompt == "snapshot missing":
                config=config[:1]
            else:
                config[1]["currentValue"] = "high"
            update(sessionUpdate="config_option_update",configOptions=config)
        if prompt.startswith("tool "):
            kind, cmd = prompt[5:].split(":",1)
            args = {"command": cmd, "description":"fixture"} if kind in ("pwsh","bash") else {"path": cmd}
            update(sessionUpdate="tool_call",toolCallId="fixture-call",title=kind,kind="other",status="in_progress",rawInput=args)
            update(sessionUpdate="tool_call_update",toolCallId="fixture-call",status="completed")
        if prompt == "hang":
            pending=i
            continue
        if prompt == "truncated":
            result(i, {"stopReason":"max_tokens"})
            continue
        if dialect == "review":
            import re
            assert current["mode"] == "plan" and "+VALUE = 42" in prompt
            base, head = re.search(r"Base SHA: (\w+)\nHead SHA: (\w+)", prompt).groups()
            text = json.dumps(dict(verdict="REVIEW_PASS", approved=True, blocking_issues=[],
                                   reviewed_base_sha=base, reviewed_head_sha=head, full_diff_reviewed=True))
        elif prompt == "profile":
            patch = Path(sys.argv[sys.argv.index("--patch") + 1]) if "--patch" in sys.argv else None
            text = json.dumps({"mode":os.getenv("DSH_PERMISSION_MODE"),"patch":str(patch) if patch else None,
                               "overlay":patch.read_text(encoding="utf8") if patch else "",
                               "other_secret_inherited":"NICE_UNRELATED_TOKEN" in os.environ})
        elif prompt.startswith("permission"):
            opts=[{"kind":"allow_always","optionId":"once","name":"Allow once"},{"kind":"reject_once","optionId":"reject"}]
            if "only-always" not in prompt:
                opts += [{"kind":"allow_once","optionId":"the-once"}]
            tool={"title":"Write file","name":"edit_file","kind":"edit","rawInput":{"file_path":"smoke.txt"}}
            if "ref" in prompt:
                update(sessionUpdate="tool_call",toolCallId="one",title="edit_file",kind="other",
                       status="in_progress",rawInput={"file_path":"correlated.txt"})
                if "finished" in prompt:
                    update(sessionUpdate="tool_call_update",toolCallId="one",status="completed")
                tool={"toolCallId":"unknown" if "unknown" in prompt else "one"}
                if "conflict" in prompt:
                    tool["rawInput"]={"file_path":"different.txt"}
            write(id=731,method="session/request_permission",params={"sessionId":sid,"options":opts,"toolCall":tool})
            reply=json.loads(sys.stdin.readline())["result"]["outcome"]
            text=reply.get("optionId") or reply["outcome"]
        else:
            text=json.dumps({"settings":current,"sent":config_trace})
        write(method="session/update",params={"sessionId":sid,"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":text}}})
        r={"stopReason":"end_turn"}
        if prompt=="usage":
            r["usage"]={"input_tokens":9,"outputTokens":4,"totalTokens":13}
        result(i,r)
    elif method=="session/cancel" and pending is not None:
        result(pending, {"stopReason":"cancelled"})
        pending=None
    else:
        write(id=i,error={"code":-32601,"message":"unknown method"})
