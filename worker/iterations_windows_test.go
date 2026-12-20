package worker

import (
	"strings"
	"testing"
)

func TestLiveIterationUsesBoundWorkspaceAndRegistersChild(t *testing.T) {
	t.Setenv("NICE_MYGO_PROVIDERS", "")
	const parent, child = "msn_123456abcdef", "msn_abcdef123456"
	const workspace, root = "w_current", `D:\chosen`
	token := strings.Repeat("a", 64)
	source := object{"candidate_id": "cand_123456abcdef", "candidate_head_sha": strings.Repeat("b", 40)}
	input := object{"source": source, "policies": object{"req_one": "keep"}}
	c := liveTestClient(t, func(rpc testRPC) object {
		p := rpc.Params
		choice := asObject(p["iteration"])
		if p["workspace_handle"] != workspace || p["repo_path"] != root || p["mission_id"] != parent ||
			p["owner_generation"] != float64(4) || p["request"] != "调大标题" ||
			asObject(choice["source"])["candidate_head_sha"] != source["candidate_head_sha"] {
			t.Errorf("invalid wish payload: %v", rpc)
		}
		switch rpc.Method {
		case "preview_iteration":
			if len(choice) != 2 {
				t.Errorf("preview was sent launch inputs: %v", choice)
			}
			return object{"token": token}
		case "continue_wish":
			if choice["route"] != "auto" || choice["token"] != token {
				t.Errorf("launch didn't use preview: %v", choice)
			}
			return object{
				"mission": object{"repo_root": root},
				"summary": object{"workspace_handle": workspace, "mission_id": child,
					"mission_handle": child, "parent_mission_id": parent},
			}
		default:
			t.Errorf("unexpected worker call: %s", rpc.Method)
			return nil
		}
	})
	c.live.handle, c.live.modelReady = workspace, true
	c.repo, c.workspace = root, object{"git_isolation_ok": true}
	c.live.missions = map[string]struct{}{parent: {}}
	call := func(method string, args ...any) object {
		t.Helper()
		value, err := c.Call(method, object{"args": args})
		if err != nil {
			t.Fatal(err)
		}
		return asObject(value)
	}
	preview := call("previewIteration", parent, float64(4), "调大标题", input)
	if preview["ok"] != true || asObject(preview["preview"])["token"] != token {
		t.Fatalf("unexpected preview: %v", preview)
	}
	input["route"], input["token"] = "auto", token
	c.live.modelsDisabled = true
	if result := call("submitWish", parent, float64(4), "调大标题", nil, input); result["ok"] != false ||
		result["error"].(*bridgeError).Code != "LIVE_MODELS_DISABLED" {
		t.Fatalf("launch allowed with live models disabled: %v", result)
	}
	c.live.modelsDisabled = false
	if result := call("submitWish", parent, float64(4), "调大标题", nil, input); result["ok"] != true {
		t.Fatalf("unexpected launch result: %v", result)
	}
	if _, err := c.missionParams(child); err != nil {
		t.Fatalf("child was not registered: %v", err)
	}
}

func TestLiveIterationRejectsStaleHandlesAndInvalidArguments(t *testing.T) {
	t.Setenv("NICE_MYGO_PROVIDERS", "")
	const mission = "msn_123456abcdef"
	c := liveTestClient(t, func(rpc testRPC) object {
		t.Errorf("invalid user request reached worker: %s", rpc.Method)
		return nil
	})
	c.live.handle = "w_current"
	c.live.missions = map[string]struct{}{mission: {}}
	source := object{"candidate_id": "cand_123456abcdef", "candidate_head_sha": strings.Repeat("a", 40)}
	choice := object{"source": source, "policies": object{}, "route": "competition", "token": strings.Repeat("a", 64)}
	cases := []struct {
		method string
		args   []any
		code   string
	}{
		{"projectNotes", []any{"w_old"}, "UNKNOWN_HANDLE"},
		{"advanceQueue", []any{"msn_abcdef123456"}, "UNKNOWN_HANDLE"},
		{"getProjectBill", []any{"msn_abcdef123456"}, "UNKNOWN_HANDLE"},
		{"getVersionFileChanges", []any{object{"mission_handle": mission, "candidate_id": "cand_1", "candidate_head_sha": "HEAD"}}, "STALE_VERSION"},
		{"previewIteration", []any{mission, float64(1.5), "修改网页", object{"source": nil, "policies": object{}}}, "INVALID_WISH"},
		{"submitWish", []any{mission, float64(2), "修改网页", nil, choice}, "INVALID_WISH"},
	}
	for _, tc := range cases {
		t.Run(tc.method, func(t *testing.T) {
			result, err := c.Call(tc.method, object{"args": tc.args})
			if err != nil {
				t.Fatal(err)
			}
			actual, ok := asObject(result)["error"].(*bridgeError)
			if !ok || actual.Code != tc.code {
				t.Fatalf("got %v, expected %s", result, tc.code)
			}
		})
	}
}

