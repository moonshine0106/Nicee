package providers

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// Test children are copies of the package test binary. No CLI lookup,
// credentials, network, model prompt or unrelated executable is involved.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "fixture" {
		fakeAgent(os.Args[2], os.Args[3:])
		os.Exit(0)
	}
	os.Exit(m.Run())
}
func fakeAgent(provider string, args []string) {
	if args[0] == "auth" {
		fmt.Println(`{"loggedIn":true,"integrations":[{"id":"test","connections":[{"type":"credential","id":"test"}]}]}`)
		return
	}
	scanner := bufio.NewScanner(os.Stdin)
	send := func(m Object) {
		if err := json.NewEncoder(os.Stdout).Encode(m); err != nil {
			panic(err)
		}
	}
	sid := "sid"
	id := "test/model"
	readOnly := false
	if provider == dsh {
		id = `[ "openkodo", "deepseek-v4.1-flash-1214" ]`
		patch, err := os.ReadFile(args[slices.Index(args, "--patch")+1])
		if err != nil {
			panic(err)
		}
		readOnly = os.Getenv("DSH_PERMISSION_MODE") == "read-only"
		if !strings.Contains(string(patch), fmt.Sprintf("write: %t", !readOnly)) || !strings.Contains(string(patch), "tool-pwsh\n  disabled: true") {
			panic("patch")
		}
	}
	if provider == claude {
		sid = args[slices.Index(args, "--session-id")+1]
	}
	effort, mode := "low", "default"
	options := func() []any {
		return []any{
			Object{"id": "model", "currentValue": id, "options": []any{Object{"options": []any{Object{"value": id, "name": "Model"}, Object{"value": "deepseek-official/other"}}}}},
			Object{"id": "dialect", "category": "thought_level", "currentValue": effort, "options": []any{Object{"value": "low"}, Object{"value": "high"}}},
			Object{"id": "mode", "currentValue": mode, "options": []any{Object{"value": "plan"}, Object{"value": "default"}}},
		}
	}
	update := func(v Object) {
		send(Object{"method": "session/update", "params": Object{"sessionId": sid, "update": v}})
	}
	for scanner.Scan() {
		m, err := decode(scanner.Bytes())
		if err != nil {
			panic(err)
		}
		p := obj(m["params"])
		reply := func(result Object) { send(Object{"id": m["id"], "result": result}) }
		switch first(m, "method", "type") {
		case "initialize":
			reply(Object{"protocolVersion": 1, "agentCapabilities": Object{"promptCapabilities": Object{"image": true}}})
		case "session/new":
			reply(Object{"sessionId": sid, "configOptions": options()})
		case "session/set_config_option":
			if p["configId"] == "dialect" {
				effort = str(p["value"])
			}
			if p["configId"] == "mode" {
				mode = str(p["value"])
			}
			reply(Object{"configOptions": options()})
		case "session/prompt":
			if effort != "high" {
				panic("effort")
			}
			prompt := str(obj(arr(p["prompt"])[0])["text"])
			if strings.HasSuffix(prompt, "hang") {
				time.Sleep(time.Minute)
			}
			if strings.HasSuffix(prompt, "drift") {
				effort = "low"
				update(Object{"sessionUpdate": "config_option_update", "configOptions": options()})
			}
			if strings.Contains(prompt, "permission") {
				update(Object{"sessionUpdate": "tool_call", "toolCallId": "tool", "kind": "other", "title": "edit", "rawInput": Object{"file_path": "app.go"}})
				send(Object{"method": "session/request_permission", "id": 400, "params": Object{"sessionId": sid, "toolCall": Object{"toolCallId": "tool"}, "options": []any{Object{"kind": "allow_once", "optionId": "yes"}, Object{"kind": "reject_once", "optionId": "no"}}}})
				if strings.HasSuffix(prompt, "permission_change") {
					effort = "low"
					update(Object{"sessionUpdate": "config_option_update", "configOptions": options()})
				}
				if !scanner.Scan() {
					return
				}
				response, _ := decode(scanner.Bytes())
				if (obj(obj(response["result"])["outcome"])["optionId"] == "yes") == readOnly {
					panic("permission")
				}
			}
			update(Object{"sessionUpdate": "agent_message_chunk", "content": Object{"type": "text", "text": "ok"}})
			reply(Object{"stopReason": "end_turn", "usage": Object{"inputTokens": 1, "outputTokens": 2}})
		case "model/list":
			reply(Object{"data": []any{Object{"id": id, "supportedReasoningEfforts": []any{Object{"reasoningEffort": "high"}}}}})
		case "thread/start":
			reply(Object{"thread": Object{"id": sid}, "cwd": p["cwd"], "reasoningEffort": "high", "model": id, "approvalPolicy": "untrusted", "approvalsReviewer": "user", "sandbox": Object{"type": "readOnly", "networkAccess": false}})
		case "turn/start":
			reply(Object{"turn": Object{"id": "t"}})
			send(Object{"method": "item/agentMessage/delta", "params": Object{"threadId": sid, "turnId": "t", "delta": "ok"}})
			send(Object{"method": "turn/completed", "params": Object{"threadId": sid, "turn": Object{"id": "t", "status": "completed"}}})
		case "control_request":
			send(Object{"type": "control_response", "response": Object{"request_id": m["request_id"], "subtype": "success", "response": Object{"models": []any{Object{"value": id, "supportedEffortLevels": []any{"high"}}}}}})
		case "user":
			send(Object{"type": "result", "session_id": sid, "subtype": "success", "is_error": false, "result": "ok"})
		}
	}
}
func fixture(t *testing.T, provider, prompt string, ro bool) (*session, error) {
	t.Helper()
	t.Setenv("NICE_MYGO_PROVIDERS", "all")
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	if prompt == "hang" {
		ctx, cancel = context.WithTimeout(ctx, 500*time.Millisecond)
		defer cancel()
	}
	id := "test/model"
	if provider == dsh {
		id = OpenKodo
	}
	if prompt == "" {
		id = ""
	}
	s := &session{ctx: ctx, provider: provider, model: id, effort: "high", Request: Request{Dir: t.TempDir(), Prompt: prompt, ReadOnly: ro}}
	s.Approve = func(ctx context.Context, req Object) bool {
		if prompt == "permission_change" {
			select {
			case <-ctx.Done():
				return false
			case <-time.After(time.Second):
			}
		}
		return !ro && req["category"] == "file_change" && slices.Equal(req["target_paths"].([]string), []string{"app.go"})
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	return s, s.run([]string{exe, "fixture", provider})
}
func TestOfflineAdapters(t *testing.T) {
	for _, sp := range specs {
		t.Run(sp.provider, func(t *testing.T) {
			s, err := fixture(t, sp.provider, "", true)
			if err != nil || len(s.catalog) != 1 || s.text.Len() != 0 {
				t.Fatal("discover", err, s.catalog)
			}
			s, err = fixture(t, sp.provider, "test", true)
			if err != nil || s.text.String() != "ok" {
				t.Fatal("run", err, s.text.String())
			}
		})
	}
}
func TestOpenKodo(t *testing.T) {
	if _, e := fixture(t, dsh, "permission_change", false); e != invalid {
		t.Fatalf("late drift: %v", e)
	}
	for _, readOnly := range []bool{false, true} {
		s, err := fixture(t, dsh, "permission", readOnly)
		if err != nil || normalize(s.usage)["total_tokens"] != int64(3) {
			t.Fatal(err)
		}
	}
	for _, prompt := range []string{"drift", "hang"} {
		if _, err := fixture(t, dsh, prompt, true); err == nil {
			t.Fatal(prompt)
		}
	}
	if permitted(dsh, "deepseek-official/pro") || permitted(open, "deepseek/other") || native(dsh, `["deepseek-official","pro"]`) != "" {
		t.Fatal("fallback")
	}
}
func TestImageBlocks(t *testing.T) {
	for _, sp := range specs {
		s := session{provider: sp.provider, Request: Request{Prompt: "inspect", InlineImages: [][]byte{[]byte("\x89PNG\r\n\x1a\n1234")}}}
		blocks, e := s.blocks()
		if e != nil || len(blocks) != 2 || obj(blocks[1])["type"] != "image" {
			t.Fatal(sp.provider, e)
		}
		if sp.provider == code && !strings.HasPrefix(str(obj(blocks[1])["url"]), "data:image/png;base64,") {
			t.Fatal("codex image")
		}
		if sp.provider == claude && obj(obj(blocks[1])["source"])["media_type"] != "image/png" {
			t.Fatal("claude image")
		}
		s.InlineImages = [][]byte{[]byte("bad")}
		if _, err := s.blocks(); err == nil {
			t.Fatal("malformed image")
		}
	}
}
func TestBoundaries(t *testing.T) {
	dir := t.TempDir()
	s := session{ctx: t.Context(), Request: Request{Dir: dir, Forbidden: []string{filepath.Join(dir, "private")}}}
	for _, p := range []string{"../other", ".git/config", "private/db", "file:stream", "c:foo", "*.go"} {
		if _, ok := s.resolve(p); ok {
			t.Error(p)
		}
	}
	if _, ok := s.resolve("a/b/new"); !ok {
		t.Fatal("missing leaf")
	}
	if yes, _ := optionIDs([]any{Object{"kind": "allow_always", "optionId": "once"}}); yes != "" {
		t.Fatal(yes)
	}
	if yes, _ := optionIDs([]any{Object{"kind": "allow_once", "optionId": "dup"}, Object{"kind": "reject_once", "optionId": "dup"}}); yes != "" {
		t.Fatal(yes)
	}
	if s.sandbox(Object{"type": "workspaceWrite", "networkAccess": true}) {
		t.Fatal("network")
	}
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	if _, err := Run(t.Context(), Request{Model: Object{"provider": dsh, "native_model": OpenKodo, "reasoning_level": "high"}, Dir: dir, Prompt: "disabled"}); err != disabled {
		t.Fatal(err)
	}
}
