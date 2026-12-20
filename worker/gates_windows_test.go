package worker

import (
	"reflect"
	"strings"
	"testing"
)

func TestPrepareGatePayloadDoesNotTrustRendererConfirmation(t *testing.T) {
	req := object{
		"gate_kind": "custom", "gate_mode": "strict_offline",
		"gate_commands":                         []any{[]any{"go", "test", "./..."}},
		"gate_commands_confirmed_native_dialog": true,
	}
	c := &Client{live: &liveSession{}, repo: "D:\\test"}
	if err := c.prepareGatePayload(req, object{}, true, true); err == nil {
		t.Fatal("renderer authorized a custom test command")
	}
	preview := object{}
	if err := c.prepareGatePayload(req, preview, true, false); err != nil {
		t.Fatal(err)
	}
	if preview["gate_commands_confirmed_native_dialog"] != nil {
		t.Fatal("preview authorized command execution")
	}
	c.live.confirm = func(action, summary string) bool {
		return action == "确认测试命令" && strings.Contains(summary, "严格断网") &&
			strings.Contains(summary, "[\"go\",\"test\",\"./...\"]")
	}
	launch := object{}
	if err := c.prepareGatePayload(req, launch, true, true); err != nil {
		t.Fatal(err)
	}
	if launch["gate_commands_confirmed_native_dialog"] != true ||
		!reflect.DeepEqual(launch["gate_commands"], [][]string{{"go", "test", "./..."}}) {
		t.Fatalf("confirmed a different command: %v", launch)
	}
}

func TestPrepareGatePayloadSeparatesWebAndAuto(t *testing.T) {
	c := &Client{backend: "D:\\nice"}
	web := object{}
	if err := c.prepareGatePayload(object{"gate_mode": "strict_offline"}, web, true, false); err != nil {
		t.Fatal(err)
	}
	if web["gate_mode"] != "strict_offline" || web["gate_source"] != "manual" ||
		!reflect.DeepEqual(web["gate_commands"], c.webGateCommands()) {
		t.Fatalf("incorrect default web settings: %v", web)
	}
	auto := object{}
	if err := c.prepareGatePayload(object{"gate_kind": "auto"}, auto, true, true); err != nil {
		t.Fatal(err)
	}
	if auto["gate_source"] != "auto" || !reflect.DeepEqual(auto["gate_commands"], [][]string{}) {
		t.Fatalf("automatic detection received custom commands: %v", auto)
	}
	if err := c.prepareGatePayload(object{
		"gate_kind": "auto", "gate_commands": []any{[]any{"go", "test"}},
	}, object{}, true, true); err == nil {
		t.Fatal("accepted renderer-selected commands as auto-detected commands")
	}
}
