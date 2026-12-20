// Package queue decides FIFO admission and dispatch from one project's SQLite
// snapshot. No process-local queue survives between calls. The store holds
// BEGIN IMMEDIATE across the final decision and the corresponding writes.
package queue

import "errors"

type Run struct {
	ID, Status, After, Source, Delivery, Title string
	Row, Ready                                 int64
}

type Snapshot struct {
	Runs                                []Run
	ID, Source, Parent                  string
	Proceed, MissionBusy, CandidateBusy bool
}

// FromRows accepts only project-scoped queue metadata from SQLite. Never
// coerce a malformed predecessor or source into an absent dependency.
func FromRows(rows []map[string]any) (Snapshot, error) {
	q := Snapshot{Runs: make([]Run, len(rows))}
	for i, row := range rows {
		r := &q.Runs[i]
		for k, dst := range map[string]*string{"mission_id": &r.ID, "status": &r.Status, "after": &r.After, "source": &r.Source, "delivery": &r.Delivery, "title": &r.Title} {
			if v := row[k]; v != nil {
				text, ok := v.(string)
				if !ok {
					return Snapshot{}, errors.New("invalid queue field")
				}
				*dst = text
			}
		}
		var seq, ready bool
		r.Row, seq = row["seq"].(int64)
		r.Ready, ready = row["review_ready"].(int64)
		if !seq || !ready {
			return Snapshot{}, errors.New("invalid queue order or readiness")
		}
	}
	return q, nil
}

func (q Snapshot) index() (map[string]Run, error) {
	if q.Runs == nil {
		return nil, errors.New("queue snapshot required")
	}
	byID := make(map[string]Run, len(q.Runs))
	for _, r := range q.Runs {
		if r.ID == "" || r.Status == "" || byID[r.ID].ID != "" {
			return nil, errors.New("invalid or duplicate queue entry")
		}
		byID[r.ID] = r
	}
	return byID, nil
}

func (r Run) awaitingMerge() bool {
	return r.Status == "completed" && (r.Delivery == "confirm" || r.Delivery == "competition") && r.Ready != 0
}

func (q Snapshot) front() string {
	var first Run
	for _, r := range q.Runs {
		if r.Status == "queued" && (first.ID == "" || r.Row < first.Row) {
			first = r
		}
	}
	return first.ID
}

// A pinned iteration may refine its own lineage before merge, but cannot
// wait behind unrelated work that could move its target branch.
func (q Snapshot) Tail() (string, string, error) {
	byID, err := q.index()
	if err != nil {
		return "", "", err
	}

	origins := make(map[string]bool)
	if q.Source != "" {
		source := byID[q.Source]
		if q.Parent != q.Source || (source.Status != "completed" && source.Status != "paused_for_human") {
			return "", "ITERATION_CHANGED", nil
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
	var last Run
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
		return "", "ITERATION_BUSY", nil
	}
	return last.ID, "", nil
}

func (q Snapshot) Dependency() (map[string]string, error) {
	byID, err := q.index()
	if err != nil {
		return nil, err
	}
	r := byID[q.ID]
	if r.Status != "queued" {
		return map[string]string{}, nil
	}
	if r.After == "" {
		return nil, errors.New("queued workflow is missing its predecessor ID")
	}
	p, ok := byID[r.After]
	if !ok {
		p = Run{ID: r.After, Title: r.After, Status: "missing"}
	} else if p.awaitingMerge() {
		p.Status = "awaiting_merge"
	}
	return map[string]string{"mission_id": p.ID, "title": p.Title, "status": p.Status}, nil
}

func (q Snapshot) Claimable() (bool, error) {
	dep, err := q.Dependency()
	if err != nil {
		return false, err
	}

	if q.ID == "" || q.ID != q.front() || q.MissionBusy || q.CandidateBusy {
		return false, nil
	}
	switch dep["status"] {
	case "completed":
	case "cancelled", "failed", "missing":
		if !q.Proceed {
			return false, nil
		}
	default:
		return false, nil
	}
	for _, r := range q.Runs {
		switch r.Status {
		case "completed", "cancelled", "failed", "queued":
		default:
			return false, nil
		}
	}
	return true, nil
}
