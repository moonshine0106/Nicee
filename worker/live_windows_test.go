package worker

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"
)

// Read the same renderer inputs as the desktop contract tests, before any
// host-only fields have been injected. Each test can mutate its own copy.
func desktopRequest(t *testing.T, method string) object {
	t.Helper()
	data, err := os.ReadFile("../desktop/tests/requests.json")
	if err != nil {
		t.Fatal(err)
	}
	var requests map[string]object
	if err := json.Unmarshal(data, &requests); err != nil || requests[method] == nil {
		t.Fatalf("bad desktop fixture for %s: %v", method, err)
	}
	return requests[method]
}

type testRPC struct {
	ID     uint64 `json:"id"`
	Method string `json:"method"`
	Params object `json:"params"`
}

func liveTestClient(t *testing.T, handler func(testRPC) object) *Client {
	t.Helper()
	c := &Client{
		data: t.TempDir(), backend: t.TempDir(), live: &liveSession{},
		stopReads: make(chan struct{}), writes: make(chan []byte, 2), pending: make(map[uint64]chan response),
	}
	t.Cleanup(func() { close(c.stopReads) })
	go func() {
		for {
			select {
			case frame := <-c.writes:
				var rpc testRPC
				if err := json.Unmarshal(frame, &rpc); err != nil {
					t.Error(err)
					return
				}
				result := handler(rpc)
				c.mu.Lock()
				if waiting := c.pending[rpc.ID]; waiting != nil {
					waiting <- response{ID: rpc.ID, OK: true, Result: result}
				}
				c.mu.Unlock()
			case <-c.stopReads:
				return
			}
		}
	}()
	return c
}

func TestLiveWorkspaceSwitchRevokesHandles(t *testing.T) {
	const mission = "msn_123456abcdef"
	var workspace, root any
	c := liveTestClient(t, func(rpc testRPC) object {
		switch rpc.Method {
		case "bind_workspace":
			if rpc.Params["defer_discovery"] != true {
				t.Error("binding must defer discovery")
			}
			workspace = rpc.Params["workspace_handle"]
			root = rpc.Params["repo_path"]
			return object{"repo_root": rpc.Params["repo_path"], "git_isolation_ok": true}
		case "list_missions":
			return object{"missions": []any{
				object{"mission_id": mission, "mission_handle": mission, "workspace_handle": workspace, "repo_root": root},
				object{"mission_id": "msn_abcdef123456", "mission_handle": "msn_abcdef123456", "workspace_handle": workspace, "repo_root": "other-checkout"},
			}}
		default:
			t.Errorf("unexpected worker call: %s", rpc.Method)
			return object{}
		}
	})
	first, err := c.BindWorkspace(t.TempDir(), false)
	if err != nil || asObject(first)["workspace"] == nil {
		t.Fatalf("first bind: %v, %v", first, err)
	}
	firstHandle := asObject(asObject(first)["workspace"])["workspace_handle"]
	call := func(method string, arg any) object {
		out, err := c.Call(method, object{"args": []any{arg}})
		if err != nil {
			t.Fatal(err)
		}
		return asObject(out)
	}
	if got := len(call("listMissions", firstHandle)["missions"].([]any)); got != 1 {
		t.Fatalf("got %d missions", got)
	}
	if _, err := c.missionParams(mission); err != nil {
		t.Fatal(err)
	}
	if second, err := c.BindWorkspace(t.TempDir(), true); err != nil || asObject(second)["workspace"] == nil {
		t.Fatalf("project creation: %v, %v", second, err)
	}
	if got := call("listMissions", firstHandle)["ok"]; got != false {
		t.Fatalf("stale workspace passed: %v", got)
	}
	if got := call("getMissionDetail", mission)["ok"]; got != false {
		t.Fatalf("mission handle from previous workspace passed: %v", got)
	}
	lateDetail := object{"summary": object{"workspace_handle": firstHandle, "mission_id": mission, "mission_handle": mission}}
	if c.registerLiveDetail(lateDetail) {
		t.Fatal("stale mission snapshot was accepted after workspace switch")
	}
}

