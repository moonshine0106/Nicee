package dag

import (
	"encoding/json"
	"slices"
	"testing"
)

func check(t *testing.T, op string, s snapshot, nodes, queue []string) {
	t.Helper()
	raw, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	answer, err := Handle(op, raw)
	if err != nil {
		t.Fatal(err)
	}
	got := answer.(decision)
	if got.Nodes == nil || (op == "dag.dispatch" && got.Queue == nil) ||
		!slices.Equal(got.Nodes, nodes) || !slices.Equal(got.Queue, queue) {
		t.Fatalf("%s got %+v, want nodes %v queue %v", op, got, nodes, queue)
	}
}

func TestPromote(t *testing.T) {
	s := snapshot{
		States: map[string]string{
			"root": "pending", "reader": "pending", "peer": "pending", "join": "pending", "review": "awaiting_approval",
		},
		Parents: map[string][]string{
			"reader": {}, "root": {}, "peer": {"reader"}, "join": {"root", "peer"}, "review": {"root"},
		},
		Candidates: []string{"root", "reader", "peer", "join", "review", "reader"},
	}
	check(t, "dag.promote", s, []string{"root", "reader"}, nil)
	s.States["root"], s.States["reader"] = "completed", "completed"
	check(t, "dag.promote", s, []string{"peer"}, nil)
	s.States["peer"] = "completed"
	check(t, "dag.promote", s, []string{"join"}, nil)
	// An upstream rework invalidates readiness, even after a previous decision.
	s.States["root"] = "ready"
	check(t, "dag.promote", s, nil, nil)
}

func TestDispatch(t *testing.T) {
	s := snapshot{
		States: map[string]string{"a": "ready", "b": "ready", "c": "ready", "d": "ready",
			"retry": "ready", "wait": "ready", "done": "completed", "blocked": "blocked", "paused": "awaiting_human"},
		Queue:  []string{"blocked", "b", "wait", "done", "retry", "d", "b", "paused", "c", "a"},
		Active: []string{"retry"}, Cooldown: []string{"wait"},
	}
	for limit := 1; limit <= 4; limit++ {
		s.Limit = limit
		work := []string{"b", "d", "c", "a"}
		left := append([]string{"retry"}, work[limit-1:]...)
		if limit == 1 {
			left = []string{"b", "retry", "d", "c", "a"}
		}
		check(t, "dag.dispatch", s, work[:limit-1], left)
	}
	s.Active, s.Cooldown = nil, nil
	check(t, "dag.dispatch", s, []string{"b", "wait", "retry", "d"}, []string{"c", "a"})
}

func TestBlockOnlyDescendants(t *testing.T) {
	s := snapshot{
		Failed:   "root",
		States:   map[string]string{"root": "failed", "x": "ready", "y": "completed", "z": "pending", "independent": "pending"},
		Children: map[string][]string{"root": {"x", "y"}, "x": {"z"}, "y": {"z"}, "z": {}},
	}
	check(t, "dag.block", s, []string{"x", "z"}, nil)
}

func TestRejectBadSnapshot(t *testing.T) {
	for _, tc := range []struct{ op, raw string }{
		{"dag.unknown", `{"states":{"a":"pending"}}`},
		{"dag.promote", `{"states":{"a":"pending"},"candidates":["a"]}`},
		{"dag.dispatch", `{"states":{"a":"ready"},"limit":5}`},
		{"dag.dispatch", `{"states":{"a":"ready"},"limit":0}`},
		{"dag.dispatch", `{"states":{"a":"ready"},"limit":2,"active":["a","a"]}`},
		{"dag.block", `{"states":{"a":"completed"},"failed":"a"}`},
	} {
		if _, err := Handle(tc.op, json.RawMessage(tc.raw)); err == nil {
			t.Errorf("accepted %s %s", tc.op, tc.raw)
		}
	}
}
