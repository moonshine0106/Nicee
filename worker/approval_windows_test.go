package worker

import (
	"strings"
	"testing"
)

func TestMyGoLiveApprovalRechecksPendingAfterNativeConsent(t *testing.T) {
	const missionID = "msn_123456abcdef"
	const original = "apr_123456abcdef"
	const successor = "apr_123456fedcba"
	hash := strings.Repeat("a", 64)
	pendingID := original
	mutations := 0
	c := liveTestClient(t, func(rpc testRPC) object {
		switch rpc.Method {
		case "get_mission_detail":
			return object{
				"summary": object{"mission_id": missionID, "mission_handle": missionID, "workspace_handle": "w_test",
					"owner_generation": float64(1)},
				"mission": object{"repo_root": `D:\approval-fixture`},
				"pending_approval": object{"approval_id": pendingID, "approval_handle": pendingID,
					"mission_id": missionID, "mission_handle": missionID, "owner_generation": float64(1),
					"operation_summary_sha256": hash, "operation_kind": "command_execution",
					"operation_summary": "Run tests", "command_preview": "test runner"},
			}
		case "resolve_approval":
			mutations++
			if rpc.Params["approval_id"] != original || rpc.Params["owner_generation"] != float64(1) ||
				rpc.Params["operation_summary_sha256"] != hash || rpc.Params["repo_path"] != `D:\approval-fixture` ||
				rpc.Params["workspace_handle"] != "w_test" || rpc.Params["approved"] != nil || rpc.Params["command"] != nil {
				t.Errorf("unexpected approval data %v", rpc.Params)
			}
			approved := rpc.Params["decision"] == "approve"
			if rpc.Params["human_confirmed_native_dialog"] != approved {
				t.Errorf("modified browser flag was forwarded: %v", rpc.Params)
			}
			return object{"resolved": true, "approval_id": original, "approved": approved,
				"pending_approval": object{"approval_id": successor}}
		default:
			t.Errorf("unexpected RPC %v", rpc)
			return nil
		}
	})
	c.repo, c.live.handle = `D:\approval-fixture`, "w_test"
	c.live.missions = map[string]struct{}{missionID: {}}
	req := desktopRequest(t, "resolveApproval")
	req["human_confirmed_native_dialog"], req["approved"], req["command"] = true, true, "bogus"
	req["mission_handle"] = "stale"
	response, err := c.Call("resolveApproval", object{"args": []any{req}})
	if err != nil || asObject(response)["approved"] != false || asObject(response)["ok"] != false || mutations != 0 {
		t.Fatal("stale approval did not fail closed", response, err)
	}
	req["mission_handle"] = missionID
	if got := c.resolveLiveApproval(req); got["error"].(*bridgeError).Code != "NATIVE_CONFIRMATION_REQUIRED" {
		t.Fatalf("renderer flag bypassed native guard: %v", got)
	}
	c.live.confirm = func(action, summary string) bool {
		if action != "resolveApproval" || !strings.Contains(summary, "test runner") || !strings.Contains(summary, hash) {
			t.Errorf("unexpected native approval summary %q, %q", action, summary)
		}
		pendingID = successor
		return true
	}
	if got := c.resolveLiveApproval(req); got["error"].(*bridgeError).Code != "APPROVAL_NOT_ACTIVE" {
		t.Fatalf("successor prompt did not invalidate native approval: %v", got)
	}
	pendingID = original
	c.live.confirm = func(_, _ string) bool { return true }
	if got := c.resolveLiveApproval(req); got["ok"] != true || got["approved"] != true ||
		got["approval_id"] != original || got["mission"] != nil || got["pending_approval"] != nil {
		t.Fatalf("wrong approval acknowledgement: %v", got)
	}
	c.live.confirm = func(_, _ string) bool { t.Error("denial should not require native approval"); return false }
	req["decision"] = "deny"
	if got := c.resolveLiveApproval(req); got["ok"] != true || got["approved"] != false || mutations != 2 {
		t.Fatalf("wrong denial acknowledgement: %v (%d writes)", got, mutations)
	}
}
