package orchestration

import (
	"testing"
)

func TestFinishPriority(t *testing.T) {
	s := Snapshot{Nodes: []Node{
		{Status: "awaiting_human", Error: "HUMAN"},
		{Status: "paused_conflict"},
		{Status: "paused_unknown"},
	}, Failed: true}
	check := func(want Result) {
		t.Helper()
		if got := s.disposition(); got != want {
			t.Fatalf("got %+v, want %+v", got, want)
		}
	}
	check(Result{"paused_for_human", "CANDIDATE_MERGE_CONFLICT", false})
	s.Nodes = s.Nodes[:1]
	check(Result{"paused_for_human", "HUMAN", false})
	s.Nodes = s.Nodes[:0]
	check(Result{"failed", "WORKFLOW_NODE_FAILED", false})
	s.Suspended, s.StopSignal = true, true
	check(Result{"paused_for_human", "WORKER_SHUTDOWN_PAUSED", true})
	s.Cancelled = true
	check(Result{"cancelled", "ABORTED_BY_USER", false})
	s = Snapshot{}
	check(Result{"verify_delivery", "", false})
}

func TestRejectInvalidSnapshots(t *testing.T) {
	for _, nodes := range [][]Node{
		nil, {{ID: "x", Status: "running", Attempt: 1}, {ID: "x", Status: "ready", Attempt: 2}},
		{{ID: "x", Status: "unknown", Attempt: 1}}, {{ID: "x", Status: "ready"}},
	} {
		if _, err := (Snapshot{Nodes: nodes}).Finish(); err == nil {
			t.Error("accepted", nodes)
		}
	}
}

func TestRetryLimits(t *testing.T) {
	for r, want := range map[Retry]string{
		{Cause: "cooldown", Limit: 1, MaxWait: 2}:                              "pause",
		{Cause: "rate_limit", Count: 1, Limit: 1, Delay: new(2.0), MaxWait: 2}: "pause",
		{Cause: "rate_limit", Limit: 1, Delay: new(2.0), MaxWait: 2}:           "wait",
		{Cause: "cooldown", Count: 1, Limit: 1, Delay: new(2.0), MaxWait: 2}:   "wait",
		{Cause: "cooldown", Count: 1, Limit: 1, Delay: new(3.0), MaxWait: 2}:   "pause",
		{Cause: "interruption", Recovered: true}:                               "pause",
		{Cause: "interruption"}:                                                "retry",
		{Cause: "rate_limit", Review: true, QuotaExhausted: true}:              "quota",
	} {
		if got, err := r.Action(); err != nil || got != want {
			t.Fatal(r, got, err)
		}
	}
}
