// Package orchestration owns workflow control flow. Each transition consumes
// a snapshot taken after the previous effects were applied. No task handles,
// uncommitted attempts, credentials or clocks are retained here.
package orchestration

import (
	"errors"
)

var invalid = errors.New("invalid workflow snapshot")

type Node struct {
	ID      string
	Status  string
	Attempt int
	Error   string
}

type Snapshot struct {
	Nodes        []Node
	Suspended    bool
	Cancelled    bool
	StopSignal   bool
	RunCancelled bool
	Failed       bool
}

func (s Snapshot) validate() error {
	if s.Nodes == nil {
		return invalid
	}
	seen := map[string]bool{}
	for _, n := range s.Nodes {
		if n.ID == "" || seen[n.ID] || n.Attempt < 1 {
			return invalid
		}
		seen[n.ID] = true
		switch n.Status {
		case "pending", "ready", "running", "completed", "failed", "cancelled", "blocked",
			"paused_unknown", "paused_conflict", "awaiting_approval", "awaiting_human":
		default:
			return invalid
		}
	}
	return nil
}

type Result struct {
	Status   string
	Reason   string
	Shutdown bool
}

func (s Snapshot) disposition() Result {
	d := Result{}
	d.Shutdown = s.Suspended && !s.Cancelled
	if !d.Shutdown && (s.Cancelled || s.StopSignal || s.RunCancelled) {
		return Result{"cancelled", "ABORTED_BY_USER", false}
	}
	var human string
	var failed bool
	for _, n := range s.Nodes {
		switch n.Status {
		case "paused_unknown":
			d.Reason = "WRITE_NODE_OUTCOME_UNKNOWN"
		case "paused_conflict":
			d.Reason = "CANDIDATE_MERGE_CONFLICT"
		case "awaiting_approval":
			d.Reason = "PROTECTED_PATH_APPROVAL_REQUIRED"
		case "awaiting_human":
			if human == "" {
				human = n.Error
				if human == "" {
					human = "NODE_AWAITING_HUMAN"
				}
			}
		case "failed":
			failed = true
		}
		if d.Reason != "" {
			break
		}
	}
	if d.Reason == "" {
		d.Reason = human
	}
	switch {
	case d.Reason != "":
		d.Status = "paused_for_human"
	case d.Shutdown:
		d.Status, d.Reason = "paused_for_human", "WORKER_SHUTDOWN_PAUSED"
	case failed || s.Failed:
		d.Status, d.Reason = "failed", "WORKFLOW_NODE_FAILED"
	default:
		// Delivery still has its own policy checks. Completion must be
		// verified atomically with the write in the owning transaction.
		d.Status = "verify_delivery"
	}
	return d
}

func (s Snapshot) Finish() (Result, error) {
	if err := s.validate(); err != nil {
		return Result{}, err
	}
	return s.disposition(), nil
}
