package worker

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestMyGoForcedRecoveryRequiresNativeConsentAndFreshGeneration(t *testing.T) {
	const id = "msn_123456abcdef"
	generation := float64(2)
	requests := 0
	c := liveTestClient(t, func(rpc testRPC) object {
		snapshot := object{
			"summary": object{"mission_id": id, "mission_handle": id, "workspace_handle": "w_live",
				"owner_generation": generation, "pause_reason": "OWNER_TREE_EXIT_UNPROVEN", "status": "paused_for_human"},
			"mission": object{"repo_root": `D:\project`},
		}
		if rpc.Method == "recover_mission" {
			requests++
			if rpc.Params["human_confirmed_native_dialog"] != true || rpc.Params["workspace_handle"] != "w_live" ||
				rpc.Params["owner_generation"] != generation || rpc.Params["confirm_takeover"] != nil {
				t.Errorf("unexpected recovery payload %v", rpc.Params)
			}
		} else if rpc.Method != "get_mission_detail" {
			t.Errorf("unexpected RPC %v", rpc)
		}
		return snapshot
	})
	c.repo = `D:\project`
	c.live.handle = "w_live"
	c.live.missions = map[string]struct{}{id: {}}
	req := desktopRequest(t, "recoverMission")
	req["human_confirmed_native_dialog"] = true
	call := func() object {
		out, err := c.Call("recoverMission", object{"args": []any{req}})
		if err != nil {
			t.Fatal(err)
		}
		return asObject(out)
	}
	if got := call(); got["ok"] != false || got["cancelled"] != true {
		t.Fatalf("renderer consent passed: %v", got)
	}
	c.live.confirm = func(method, prompt string) bool {
		if method != "recoverMission" || !strings.Contains(prompt, id) || !strings.Contains(prompt, c.repo) {
			t.Errorf("native prompt missing task context: %q", prompt)
		}
		generation++
		return true
	}
	if got := call(); got["error"].(*bridgeError).Code != "STALE_GENERATION" {
		t.Fatalf("stale consent passed: %v", got)
	}
	c.live.confirm = func(_, _ string) bool { return true }
	req["owner_generation"] = generation
	if got := call(); got["ok"] != true || requests != 1 {
		t.Fatalf("fresh native consent failed: %v, %d writes", got, requests)
	}
}

func TestMyGoProtectedRecoveryRejectsCandidateOrBaseMismatch(t *testing.T) {
	id, candidateID := "msn_123456abcdef", "cnd_example"
	head, base := strings.Repeat("a", 40), strings.Repeat("b", 40)
	candidate := object{"candidate_id": candidateID, "mission_id": id, "status": "active", "protected_paths_touched": []any{"config/settings.json"},
		"candidate_head_sha": head, "target_base_commit_sha": base}
	detail := object{"summary": object{"mission_id": id}, "workflow_run": object{"candidates": []any{candidate}}}
	req := object{"candidate_id": candidateID, "expected_candidate_head_sha": head, "expected_target_base_sha": base}
	if _, err := recoveryProtectedCandidate(req, detail); err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"expected_candidate_head_sha", "expected_target_base_sha"} {
		original := req[field]
		req[field] = strings.Repeat("c", 40)
		if _, err := recoveryProtectedCandidate(req, detail); err == nil {
			t.Fatalf("%s mismatch accepted", field)
		}
		req[field] = original
	}
	candidate["status"] = "ready_to_merge"
	if _, err := recoveryProtectedCandidate(req, detail); err != nil {
		t.Fatal(err)
	}
	var changed object
	if err := json.Unmarshal([]byte(objectJSON(detail)), &changed); err != nil {
		t.Fatal(err)
	}
	other, _ := recoveryProtectedCandidate(req, changed)
	other["protected_paths_touched"] = []any{"config/changed"}
	if sameRecoveryConfirmation("authorizeWorkflowCandidateProtectedPaths", req, detail, changed) {
		t.Fatal("paths changed during confirmation")
	}
	candidate["has_inflight_merge"] = true
	if _, err := recoveryProtectedCandidate(req, detail); err == nil {
		t.Fatal("accepted candidate with unresolved merge authorization")
	}
}

func TestMyGoProjectPolicyFreezesSelectedGate(t *testing.T) {
	c := &Client{backend: `D:\app\backend`}
	req := object{"target_branch": "main", "allowed_write_globs": []any{"src/**"},
		"expires_at": time.Now().Add(time.Hour).UTC().Format(time.RFC3339), "human_confirmed_native_dialog": true}
	policy, err := c.projectPolicyTerms(req)
	if err != nil {
		t.Fatal(err)
	}
	serialized, _ := json.Marshal(policy)
	if !strings.Contains(string(serialized), "nice:check-web") || strings.Contains(string(serialized), "human_confirmed") {
		t.Fatalf("unexpected policy terms %s", serialized)
	}
	for _, prohibited := range []object{
		{"gate_kind": "web", "gate_commands": []any{[]any{"command"}}},
		{"gate_kind": "auto"}, {"gate_source": "auto"}, {"allow_network": true}, {"auto_merge_local": true},
		{"allowed_command_prefixes": []any{[]any{true}}},
		{"expires_at": time.Now().Add(-time.Hour).UTC().Format(time.RFC3339)},
	} {
		clone := object{}
		for k, v := range req {
			clone[k] = v
		}
		for k, v := range prohibited {
			clone[k] = v
		}
		if _, err := c.projectPolicyTerms(clone); err == nil {
			t.Fatalf("prohibited policy terms passed: %v", prohibited)
		}
	}
	req["gate_kind"] = "custom"
	req["gate_commands"] = []any{[]any{"pytest", "-q"}}
	req["allowed_command_prefixes"] = []any{[]any{"pytest"}}
	policy, err = c.projectPolicyTerms(req)
	if err != nil || objectJSON(policy["gate_commands"]) != `[["pytest","-q"]]` ||
		objectJSON(policy["allowed_command_prefixes"]) != `[["pytest"]]` {
		t.Fatalf("custom policy terms changed: %v %v", policy, err)
	}
}

func TestMyGoProjectPolicyLaunchChecksFinalGateCommands(t *testing.T) {
	const id = "pol_example"
	c := liveTestClient(t, func(rpc testRPC) object {
		if rpc.Method != "get_project_policy" {
			t.Errorf("unexpected RPC %v", rpc)
		}
		return object{"policy": object{"policy_id": id, "currently_valid": true, "signed_by_human": true,
			"allow_network": false, "auto_merge_local": false,
			"frozen_gate_commands": []any{object{"argv": []any{"pytest", "-q"}}}}}
	})
	c.live.handle = "w_test"
	req := object{"project_policy_id": id}
	matched := object{"gate_commands": [][]string{{"pytest", "-q"}}, "gate_source": "manual"}
	if err := c.bindLaunchProjectPolicy(req, matched); err != nil || matched["project_policy_id"] != id {
		t.Fatalf("matching policy rejected: %v, %v", matched, err)
	}
	for _, payload := range []object{
		{"gate_commands": [][]string{{"pytest", "-v"}}, "gate_source": "manual"},
		{"gate_commands": [][]string{{"pytest", "-q"}}, "gate_source": "auto"},
		{"gate_commands": [][]string{}, "gate_source": "manual"},
	} {
		if err := c.bindLaunchProjectPolicy(req, payload); err == nil || payload["project_policy_id"] != nil {
			t.Fatalf("mismatched gate accepted: %v", payload)
		}
	}
}
