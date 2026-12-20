// Package taskstate performs guarded mission and workflow writes on the store connection.
package taskstate

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

type request struct {
	ID                string         `json:"mission_id"`
	Now               string         `json:"now"`
	Generation        *int64         `json:"generation"`
	Updates           map[string]any `json:"updates"`
	Statuses          []string       `json:"statuses"`
	SupervisorPID     *int64         `json:"supervisor_pid"`
	SupervisorCreated *int64         `json:"supervisor_create_time_ns"`
	WorkerPID         *int64         `json:"worker_pid"`
	WorkerCreated     *int64         `json:"worker_create_time_ns"`
	ResetCleaned      bool           `json:"reset_job_tree_cleaned"`
	Status            *string        `json:"status"`
	Reason            *string        `json:"pause_reason"`
	NonTerminal       bool           `json:"only_if_non_terminal"`
	Recovery          bool           `json:"allow_owner_recovery"`
	NodeIDs           []string       `json:"node_ids"`
	Checkpoint        *struct {
		ID         string `json:"node_id"`
		Attempt    int64  `json:"attempt_no"`
		Generation int64  `json:"generation"`
	} `json:"checkpoint"`
}

type response map[string]any

// Handle runs the read guards and their writes as a unit. A caller that already
// owns a transaction retains it, even if a later statement in the operation fails.
func Handle(db *storedb.DB, op string, raw json.RawMessage) (any, error) {
	var r request
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber() // PID creation timestamps exceed the exact integer range of float64.
	dec.DisallowUnknownFields()
	if err := dec.Decode(&r); err != nil {
		return nil, err
	}
	if r.ID == "" || r.Now == "" {
		return nil, errors.New("task: missing mission_id or now")
	}

	nested := db.InTransaction()
	begin, commit := "BEGIN IMMEDIATE", "COMMIT"
	if nested {
		begin, commit = "SAVEPOINT nice_task", "RELEASE nice_task"
	}
	if _, err := db.Execute(begin); err != nil {
		return nil, err
	}
	out, err := r.apply(db, op)
	if err == nil {
		_, err = db.Execute(commit)
	}
	if err != nil && db.InTransaction() {
		if nested {
			_, undo := db.Execute("ROLLBACK TO nice_task")
			_, release := db.Execute("RELEASE nice_task")
			err = errors.Join(err, undo, release)
		} else {
			_, undo := db.Execute("ROLLBACK")
			err = errors.Join(err, undo)
		}
	}
	return out, err
}

func (r request) apply(db *storedb.DB, op string) (response, error) {
	switch op {
	case "task.update_mission":
		return r.updateMission(db)
	case "task.mark_cleaned":
		r.Updates = map[string]any{"job_tree_cleaned": json.Number("1")}
		return r.updateMission(db)
	case "task.abort_legacy":
		return r.abortLegacy(db)
	case "task.advance_generation":
		return r.advance(db)
	case "task.update_workflow":
		return r.updateWorkflow(db)
	case "task.complete_workflow":
		return r.complete(db)
	case "task.cancel_workflow":
		return r.cancel(db)
	default:
		return nil, fmt.Errorf("unknown task operation %q", op)
	}
}

const active = " AND status NOT IN ('completed','failed','cancelled')"

