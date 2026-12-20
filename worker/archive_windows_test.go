package worker

import "testing"

func TestLegacyHistoryUsesOnlyBoundWorkspace(t *testing.T) {
	calls := 0
	c := liveTestClient(t, func(rpc testRPC) object {
		calls++
		if rpc.Method != "legacy_history" || len(rpc.Params) != 2 ||
			rpc.Params["workspace_handle"] != "w_active" || rpc.Params["repo_path"] != `D:\test-project` {
			t.Errorf("unexpected legacy read: %v", rpc)
		}
		return object{"missions": []any{object{"mission_id": "msn_123456abcdef", "title": "Existing history"}},
			"has_more": true}
	})
	c.live.handle, c.repo = "w_active", `D:\test-project`
	if got := c.legacyHistory("w_stale"); got["ok"] != false || calls != 0 {
		t.Fatalf("stale workspace allowed: %v, %d calls", got, calls)
	}
	if got := c.legacyHistory("w_active"); got["ok"] != true || got["has_more"] != true ||
		len(got["missions"].([]any)) != 1 || calls != 1 {
		t.Fatalf("legacy read failed: %v, %d calls", got, calls)
	}
}
