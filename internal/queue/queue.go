// Package queue decides FIFO admission and dispatch from one project's SQLite
// snapshot. No process-local queue survives between calls. The store holds
// BEGIN IMMEDIATE across the final decision and the corresponding writes.
package queue

import (
	"encoding/json"
	"errors"
	"fmt"
)

type run struct {
	ID       string `json:"mission_id"`
	Row      int64  `json:"seq"`
	Status   string `json:"status"`
	After    string `json:"after"`
	Source   string `json:"source"`
	Delivery string `json:"delivery"`
	Ready    int    `json:"review_ready"`
	Title    string `json:"title"`
}

type request struct {
	Runs          []run  `json:"runs"`
	ID            string `json:"mission_id"`
	Source        string `json:"source"`
	Parent        string `json:"parent"`
	Proceed       bool   `json:"proceed"`
	MissionBusy   bool   `json:"mission_busy"`
	CandidateBusy bool   `json:"candidate_busy"`
}

func (r run) awaitingMerge() bool {
	return r.Status == "completed" && (r.Delivery == "confirm" || r.Delivery == "competition") && r.Ready != 0
}

func (q request) front() string {
	var first run
	for _, r := range q.Runs {
		if r.Status == "queued" && (first.ID == "" || r.Row < first.Row) {
			first = r
		}
	}
	return first.ID
}

// A pinned iteration may refine its own lineage before merge, but cannot
// wait behind unrelated work that could move its target branch.
func (q request) tail(byID map[string]run) (string, string) {
	origins := make(map[string]bool)
	if q.Source != "" {
		source := byID[q.Source]
		if q.Parent != q.Source || (source.Status != "completed" && source.Status != "paused_for_human") {
			return "", "ITERATION_CHANGED"
		}
		for id := q.Source; id != "" && !origins[id]; id = byID[id].Source {
			origins[id] = true
		}
	}
	refined := make(map[string]bool)
	for _, r := range q.Runs {
		if r.Source != "" && r.Status != "failed" && r.Status != "cancelled" {
			refined[r.Source] = true
		}
	}
	var last run
	for _, r := range q.Runs {
		switch r.Status {
		case "failed", "cancelled":
			continue
		case "completed":
			if !r.awaitingMerge() || refined[r.ID] || origins[r.ID] {
				continue
			}
		case "paused_for_human":
			if origins[r.ID] {
				continue
			}
		}
		if last.ID == "" || r.Row > last.Row {
			last = r
		}
	}
	if q.Source != "" && last.ID != "" {
		return "", "ITERATION_BUSY"
	}
	return last.ID, ""
}

func dependency(r run, byID map[string]run) (map[string]string, error) {
	if r.Status != "queued" {
		return map[string]string{}, nil
	}
	if r.After == "" {
		return nil, errors.New("queued workflow is missing its predecessor ID")
	}
	p, ok := byID[r.After]
	if !ok {
		p = run{ID: r.After, Title: r.After, Status: "missing"}
	} else if p.awaitingMerge() {
		p.Status = "awaiting_merge"
	}
	return map[string]string{"mission_id": p.ID, "title": p.Title, "status": p.Status}, nil
}

func (q request) claimable(status string) bool {
	if q.ID == "" || q.ID != q.front() || q.MissionBusy || q.CandidateBusy {
		return false
	}
	switch status {
	case "completed":
	case "cancelled", "failed", "missing":
		if !q.Proceed {
			return false
		}
	default:
		return false
	}
	for _, r := range q.Runs {
		switch r.Status {
		case "completed", "cancelled", "failed", "queued":
		default:
			return false
		}
	}
	return true
}

// Handle accepts only project-scoped metadata. No prompts or file contents
// are needed for queue decisions.
func Handle(op string, raw json.RawMessage) (any, error) {
	var q request
	if err := json.Unmarshal(raw, &q); err != nil {
		return nil, err
	}
	if q.Runs == nil {
		return nil, errors.New("queue snapshot required")
	}
	byID := make(map[string]run, len(q.Runs))
	for _, r := range q.Runs {
		if r.ID == "" || r.Status == "" || byID[r.ID].ID != "" {
			return nil, errors.New("invalid or duplicate queue entry")
		}
		byID[r.ID] = r
	}
	switch op {
	case "queue.front":
		return map[string]string{"front": q.front()}, nil
	case "queue.tail":
		tail, code := q.tail(byID)
		return map[string]string{"tail": tail, "code": code}, nil
	case "queue.dependency", "queue.claim":
		dep, err := dependency(byID[q.ID], byID)
		if err != nil {
			return nil, err
		}
		if op == "queue.dependency" {
			return dep, nil
		}
		return map[string]bool{"eligible": q.claimable(dep["status"])}, nil
	default:
		return nil, fmt.Errorf("unsupported queue operation %q", op)
	}
}
