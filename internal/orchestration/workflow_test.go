package orchestration

import (
	"encoding/json"
	"reflect"
	"testing"
)

func TestLoopTransitions(t *testing.T) {
	due := []cooldown{
		{ID: "old", Until: 10, Ready: false},
		{ID: "check", Until: 11, Ready: true, Provider: "codex"},
		{ID: "ready", Until: 12, Ready: true, Provider: "other"},
		{ID: "later", Until: 15, Ready: true},
	}
	for _, tc := range []struct {
		s       step
		action  string
		timeout float64
	}{
		{step{Phase: "turn"}, "stop", 0},
		{step{Phase: "turn", Owned: true, Cancel: true}, "cancel", 0},
		{step{Phase: "turn", Owned: true}, "prepare", 0},
		{step{Phase: "prepared", Owned: true, Cancel: true}, "cancel", 0},
		{step{Phase: "dispatched", Active: 1}, "wait_tasks", 0},
		{step{Phase: "dispatched", Active: 2, Cooldowns: due, Now: 4}, "wait_tasks", 6},
		{step{Phase: "dispatched", Cooldowns: due, Now: 4}, "wait_timer", 0.25},
		{step{Phase: "dispatched", Cooldowns: due, Now: 11}, "wait_timer", 0.01},
		{step{Phase: "dispatched"}, "recheck", 0},
		{step{Phase: "rechecked", Ready: 1}, "continue", 0},
		{step{Phase: "rechecked", Ready: 1, Cancel: true}, "close", 0},
		{step{Phase: "retired", Status: "completed"}, "promote", 0},
		{step{Phase: "retired", Status: "failed"}, "block", 0},
		{step{Phase: "retired", Status: "ready"}, "none", 0},
	} {
		c, err := tc.s.next()
		if err != nil || c.Action != tc.action || (c.Timeout == nil) != (tc.timeout == 0) ||
			c.Timeout != nil && *c.Timeout != tc.timeout {
			t.Errorf("%+v got %+v %v", tc, c, err)
		}
	}
	s := step{Phase: "prepared", Owned: true, Now: 12, Cooldowns: due, CanRefresh: true}
	c, err := s.next()
	if err != nil || c.Action != "dispatch" || !reflect.DeepEqual(c.Due, []action{
		{"old", "discard"}, {"check", "refresh"}, {"ready", "enqueue"},
	}) {
		t.Fatal(c, err)
	}
}

func TestRestoreAndExternalAttemptOrder(t *testing.T) {
	rows := []node{
		{ID: "a", Status: "running", Write: true, Attempt: 1},
		{ID: "b", Status: "running", Attempt: 1},
		{ID: "c", Status: "ready", Attempt: 1},
		{ID: "d", Status: "failed", Attempt: 2},
	}
	s := snapshot{Nodes: rows}
	r, err := s.reconcile(true)
	if err != nil || !reflect.DeepEqual(r, map[string]any{"actions": []action{
		{"a", "inspect"}, {"b", "reset"}, {"c", "enqueue"},
	}, "failed": true}) {
		t.Fatal(r, err)
	}

	s.Active = []string{"b"}
	s.Cooling = []string{"c"}
	s.Attempts = map[string]int{"a": 2, "b": 1, "c": 1, "d": 1}
	s.States = map[string]string{"a": "pending", "b": "running", "c": "pending", "d": "completed"}
	rows[0].Status = "ready"
	rows[1].Status = "completed"
	rows[3].Status = "ready"
	r, err = s.reconcile(false)
	if err != nil || !reflect.DeepEqual(r, map[string]any{"actions": []action{{"d", "replace"}}, "failed": false}) {
		t.Fatal(r, err)
	}
	s.Target = "d"
	s.Path = []string{"d", "b", "a"}
	s.Requested = 2
	r, err = s.change()
	if err != nil || !reflect.DeepEqual(r, map[string]any{"nodes": []string{}}) {
		t.Fatal(r, err)
	}
	s.Active = nil
	r, err = s.change()
	if err != nil || !reflect.DeepEqual(r, map[string]any{"nodes": []string{"d", "b"}}) {
		t.Fatal(r, err)
	}
}

func TestFinishPriority(t *testing.T) {
	s := snapshot{Nodes: []node{
		{Status: "awaiting_human", Error: "HUMAN"},
		{Status: "paused_conflict"},
		{Status: "paused_unknown"},
	}, Failed: true}
	check := func(want disposition) {
		t.Helper()
		if got := s.disposition("workflow.finish"); got != want {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	}
	check(disposition{"paused_for_human", "CANDIDATE_MERGE_CONFLICT", false})
	s.Nodes = s.Nodes[:1]
	check(disposition{"paused_for_human", "HUMAN", false})
	s.Nodes = s.Nodes[:0]
	check(disposition{"failed", "WORKFLOW_NODE_FAILED", false})
	s.Suspended, s.StopSignal = true, true
	check(disposition{"paused_for_human", "WORKER_SHUTDOWN_PAUSED", true})
	s.Cancelled = true
	check(disposition{"cancelled", "ABORTED_BY_USER", false})
	s = snapshot{}
	check(disposition{"verify_delivery", "", false})
}

func TestRejectInvalidSnapshots(t *testing.T) {
	for op, body := range map[string]string{
		"workflow.restore": `{"nodes":[{"id":"x","status":"running","attempt":1},{"id":"x","status":"ready","attempt":2}]}`,
		"workflow.step":    `{"phase":"unknown"}`,
		"workflow.sync":    `{"nodes":[{"id":"a","attempt":1,"status":"ready"}]}`,
		"workflow.finish":  `{}`,
		"workflow.change":  `{"target":"a","path":["b"]}`,
		"workflow.unknown": `{"nodes":[]}`,
	} {
		if _, err := Decide(op, json.RawMessage(body)); err == nil {
			t.Error("accepted", op, body)
		}
	}
}

func TestRetryLimits(t *testing.T) {
	for body, want := range map[string]string{
		`{"cause":"rate_limit","count":1,"limit":1,"delay":2,"max_wait":2}`: "pause",
		`{"cause":"rate_limit","count":0,"limit":1,"delay":2,"max_wait":2}`: "wait",
		`{"cause":"cooldown","count":1,"limit":1,"delay":2,"max_wait":2}`:   "wait",
		`{"cause":"cooldown","count":1,"limit":1,"delay":3,"max_wait":2}`:   "pause",
		`{"cause":"interruption","recovered":true}`:                         "pause",
		`{"cause":"interruption","count":0}`:                                "retry",
		`{"cause":"rate_limit","review":true,"quota_exhausted":true}`:       "quota",
	} {
		got, err := Decide("workflow.retry", json.RawMessage(body))
		if err != nil || !reflect.DeepEqual(got, map[string]string{"action": want}) {
			t.Fatal(body, got, err)
		}
	}
}

func TestDeliveryRoute(t *testing.T) {
	d := delivery{HasWrites: true, Automatic: true}
	if d.route() != "automatic" {
		t.Fatal(d)
	}
	d.Policy, d.Signed = true, true
	if d.route() != "skip" {
		t.Fatal("missing policy version")
	}
	d.Version = true
	if d.route() != "policy" {
		t.Fatal(d)
	}
	d.Mode = "candidate"
	if d.route() != "skip" {
		t.Fatal("candidate mode")
	}
	d.Mode, d.Manual = "", true
	if d.route() != "skip" {
		t.Fatal("manual only")
	}
}
