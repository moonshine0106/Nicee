// Package orchestration owns workflow control flow. Each transition consumes
// a snapshot taken after the previous effects were applied. No task handles,
// uncommitted attempts, credentials or clocks are retained here.
package orchestration

import (
	"encoding/json"
	"errors"
	"math"
)

var invalid = errors.New("invalid workflow snapshot")

type cooldown struct {
	ID       string  `json:"id"`
	Until    float64 `json:"until"`
	Provider string  `json:"provider"`
	Ready    bool    `json:"ready"`
}

type step struct {
	Phase      string     `json:"phase"`
	Owned      bool       `json:"owned"`
	Cancel     bool       `json:"cancel"`
	Now        float64    `json:"now"`
	CanRefresh bool       `json:"can_refresh"`
	Cooldowns  []cooldown `json:"cooldowns"`
	Active     int        `json:"active"`
	Ready      int        `json:"ready"`
	Status     string     `json:"status"`
}

type action struct {
	ID     string `json:"id"`
	Action string `json:"action"`
}

type command struct {
	Action  string   `json:"action"`
	Due     []action `json:"due,omitempty"`
	Timeout *float64 `json:"timeout"`
}

// A wait on active tasks is also woken by cancelling those tasks. With
// timers alone, subscribe to cancellation explicitly and poll at most 250 ms.
func (s step) next() (command, error) {
	if s.Active < 0 || s.Active > 4 || s.Ready < 0 {
		return command{}, invalid
	}
	var c command
	switch s.Phase {
	case "turn", "prepared":
		switch {
		case !s.Owned:
			c.Action = "stop"
		case s.Cancel:
			c.Action = "cancel"
		case s.Phase == "turn":
			c.Action = "prepare"
		default:
			c.Action = "dispatch"
			seen := map[string]bool{}
			for _, t := range s.Cooldowns {
				if t.ID == "" || seen[t.ID] {
					return command{}, invalid
				}
				seen[t.ID] = true
				if t.Until > s.Now {
					continue
				}
				a := "enqueue"
				if !t.Ready {
					a = "discard"
				} else if t.Provider == "codex" && s.CanRefresh {
					a = "refresh"
				}
				c.Due = append(c.Due, action{t.ID, a})
			}
		}
	case "dispatched":
		if s.Active == 0 && len(s.Cooldowns) == 0 {
			c.Action = "recheck"
			break
		}
		c.Action = "wait_tasks"
		if len(s.Cooldowns) != 0 {
			delay := math.Inf(1)
			for _, t := range s.Cooldowns {
				delay = min(delay, t.Until-s.Now)
			}
			delay = max(0.01, delay)
			if s.Active == 0 {
				c.Action = "wait_timer"
				delay = min(0.25, delay)
			}
			c.Timeout = &delay
		}
	case "rechecked":
		// The host holds the wake registration lock until close is applied.
		c.Action = "close"
		if !s.Cancel && s.Ready > 0 {
			c.Action = "continue"
		}
	case "retired":
		switch s.Status {
		case "completed":
			c.Action = "promote"
		case "failed":
			c.Action = "block"
		case "ready", "pending", "awaiting_human", "awaiting_approval", "paused_unknown",
			"paused_conflict", "blocked", "running", "cancelled":
			c.Action = "none"
		default:
			return command{}, invalid
		}
	default:
		return command{}, invalid
	}
	return c, nil
}

type node struct {
	ID      string `json:"id"`
	Status  string `json:"status"`
	Attempt int    `json:"attempt"`
	Write   bool   `json:"write"`
	Error   string `json:"error"`
}

type snapshot struct {
	Nodes        []node            `json:"nodes"`
	States       map[string]string `json:"states"`
	Attempts     map[string]int    `json:"attempts"`
	Active       []string          `json:"active"`
	Cooling      []string          `json:"cooling"`
	Target       string            `json:"target"`
	Requested    int               `json:"requested"`
	Path         []string          `json:"path"`
	Suspended    bool              `json:"suspended"`
	Cancelled    bool              `json:"cancelled"`
	StopSignal   bool              `json:"stop_signal"`
	RunCancelled bool              `json:"run_cancelled"`
	Failed       bool              `json:"failed"`
}