func TestCompetitionIterationRechecksPreviewAndConfirmsBeforeLaunch(t *testing.T) {
	t.Setenv("NICE_MYGO_PROVIDERS", "all")
	const parent = "msn_123456abcdef"
	const child = "msn_abcdef123456"
	const workspace = "w_current"
	const root = `D:\chosen`
	token := strings.Repeat("a", 64)
	var confirm, dispatched int
	c := liveTestClient(t, func(rpc testRPC) object {
		switch rpc.Method {
		case "preview_iteration":
			choice := asObject(rpc.Params["iteration"])
			if len(choice) != 2 || rpc.Params["workspace_handle"] != workspace {
				t.Errorf("unbound iteration preview: %v", rpc.Params)
			}
			return object{"token": token, "recommended": "competition", "options": []any{
				object{"id": "competition", "delivery_mode": "competition"},
			}}
		case "continue_wish":
			dispatched++
			if rpc.Params["competition_confirmed"] != true {
				t.Errorf("confirmation was dropped: %v", rpc.Params)
			}
			return object{"summary": object{"mission_id": child, "mission_handle": child,
				"parent_mission_id": parent, "workspace_handle": workspace}, "mission": object{"repo_root": root}}
		default:
			t.Errorf("unexpected iteration RPC: %v", rpc.Method)
			return nil
		}
	})
	c.repo, c.workspace = root, object{"git_isolation_ok": true}
	c.live.handle, c.live.modelReady = workspace, true
	c.live.missions = map[string]struct{}{parent: {}}
	c.live.confirm = func(action, _ string) bool {
		confirm++
		return action == "launch_competition" && confirm > 1
	}
	for _, trial := range []struct {
		token string
		code  string
	}{
		{strings.Repeat("b", 64), "ITERATION_CHANGED"},
		{token, "APPROVAL_CANCELLED"},
		{token, ""},
	} {
		result, err := c.Call("submitWish", object{"args": []any{parent, float64(2), "两个方案", nil,
			object{"source": nil, "policies": object{}, "route": "auto", "token": trial.token}}})
		if err != nil {
			t.Fatal(err)
		}
		got, _ := asObject(result)["error"].(*bridgeError)
		if trial.code == "" && asObject(result)["ok"] != true || trial.code != "" && (got == nil || got.Code != trial.code) {
			t.Fatalf("unexpected response for %q: %v", trial.code, result)
		}
	}
	if confirm != 2 || dispatched != 1 {
		t.Fatalf("got %d confirmations and %d dispatches", confirm, dispatched)
	}
}

func TestBoundProjectBill(t *testing.T) {
	const mid = "msn_123456abcdef"
	const repo = `D:\chosen`
	c := liveTestClient(t, func(rpc testRPC) object {
		if rpc.Method != "project_bill" || rpc.Params["mission_id"] != mid || rpc.Params["workspace_handle"] != "w_current" || rpc.Params["repo_path"] != repo {
			t.Errorf("unbound bill request: %v", rpc)
		}
		return object{"mission_id": mid}
	})
	c.repo, c.live.handle = repo, "w_current"
	c.live.missions = map[string]struct{}{mid: {}}
	request := object{"args": []any{mid}}
	got, err := c.Call("getProjectBill", request)
	if err != nil || asObject(got)["ok"] != true || asObject(asObject(got)["bill"])["mission_id"] != mid {
		t.Fatal(got, err)
	}
	c.closing.Store(true)
	got, err = c.Call("getProjectBill", request)
	if err != nil || asObject(got)["error"].(*bridgeError).Code != "BILL_UNAVAILABLE" {
		t.Fatal(got, err)
	}
}
