package queue

import "testing"

func eligible(t *testing.T, q Snapshot) bool {
	t.Helper()
	ok, err := q.Claimable()
	if err != nil {
		t.Fatal(err)
	}
	return ok
}

func TestFIFOAndProjectExclusion(t *testing.T) {
	q := Snapshot{ID: "z", Runs: []Run{
		{ID: "a", Status: "queued", Row: 14, After: "p"},
		{ID: "z", Status: "queued", Row: 9, After: "p"},
		{ID: "p", Status: "completed", Row: 1},
	}}
	if tail, code, err := q.Tail(); err != nil || code != "" || q.front() != "z" || tail != "a" {
		t.Fatal("queue did not use SQLite insertion order")
	}
	check := func(want bool) {
		t.Helper()
		if eligible(t, q) != want {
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
	q.Runs = append(q.Runs, Run{ID: "other", Row: 7})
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
			q := Snapshot{ID: "job", Runs: []Run{{ID: "job", Status: "queued", Row: 2, After: "parent"}}}
			if tc.status != "" {
				q.Runs = append(q.Runs, Run{ID: "parent", Row: 1, Status: tc.status, Delivery: tc.mode, Ready: 1})
			}
			if dep, err := q.Dependency(); err != nil || dep["status"] != tc.want {
				t.Fatalf("dependency = %v, want %s", dep, tc.want)
			}
			for _, proceed := range []bool{false, true} {
				q.Proceed = proceed
				want := tc.auto || (proceed && tc.explicit)
				if eligible(t, q) != want {
					t.Fatalf("proceed=%v, want eligible=%v", proceed, want)
				}
			}
		})
	}
}

func TestIterationLineageAndPendingMerge(t *testing.T) {
	q := Snapshot{Runs: []Run{
		{ID: "first", Status: "completed", Row: 1, Delivery: "confirm", Ready: 1},
		{ID: "second", Status: "failed", Row: 2, Source: "first"},
	}}
	check := func(tail, code string) {
		t.Helper()
		a, b, err := q.Tail()
		if err != nil || a != tail || b != code {
			t.Fatalf("tail=%q,%q,%v want %q,%q", a, b, err, tail, code)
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
	q.Runs = append(q.Runs, Run{ID: "unrelated", Status: "paused_for_human", Row: 3})
	check("", "ITERATION_BUSY")
	q.Runs[1].Status = "running"
	check("", "ITERATION_CHANGED")
}

func TestInvalidSnapshotFailsClosed(t *testing.T) {
	for _, q := range []Snapshot{
		{}, {ID: "x", Runs: []Run{{ID: "x", Status: "queued"}}, Proceed: true},
		{Runs: []Run{{ID: "x", Status: "failed"}, {ID: "x", Status: "completed"}}},
	} {
		if _, err := q.Claimable(); err == nil {
			t.Fatal(q)
		}
	}
	if _, err := FromRows([]map[string]any{{"source": true, "seq": int64(1), "review_ready": int64(0)}}); err == nil {
		t.Fatal("malformed source")
	}
}