func (r request) updateMission(db *storedb.DB) (response, error) {
	fields := []string{"updated_at = ?"}
	args := []any{r.Now}
	for name, v := range r.Updates {
		// Only these logical keys can become SQL identifiers.
		switch name {
		case "stage_models", "gate_commands":
			name += "_json"
		case "title", "target_branch", "base_commit_sha", "status", "pause_reason", "current_stage",
			"high_risk_confirmed", "plan_rounds", "impl_rounds", "approved_plan_artifact_id",
			"canonical_plan_sha256", "worktree_path", "candidate_branch", "candidate_head_sha",
			"gate_commands_sha256", "latest_receipt_id", "owner_generation", "supervisor_pid",
			"supervisor_create_time_ns", "worker_pid", "worker_create_time_ns", "job_tree_cleaned":
		default:
			return nil, fmt.Errorf("unsupported mission field %q", name)
		}
		switch value := v.(type) {
		case json.Number:
			n, err := value.Int64()
			if err != nil {
				return nil, err
			}
			v = n
		case nil, string:
		default:
			return nil, fmt.Errorf("invalid mission value for %q", name)
		}
		fields = append(fields, name+" = ?")
		args = append(args, v)
	}
	where := " WHERE mission_id = ?"
	args = append(args, r.ID)
	if r.Generation != nil {
		where += " AND owner_generation = ?"
		args = append(args, *r.Generation)
	}
	if r.Statuses != nil {
		if len(r.Statuses) == 0 {
			return response{"count": 0}, nil
		}
		where += " AND status IN (?" + strings.Repeat(",?", len(r.Statuses)-1) + ")"
		for _, s := range r.Statuses {
			args = append(args, s)
		}
	}
	res, err := db.Execute("UPDATE missions SET "+strings.Join(fields, ", ")+where, args...)
	return response{"count": res.RowCount}, err
}

func (r request) abortLegacy(db *storedb.DB) (response, error) {
	if r.Generation == nil {
		return nil, errors.New("abort_legacy requires generation")
	}
	res, err := db.Execute(`UPDATE missions SET status='cancelled',pause_reason='ABORTED_BY_USER',updated_at=?
        WHERE mission_id=? AND owner_generation=?
        AND NOT EXISTS (SELECT 1 FROM workflow_runs WHERE mission_id=?)`+active, r.Now, r.ID, *r.Generation, r.ID)
	if err == nil && res.RowCount != 0 {
		_, err = db.Execute(`UPDATE approvals SET status='expired', dispatch_state='revoked',
           revoked_reason='ABORTED_BY_USER', decided_at=? WHERE mission_id=? AND status='pending'`, r.Now, r.ID)
	}
	return response{"count": res.RowCount}, err
}

func nullable(n *int64) any {
	if n == nil {
		return nil
	}
	return *n
}

func (r request) advance(db *storedb.DB) (response, error) {
	res, err := db.Execute("SELECT owner_generation FROM missions WHERE mission_id=?", r.ID)
	if err != nil {
		return nil, err
	}
	if len(res.Rows) == 0 {
		return response{"code": "missing"}, nil
	}
	old, ok := res.Rows[0][0].(int64)
	if !ok || old == math.MaxInt64 {
		return nil, errors.New("invalid owner generation")
	}
	if r.Generation != nil && old != *r.Generation {
		return response{"code": "stale_generation", "generation": old}, nil
	}
	next := old + 1
	reset := int64(0)
	if r.ResetCleaned {
		reset = 1
	}
	res, err = db.Execute(`UPDATE missions SET owner_generation=?,supervisor_pid=?,supervisor_create_time_ns=?,
        worker_pid=?,worker_create_time_ns=?,job_tree_cleaned=CASE WHEN ?=1 THEN 0 ELSE job_tree_cleaned END,
        updated_at=? WHERE mission_id=? AND owner_generation=?`,
		next, nullable(r.SupervisorPID), nullable(r.SupervisorCreated), nullable(r.WorkerPID), nullable(r.WorkerCreated),
		reset, r.Now, r.ID, old)
	if err != nil {
		return nil, err
	}
	if res.RowCount != 1 {
		return nil, errors.New("generation update failed")
	}
	_, err = db.Execute(`UPDATE approvals SET status='expired',dispatch_state='revoked',
        revoked_reason='Superseded by newer owner_generation',decided_at=?
        WHERE mission_id=? AND status='pending' AND (mission_generation IS NULL OR mission_generation<?)`, r.Now, r.ID, next)
	if err != nil {
		return nil, err
	}
	_, err = db.Execute(`UPDATE workflow_merge_authorizations SET status='revoked',
        revoked_reason='Superseded by newer owner_generation',updated_at=?
        WHERE mission_id=? AND owner_generation<? AND status='authorized'`, r.Now, r.ID, next)
	return response{"code": "advanced", "generation": next}, err
}
