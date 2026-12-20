// Package recovery decides interrupted workflow transitions from immutable snapshots.
// The worker probes processes and Git and applies the plan with generation/attempt CAS.
package recovery

import (
	"encoding/json"
	"fmt"
	"slices"
)

type identity struct {
	PID     *int64 `json:"pid"`
	Created *int64 `json:"created"`
	State   string `json:"state"`
}

func (p identity) matches(q identity) bool {
	return p.PID != nil && *p.PID > 0 && q.PID != nil && *p.PID == *q.PID &&
		p.Created != nil && q.Created != nil && *p.Created == *q.Created
}

type ownerRequest struct {
	Status            string   `json:"status"`
	MergeStatuses     []string `json:"merge_statuses"`
	PauseReason       string   `json:"pause_reason"`
	Cleaned           bool     `json:"cleaned"`
	Force             bool     `json:"force"`
	Supervisor        identity `json:"supervisor"`
	Worker            identity `json:"worker"`
	CurrentSupervisor identity `json:"current_supervisor"`
	CurrentWorker     identity `json:"current_worker"`
}

func terminal(status string) bool {
	return status == "completed" || status == "failed" || status == "cancelled"
}

func (r ownerRequest) sameOwner() bool {
	return !r.Cleaned && r.Worker.matches(r.CurrentWorker) &&
		((r.Supervisor.PID == nil && r.CurrentSupervisor.PID == nil) || r.Supervisor.matches(r.CurrentSupervisor))
}

func (r ownerRequest) takeover() string {
	if terminal(r.Status) && !slices.Contains(r.MergeStatuses, "executing_git") && !slices.Contains(r.MergeStatuses, "ref_landed") {
		return "ALREADY_TERMINAL"
	}
	if r.sameOwner() || r.Cleaned || (r.Worker.PID == nil && r.Supervisor.PID == nil) {
		return "advance"
	}
	if r.Supervisor.State == "alive" || r.Worker.State == "alive" {
		return "OWNER_TREE_STILL_ALIVE"
	}
	// Dead or inaccessible PIDs alone do not prove that descendants have exited.
	if !r.Force {
		return "OWNER_TREE_EXIT_UNPROVEN"
	}
	if r.PauseReason != "OWNER_TREE_EXIT_UNPROVEN" || r.Status != "paused_for_human" {
		return "INVALID_FORCE_TAKEOVER_STATE"
	}
	for _, p := range []identity{r.Supervisor, r.Worker} {
		if p.PID != nil && p.State != "dead" && p.State != "unknown" {
			return "OWNER_TREE_EXIT_UNPROVEN"
		}
	}
	return "advance"
}

type node struct {
	ID          string `json:"node_id"`
	Status      string `json:"status"`
	Kind        string `json:"kind"`
	Mode        string `json:"mode"`
	Attempt     int    `json:"attempt"`
	HasWorktree bool   `json:"has_worktree"`
	Authorized  bool   `json:"authorized"`
}

func (n node) write() bool { return n.Kind == "execute" && n.Mode == "modify_code" }

type planRequest struct {
	Status       string `json:"status"`
	Nodes        []node `json:"nodes"`
	MergeOutcome string `json:"merge_outcome"`
	SyncStatus   string `json:"sync_status"`
}

func (r planRequest) plan() (any, error) {
	actions := map[string]string{}
	finish := "sync"
	if terminal(r.Status) {
		finish = "preserve"
	}
	if r.MergeOutcome == "OUTCOME_UNKNOWN" || r.SyncStatus == "needs_human_sync" {
		finish = "pause"
	}
	if !terminal(r.Status) {
		seen := map[string]bool{}
		for _, n := range r.Nodes {
			if n.ID == "" || seen[n.ID] {
				return nil, fmt.Errorf("invalid or duplicate node %q", n.ID)
			}
			seen[n.ID] = true
			switch n.Status {
			case "running":
				switch {
				case n.write() && n.HasWorktree:
					actions[n.ID] = "inspect"
				case n.write():
					actions[n.ID] = "pause_missing"
				case n.Kind == "plan" || n.Kind == "review" || n.Kind == "summarize" || (n.Kind == "execute" && n.Mode == "answer"):
					actions[n.ID] = "reset_read"
				default:
					return nil, fmt.Errorf("unknown interrupted node %q", n.ID)
				}
			case "awaiting_approval":
				if n.write() && n.Authorized {
					actions[n.ID] = "resume_candidate"
				}
			}
		}
	}
	return map[string]any{"actions": actions, "finish": finish}, nil
}

