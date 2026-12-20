package queue

import (
	"encoding/json"
	"testing"
)

func decide(t *testing.T, op string, q request) any {
	t.Helper()
	raw, err := json.Marshal(q)
	if err != nil {
		t.Fatal(err)
	}
	got, err := Handle("queue."+op, raw)
	if err != nil {
		t.Fatal(err)
	}
	return got
}

func TestFIFOAndProjectExclusion(t *testing.T) {
	q := request{ID: "z", Runs: []run{
		{ID: "a", Status: "queued", Row: 14, After: "p"},
		{ID: "z", Status: "queued", Row: 9, After: "p"},
		{ID: "p", Status: "completed", Row: 1},
	}}
	if decide(t, "front", q).(map[string]string)["front"] != "z" ||
		decide(t, "tail", q).(map[string]string)["tail"] != "a" {
		t.Fatal("queue did not use SQLite insertion order")
	}
	check := func(want bool) {
		t.Helper()
		if decide(t, "claim", q).(map[string]bool)["eligible"] != want {
			t.Fatalf("%+v expected eligible=%v", q, want)
		}
	}
	check(true)
	q.Proceed = true
	q.ID = "a"
	check(false)
	q.ID = "z"
	q.CandidateBusy = true
	check(false)
	q.CandidateBusy, q.MissionBusy = false, true
	check(false)
	q.MissionBusy = false
	q.Runs = append(q.Runs, run{ID: "other", Row: 7})
	for _, status := range []string{"running", "paused_for_human", "unknown"} {
		q.Runs[3].Status = status
		check(false)
	}
}

func TestDependencyAndExplicitProceed(t *testing.T) {
	for _, tc := range []struct {
		status, mode, want string
		auto, explicit     bool
	}{
		{"completed", "auto", "completed", true, true},
		{"completed", "competition", "awaiting_merge", false, false},
		{"completed", "confirm", "awaiting_merge", false, false},
		{"running", "confirm", "running", false, false},
		{"failed", "", "failed", false, true},
		{"cancelled", "", "cancelled", false, true},
		{"", "", "missing", false, true},
	} {
		t.Run(tc.want+"_"+tc.mode, func(t *testing.T) {
			q := request{ID: "job", Runs: []run{{ID: "job", Status: "queued", Row: 2, After: "parent"}}}
			if tc.status != "" {
				q.Runs = append(q.Runs, run{ID: "parent", Row: 1, Status: tc.status, Delivery: tc.mode, Ready: 1})
			}
			if dep := decide(t, "dependency", q).(map[string]string); dep["status"] != tc.want {
				t.Fatalf("dependency = %v, want %s", dep, tc.want)
			}
			for _, proceed := range []bool{false, true} {
				q.Proceed = proceed
				want := tc.auto || (proceed && tc.explicit)
				if decide(t, "claim", q).(map[string]bool)["eligible"] != want {
					t.Fatalf("proceed=%v, want eligible=%v", proceed, want)
				}
			}
		})
	}
}

func TestIterationLineageAndPendingMerge(t *testing.T) {
	q := request{Runs: []run{
		{ID: "first", Status: "completed", Row: 1, Delivery: "confirm", Ready: 1},
		{ID: "second", Status: "failed", Row: 2, Source: "first"},
	}}
	check := func(tail, code string) {
		t.Helper()
		got := decide(t, "tail", q).(map[string]string)
		if got["tail"] != tail || got["code"] != code {
			t.Fatalf("tail=%v, want %q, %q", got, tail, code)
		}
	}
	check("first", "")
	q.Runs[1].Status = "completed"
	check("", "")
	q.Source = "second"
	check("", "ITERATION_CHANGED")
	q.Parent = q.Source
	q.Runs[0].Status = "paused_for_human"
	check("", "")
	q.Runs = append(q.Runs, run{ID: "unrelated", Status: "paused_for_human", Row: 3})
	check("", "ITERATION_BUSY")
	q.Runs[1].Status = "running"
	check("", "ITERATION_CHANGED")
}

func TestInvalidSnapshotFailsClosed(t *testing.T) {
	for _, raw := range []string{
		`{}`,
		`{"mission_id":"x","runs":[{"mission_id":"x","status":"queued"}],"proceed":true}`,
		`{"runs":[{"mission_id":"x","status":"failed"},{"mission_id":"x","status":"completed"}]}`,
	} {
		if _, err := Handle("queue.claim", json.RawMessage(raw)); err == nil {
			t.Fatalf("accepted %s", raw)
		}
	}
}
