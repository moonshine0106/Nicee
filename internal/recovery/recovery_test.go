package recovery

import (
	"encoding/json"
	"reflect"
	"slices"
	"testing"
)

func TestTakeover(t *testing.T) {
	// Windows FILETIME ticks must not round-trip through float64.
	r := ownerRequest{Status: "running", Worker: identity{new(int64(19)), new(int64(134471104151000001)), "alive"}}
	r.CurrentWorker = r.Worker
	check := func(want string) {
		t.Helper()
		data, _ := json.Marshal(r)
		v, err := Handle("recovery.owner", data)
		if err != nil || v.(map[string]any)["decision"] != want {
			t.Fatalf("%s: got %v %v", want, v, err)
		}
	}
	check("advance")
	r.CurrentWorker.Created = new(int64(134471104151000002))
	check("OWNER_TREE_STILL_ALIVE")
	r.Force = true
	check("OWNER_TREE_STILL_ALIVE")
	r.Worker.State = "dead"
	check("INVALID_FORCE_TAKEOVER_STATE")
	r.Force = false
	check("OWNER_TREE_EXIT_UNPROVEN")
	r.Worker.State = "unknown"
	check("OWNER_TREE_EXIT_UNPROVEN")
	r.Status = "paused_for_human"
	r.PauseReason = "OWNER_TREE_EXIT_UNPROVEN"
	r.Force = true
	check("advance")
	r.Supervisor = identity{new(int64(20)), nil, "alive"}
	check("OWNER_TREE_STILL_ALIVE")
	r.Cleaned = true
	check("advance")
	r.Status = "completed"
	check("ALREADY_TERMINAL")
	r.MergeStatuses = []string{"ref_landed"}
	check("advance")
}

func TestPlan(t *testing.T) {
	r := planRequest{Status: "running", Nodes: []node{
		{ID: "a", Status: "running", Kind: "plan"},
		{ID: "b", Status: "running", Kind: "execute", Mode: "modify_code"},
		{ID: "c", Status: "running", Kind: "execute", Mode: "modify_code", HasWorktree: true},
		{ID: "d", Status: "completed", Kind: "execute", Mode: "modify_code", HasWorktree: true},
		{ID: "e", Status: "awaiting_approval", Kind: "execute", Mode: "modify_code"},
		{ID: "f", Status: "awaiting_approval", Kind: "execute", Mode: "modify_code", Authorized: true},
		{ID: "g", Status: "paused_unknown", Kind: "execute", Mode: "modify_code"},
	}}
	check := func(finish string, actions map[string]string) {
		t.Helper()
		got, err := r.plan()
		if err != nil || !reflect.DeepEqual(got, map[string]any{"actions": actions, "finish": finish}) {
			t.Fatalf("got %v %v", got, err)
		}
	}
	check("sync", map[string]string{"a": "reset_read", "b": "pause_missing", "c": "inspect", "f": "resume_candidate"})
	r.Status = "completed"
	check("preserve", map[string]string{})
	r.SyncStatus = "needs_human_sync"
	check("pause", map[string]string{})
	r.Status = "running"
	r.Nodes[0].Kind = ""
	if _, err := r.plan(); err == nil {
		t.Fatal("unknown node was replayable")
	}
	r.Nodes[0] = r.Nodes[1]
	if _, err := r.plan(); err == nil {
		t.Fatal("duplicate node was replayable")
	}
}

func TestWriteSafety(t *testing.T) {
	for _, c := range []struct {
		w       worktree
		state   string
		actions []string
	}{
		{worktree{}, "worktree_missing", []string{"retry_clean", "abort"}},
		{worktree{true, true, "a", "a", ""}, "interrupted_clean", []string{"retry_clean", "abort"}},
		{worktree{true, false, "b", "a", "candidate"}, "dirty_uncommitted", []string{"commit_and_continue", "retry_clean", "abort"}},
		{worktree{true, true, "b", "a", ""}, "committed_unregistered", []string{"adopt_committed_candidate", "retry_clean", "abort"}},
		{worktree{true, true, "b", "a", "candidate"}, "already_registered", []string{}},
	} {
		p := c.w.classify()
		if p.State != c.state || !reflect.DeepEqual(p.Actions, c.actions) {
			t.Fatalf("%s got %v", c.state, p)
		}
		for _, a := range []string{"commit_and_continue", "adopt_committed_candidate", "retry_clean", "abort", "force"} {
			if (actionRequest{a, p.State}).allowed() != slices.Contains(c.actions, a) {
				t.Fatalf("%s: %s", p.State, a)
			}
		}
		r := writeRequest{p.State, true, true}
		if c.state == "already_registered" {
			if r.nextStatus() != "ready" {
				t.Fatal("registered candidate lost")
			}
			r.Authorized = false
			if r.nextStatus() != "awaiting_approval" {
				t.Fatal("protected path bypass")
			}
			r.Registered = false
		}
		if r.nextStatus() != "paused_unknown" {
			t.Fatalf("unsafe replay %s", p.State)
		}
	}
}

func TestManual(t *testing.T) {
	id := identity{new(int64(4)), new(int64(123)), "alive"}
	m := manualRequest{Owner: ownerRequest{Status: "paused_for_human", Worker: id, CurrentWorker: id}, Action: "abort",
		Node: node{Kind: "execute", Mode: "modify_code", Status: "paused_unknown", Attempt: 2}, Generation: 11}
	check := func(want string) {
		t.Helper()
		if got := m.authorize(); got != want {
			t.Fatalf("want %s got %s", want, got)
		}
	}
	check("allowed")
	m.ExpectedAttempt = new(1)
	check("STALE_NODE_ATTEMPT")
	m.ExpectedGeneration = new(int64(10))
	check("STALE_MISSION_GENERATION")
	m.Owner.CurrentWorker.Created = nil
	check("OWNER_TREE_STILL_ALIVE")
	m.Owner.Worker.State = "dead"
	check("OWNER_TAKEOVER_REQUIRED")
	m.Owner.CurrentWorker = id
	m.ExpectedAttempt = nil
	m.ExpectedGeneration = nil
	m.Node.Mode = "answer"
	check("INVALID_NODE_RECOVERY_STATE")
	m.Node.Mode = "modify_code"
	m.Owner.Status = "cancelled"
	check("INVALID_NODE_RECOVERY_STATE")
	m.Action = "force"
	check("INVALID_ARGS")
}