type worktree struct {
	Exists      bool   `json:"exists"`
	Clean       bool   `json:"clean"`
	Head        string `json:"head_sha"`
	Start       string `json:"start_sha"`
	CandidateID string `json:"candidate_id"`
}

type probe struct {
	State       string   `json:"probe_state"`
	Actions     []string `json:"available_actions"`
	CandidateID string   `json:"candidate_id,omitempty"`
}

func (w worktree) classify() probe {
	safe := []string{"retry_clean", "abort"}
	switch {
	case !w.Exists:
		return probe{"worktree_missing", safe, ""}
	case !w.Clean:
		return probe{"dirty_uncommitted", []string{"commit_and_continue", "retry_clean", "abort"}, ""}
	case w.Head != "" && w.CandidateID != "":
		return probe{"already_registered", []string{}, w.CandidateID}
	case w.Head != "" && w.Start != "" && w.Head != w.Start:
		return probe{"committed_unregistered", []string{"adopt_committed_candidate", "retry_clean", "abort"}, ""}
	default:
		return probe{"interrupted_clean", safe, ""}
	}
}

type writeRequest struct {
	State      string `json:"probe_state"`
	Registered bool   `json:"registered"`
	Authorized bool   `json:"authorized"`
}

func (w writeRequest) nextStatus() string {
	if w.State != "already_registered" || !w.Registered {
		return "paused_unknown"
	}
	if !w.Authorized {
		return "awaiting_approval"
	}
	return "ready"
}

type manualRequest struct {
	Owner              ownerRequest `json:"owner"`
	Node               node         `json:"node"`
	Generation         int64        `json:"generation"`
	ExpectedGeneration *int64       `json:"expected_generation"`
	ExpectedAttempt    *int         `json:"expected_attempt"`
	Action             string       `json:"action"`
}

func (m manualRequest) authorize() string {
	switch m.Action {
	case "adopt_committed_candidate", "commit_and_continue", "retry_clean", "abort":
	default:
		return "INVALID_ARGS"
	}
	if !m.Owner.sameOwner() {
		if m.Owner.Supervisor.State == "alive" || m.Owner.Worker.State == "alive" {
			return "OWNER_TREE_STILL_ALIVE"
		}
		return "OWNER_TAKEOVER_REQUIRED"
	}
	if m.Owner.PauseReason == "OWNER_TREE_EXIT_UNPROVEN" {
		return "OWNER_TAKEOVER_REQUIRED"
	}
	if m.ExpectedGeneration != nil && *m.ExpectedGeneration != m.Generation {
		return "STALE_MISSION_GENERATION"
	}
	if m.Node.Kind == "" {
		return "WORKFLOW_NODE_NOT_FOUND"
	}
	if !m.Node.write() || terminal(m.Owner.Status) || m.Node.Status != "paused_unknown" || m.Node.Attempt < 1 {
		return "INVALID_NODE_RECOVERY_STATE"
	}
	if m.ExpectedAttempt != nil && *m.ExpectedAttempt != m.Node.Attempt {
		return "STALE_NODE_ATTEMPT"
	}
	return "allowed"
}

type actionRequest struct {
	Action string `json:"action"`
	State  string `json:"probe_state"`
}

func (a actionRequest) allowed() bool {
	switch a.State {
	case "dirty_uncommitted":
		return a.Action == "commit_and_continue" || a.Action == "retry_clean" || a.Action == "abort"
	case "committed_unregistered":
		return a.Action == "adopt_committed_candidate" || a.Action == "retry_clean" || a.Action == "abort"
	case "interrupted_clean", "worktree_missing", "worktree_probe_failed":
		return a.Action == "retry_clean" || a.Action == "abort"
	default:
		return false
	}
}

// Handle dispatches a single operation. Domain denials are returned as decisions.
func Handle(op string, raw json.RawMessage) (any, error) {
	switch op {
	case "recovery.owner":
		var r ownerRequest
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		if r.Status == "" {
			return nil, fmt.Errorf("missing workflow status")
		}
		return map[string]any{"decision": r.takeover(), "same_owner": r.sameOwner(), "terminal": terminal(r.Status)}, nil
	case "recovery.plan":
		var r planRequest
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		return r.plan()
	case "recovery.probe":
		var r worktree
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		return r.classify(), nil
	case "recovery.write":
		var r writeRequest
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		return map[string]string{"status": r.nextStatus()}, nil
	case "recovery.manual":
		var r manualRequest
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		return map[string]string{"decision": r.authorize()}, nil
	case "recovery.action":
		var r actionRequest
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, err
		}
		return map[string]bool{"allowed": r.allowed()}, nil
	default:
		return nil, fmt.Errorf("unknown recovery operation %q", op)
	}
}
