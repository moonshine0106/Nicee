// Package dag plans a single scheduler transition from a workflow snapshot.
// No mission state or slots survive a call. The caller commits promotions in
// SQLite before submitting the resulting ready queue for dispatch.
package dag

import (
	"encoding/json"
	"fmt"
)

type snapshot struct {
	States map[string]string `json:"states"`

	Candidates []string            `json:"candidates"`
	Parents    map[string][]string `json:"parents"`

	Queue    []string `json:"queue"`
	Active   []string `json:"active"`
	Cooldown []string `json:"cooldown"`
	Limit    int      `json:"limit"`

	Failed   string              `json:"failed"`
	Children map[string][]string `json:"children"`
}

type decision struct {
	Nodes []string `json:"nodes"`
	Queue []string `json:"queue"`
}

func Handle(op string, raw json.RawMessage) (any, error) {
	var s snapshot
	if err := json.Unmarshal(raw, &s); err != nil {
		return nil, err
	}
	if len(s.States) == 0 {
		return nil, fmt.Errorf("missing DAG states")
	}
	switch op {
	case "dag.promote":
		return s.promote()
	case "dag.dispatch":
		return s.dispatch()
	case "dag.block":
		return s.block()
	default:
		return nil, fmt.Errorf("unknown DAG operation %q", op)
	}
}

// Candidates follow the graph's node order on startup and edge order on
// completion. Parents include the attachment reader barrier, when present.
func (s snapshot) promote() (decision, error) {
	d := decision{Nodes: []string{}}
	seen := make(map[string]bool)
next:
	for _, id := range s.Candidates {
		parents, ok := s.Parents[id]
		if !ok || s.States[id] == "" {
			return decision{}, fmt.Errorf("incomplete DAG snapshot for %q", id)
		}
		if seen[id] || s.States[id] != "pending" {
			continue
		}
		seen[id] = true
		for _, p := range parents {
			if s.States[p] != "completed" {
				continue next
			}
		}
		d.Nodes = append(d.Nodes, id)
	}
	return d, nil
}

func (s snapshot) dispatch() (decision, error) {
	if s.Limit < 1 || s.Limit > 4 {
		return decision{}, fmt.Errorf("invalid workflow concurrency limit %d", s.Limit)
	}
	d := decision{Nodes: []string{}, Queue: []string{}}
	active := make(map[string]bool)
	for _, id := range s.Active {
		if active[id] || s.States[id] == "" {
			return decision{}, fmt.Errorf("invalid active DAG node %q", id)
		}
		active[id] = true
	}
	seen := make(map[string]bool)
	for _, id := range s.Cooldown {
		// Python re-enqueues these only after the quota check succeeds.
		seen[id] = true
	}
	for _, id := range s.Queue {
		if seen[id] || s.States[id] != "ready" {
			continue
		}
		seen[id] = true
		// A retry may already be queued while its previous task retires.
		if active[id] || len(s.Active)+len(d.Nodes) >= s.Limit {
			d.Queue = append(d.Queue, id)
		} else {
			d.Nodes = append(d.Nodes, id)
		}
	}
	return d, nil
}

func (s snapshot) block() (decision, error) {
	if s.States[s.Failed] != "failed" {
		return decision{}, fmt.Errorf("node %q has not failed", s.Failed)
	}
	d := decision{Nodes: []string{}}
	seen := map[string]bool{s.Failed: true}
	queue := []string{s.Failed}
	for i := 0; i < len(queue); i++ {
		children, ok := s.Children[queue[i]]
		if !ok {
			return decision{}, fmt.Errorf("missing children for %q", queue[i])
		}
		for _, child := range children {
			if seen[child] {
				continue
			}
			seen[child] = true
			queue = append(queue, child)
			switch s.States[child] {
			case "pending", "ready":
				d.Nodes = append(d.Nodes, child)
			}
		}
	}
	return d, nil
}