func (s snapshot) validate() error {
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

func index(ids []string) map[string]bool {
	set := make(map[string]bool, len(ids))
	for _, id := range ids {
		set[id] = true
	}
	return set
}

// Return effects in SQLite's latest-attempt order, preserving FIFO admission.
// An older external attempt must never resurrect a superseded write.
func (s snapshot) reconcile(restore bool) (any, error) {
	active, cooling := index(s.Active), index(s.Cooling)
	actions := []action{}
	failed := false
	for _, n := range s.Nodes {
		var a string
		if restore {
			switch n.Status {
			case "running":
				if n.Write {
					a = "inspect"
				} else {
					a = "reset"
				}
			case "ready":
				a = "enqueue"
			case "failed":
				failed = true
			}
		} else {
			attempt, state := s.Attempts[n.ID], s.States[n.ID]
			if attempt < 1 || state == "" {
				return nil, invalid
			}
			switch {
			case active[n.ID] || n.Attempt < attempt:
				continue
			case n.Attempt > attempt:
				a = "replace"
			case n.Status == "completed" && state != "completed":
				a = "complete"
			case n.Status == "ready" && state != "ready" && !cooling[n.ID]:
				a = "enqueue"
			}
		}
		if a != "" {
			actions = append(actions, action{n.ID, a})
		}
	}
	return map[string]any{"actions": actions, "failed": failed}, nil
}

func (s snapshot) change() (any, error) {
	if s.Requested < 1 || s.Attempts[s.Target] < 1 || len(s.Path) == 0 || s.Path[0] != s.Target {
		return nil, invalid
	}
	active := index(s.Active)
	nodes := []string{}
	if s.Attempts[s.Target] < s.Requested && s.States[s.Target] == "completed" {
		for _, id := range s.Path {
			if s.States[id] == "" {
				return nil, invalid
			}
			if active[id] {
				nodes = []string{}
				break
			}
			if s.States[id] != "pending" {
				nodes = append(nodes, id)
			}
		}
	}
	return map[string]any{"nodes": nodes}, nil
}

type disposition struct {
	Status   string `json:"status"`
	Reason   string `json:"reason"`
	Shutdown bool   `json:"shutdown"`
}

func (s snapshot) disposition(op string) disposition {
	d := disposition{}
	if op == "workflow.finish" {
		d.Shutdown = s.Suspended && !s.Cancelled
		if !d.Shutdown && (s.Cancelled || s.StopSignal || s.RunCancelled) {
			return disposition{"cancelled", "ABORTED_BY_USER", false}
		}
	}
	var human string
	var running, failed bool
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
		case "pending", "ready", "running":
			running = true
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
	case op == "workflow.pause": // No node requires attention.
	case op == "workflow.status" && running:
		d.Status = "running"
	case failed || s.Failed:
		d.Status, d.Reason = "failed", "WORKFLOW_NODE_FAILED"
	default:
		// Delivery still has its own policy checks. Completion must be
		// verified atomically with the write in the owning transaction.
		d.Status = "verify_delivery"
	}
	return d
}

type delivery struct {
	Checkpoint bool   `json:"checkpoint"`
	Manual     bool   `json:"manual"`
	HasWrites  bool   `json:"has_writes"`
	Mode       string `json:"mode"`
	Policy     bool   `json:"policy"`
	Signed     bool   `json:"signed"`
	Version    bool   `json:"version"`
	Automatic  bool   `json:"automatic"`
}

func (d delivery) route() string {
	if d.Manual || !d.HasWrites {
		return "skip"
	}
	restricted := d.Mode == "confirm" || d.Mode == "candidate" || d.Mode == "competition"
	if d.Policy {
		if d.Signed && (d.Checkpoint || d.Version) && !restricted {
			return "policy"
		}
	} else if d.Automatic && (d.Checkpoint || !restricted) {
		return "automatic"
	}
	return "skip"
}

// Decide evaluates one transition and never performs I/O.
func Decide(op string, raw json.RawMessage) (any, error) {
	if op == "workflow.retry" {
		return decideRetry(raw)
	}
	if op == "workflow.delivery" {
		var d delivery
		if err := json.Unmarshal(raw, &d); err != nil {
			return nil, err
		}
		return map[string]string{"route": d.route()}, nil
	}
	if op == "workflow.step" {
		var s step
		if err := json.Unmarshal(raw, &s); err != nil {
			return nil, err
		}
		return s.next()
	}
	var s snapshot
	if err := json.Unmarshal(raw, &s); err != nil {
		return nil, err
	}
	if op == "workflow.change" {
		return s.change()
	}
	if err := s.validate(); err != nil {
		return nil, err
	}
	switch op {
	case "workflow.restore", "workflow.sync":
		return s.reconcile(op == "workflow.restore")
	case "workflow.pause", "workflow.status", "workflow.finish":
		return s.disposition(op), nil
	default:
		return nil, invalid
	}
}