func TestLiveLaunchFreezesCandidateAndRejectsForeignModel(t *testing.T) {
	var c *Client
	c = liveTestClient(t, func(rpc testRPC) object {
		if rpc.Method != "start_mission" {
			t.Errorf("unexpected worker call: %s", rpc.Method)
		}
		if rpc.Params["mock_mode"] != false || rpc.Params["gate_source"] != "manual" ||
			!reflect.DeepEqual(rpc.Params["gate_commands"], []any{[]any{"nice:check-web"}}) || rpc.Params["auto_route_mode"] != nil ||
			asObject(rpc.Params["workflow"])["delivery_mode"] != "confirm" {
			t.Errorf("launch did not freeze manual-merge/built-in-check policy: %v", rpc.Params)
		}
		return object{"summary": object{"mission_id": "msn_123456abcdef", "mission_handle": "msn_123456abcdef", "workspace_handle": "w_live"}}
	})
	c.live.handle, c.live.modelReady = "w_live", true
	c.live.missions = make(map[string]struct{})
	c.workspace = object{"git_isolation_ok": true}
	node := object{"kind": "execute", "execution_mode": "modify_code", "model": object{"provider": liveProvider, "native_model": "deepseek-official/other"}}
	review := object{"kind": "review", "review_target": "candidate_diff", "model": object{"provider": liveProvider, "native_model": liveModel}}
	graph := object{"nodes": []any{node, review}, "delivery_mode": "auto_merge"}
	req := object{"workspace_handle": "w_live", "workflow": graph, "goal": "Change index.html"}
	launch := func() object {
		t.Helper()
		out, err := c.Call("launchMission", object{"args": []any{req}})
		if err != nil {
			t.Fatal(err)
		}
		return asObject(out)
	}
	if err := launch()["error"].(*bridgeError); err.Code != "LIVE_MODEL_REQUIRED" {
		t.Fatalf("unexpected model error: %v", err)
	}
	asObject(node["model"])["native_model"] = liveModel
	req["gate_commands"] = []any{[]any{"powershell.exe", "-Command", "exit"}}
	if err := launch()["error"].(*bridgeError); err.Code != "NATIVE_AUTH_REQUIRED" {
		t.Fatalf("unexpected command error: %v", err)
	}
	delete(req, "gate_commands")
	for key, value := range (object{"gate_mode": "bad_mode", "attachments": []any{object{"name": "demo"}}}) {
		req[key] = value
		if out := launch(); out["ok"] == true {
			t.Fatalf("%s was silently ignored: %v", key, out)
		}
		delete(req, key)
	}
	if out := launch(); out["ok"] != true || graph["delivery_mode"] != "auto_merge" {
		t.Fatalf("unexpected launch result %v, graph %v", out, graph)
	}
}

func TestUnreviewedGraphsRemainCandidates(t *testing.T) {
	writer := object{"kind": "execute", "execution_mode": "modify_code"}
	for _, nodes := range [][]any{{writer}, {writer, object{"kind": "review", "review_target": "plan"}}, {object{"kind": "plan"}}} {
		graph := object{"nodes": nodes, "delivery_mode": "auto_merge"}
		setLiveDelivery(graph)
		if graph["delivery_mode"] != "candidate" {
			t.Fatal("graph without final review allowed a merge")
		}
	}
}

func TestWebCheckReturnsOriginalCorrelationAndFailure(t *testing.T) {
	cases := []struct {
		name   string
		result object
		err    error
		status string
	}{
		{"passed", object{"status": "passed", "request": "wrong", "image": "jpeg", "token": "private"}, nil, "passed"},
		{"failed to check", nil, errors.New("check failed"), "unknown"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			calls := make(chan testRPC, 1)
			c := liveTestClient(t, func(rpc testRPC) object {
				calls <- rpc
				return object{}
			})
			c.live.check = func(payload object) (object, error) {
				if payload["token"] != "private" {
					t.Errorf("check did not receive token: %v", payload)
				}
				return tc.result, tc.err
			}
			c.forwardEvent(response{Event: "web_check", Payload: object{"token": "private", "request": "original"}})
			select {
			case rpc := <-calls:
				if rpc.Method != "web_check_result" || rpc.Params["request"] != "original" ||
					rpc.Params["status"] != tc.status || rpc.Params["token"] != nil {
					t.Fatalf("invalid web check reply: %v", rpc)
				}
			case <-time.After(3 * time.Second):
				t.Fatal("web_check emitted no reply")
			}
		})
	}
}

func TestLivePresetsLeaveSavedModelsIntact(t *testing.T) {
	data := t.TempDir()
	saved := `{"presets":[{"preset_id":"saved","stage_models":{"plan":{"native_model":"old-model"}}}]}`
	if err := os.WriteFile(filepath.Join(data, "mission-presets.json"), []byte(saved), 0600); err != nil {
		t.Fatal(err)
	}
	presets, err := loadPresets(data)
	if err != nil || len(presets) != 2 {
		t.Fatalf("load presets: %v, %v", presets, err)
	}
	for name, model := range asObject(presets[0]["stage_models"]) {
		if !workflowModel(asObject(model)) || asObject(model)["reasoning_level"] != "medium" {
			t.Errorf("stage %s is not the expected 1214 selection: %v", name, model)
		}
	}
	if model := asObject(asObject(presets[1]["stage_models"])["plan"])["native_model"]; model != "old-model" {
		t.Fatalf("saved preset was modified: %v", model)
	}
}

func TestSavePresetChecksAllWorkflowIDs(t *testing.T) {
	c := &Client{data: t.TempDir()}
	stages := asObject(builtInPreset()["stage_models"])
	nodeModel := object{"provider": "codex", "native_model": "offline-model", "reasoning_level": "high"}
	req := object{"name": "test", "stage_models": stages, "workflow": object{"nodes": []any{object{"model": nodeModel}}}}
	for _, model := range []object{asObject(stages["implement"]), nodeModel} {
		saved := model["native_model"]
		model["native_model"] = "bad+id"
		if result := c.changePreset("savePreset", req); result["ok"] != false {
			t.Fatal("invalid model saved", result)
		}
		model["native_model"] = saved
	}
	if _, err := os.Stat(c.presetPath()); !os.IsNotExist(err) {
		t.Fatal("invalid preset written", err)
	}
	if result := c.changePreset("savePreset", req); result["ok"] != true {
		t.Fatal(result)
	}
}
