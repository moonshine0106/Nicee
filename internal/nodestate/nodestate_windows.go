// Package nodestate owns workflow attempt reads and guarded state transitions.
package nodestate

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

type attempt struct {
	Mission string `json:"mission_id"`
	Node    string `json:"node_id"`
	Number  int64  `json:"attempt_no"`
}

type request struct {
	attempt
	Fields     map[string]*string `json:"fields"`
	Statuses   []string           `json:"only_if_statuses"`
	Generation *int64             `json:"expected_generation"`
	Checkpoint *int64             `json:"checkpoint_generation"`
	Retry      *attempt           `json:"retry"`
}

const (
	key     = "mission_id = ? AND node_id = ? AND attempt_no = ?"
	allowed = `SELECT 1 FROM missions AS m JOIN workflow_runs AS w USING (mission_id)
        WHERE m.mission_id = ? AND m.owner_generation = ?
        AND m.pause_reason != 'OWNER_TREE_EXIT_UNPROVEN'
        AND w.status NOT IN ('completed', 'failed', 'cancelled')`
	latestNumber = `SELECT MAX(attempt_no) FROM workflow_node_runs WHERE mission_id = ? AND node_id = ?`
	// Preserve first appearance in (attempt_no, rowid) order, without sending stale payloads.
	latest = `WITH bounds AS (
        SELECT mission_id, node_id, MIN(attempt_no) AS first_no, MAX(attempt_no) AS last_no
        FROM workflow_node_runs WHERE mission_id = ? GROUP BY mission_id, node_id
    )
    SELECT last_run.* FROM bounds b
    JOIN workflow_node_runs first_run ON first_run.mission_id=b.mission_id
        AND first_run.node_id=b.node_id AND first_run.attempt_no=b.first_no
    JOIN workflow_node_runs last_run ON last_run.mission_id=b.mission_id
        AND last_run.node_id=b.node_id AND last_run.attempt_no=b.last_no
    ORDER BY b.first_no, first_run.rowid`
)

// Only these names can enter SET clauses. Missing fields and explicit null differ.
var mutable = []string{
	"status", "review_verdict", "provider", "native_model", "reasoning_level",
	"input_sources_json", "output_text", "output_json", "error_code", "error_message",
	"worktree_path", "candidate_branch", "target_base_commit_sha", "worktree_start_commit_sha",
	"candidate_id", "candidate_head_sha", "parent_candidate_ids_json", "conflict_info_json",
	"started_at", "ended_at",
}

func Handle(db *storedb.DB, op string, raw json.RawMessage) (any, error) {
	var r request
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&r); err != nil {
		return nil, err
	}
	if r.Mission == "" {
		return nil, errors.New("missing node mission_id")
	}
	switch op {
	case "node.list":
		return db.Execute("SELECT * FROM workflow_node_runs WHERE mission_id = ? ORDER BY attempt_no, rowid", r.Mission)
	case "node.latest":
		return db.Execute(latest, r.Mission)
	case "node.get":
		return db.Execute("SELECT * FROM workflow_node_runs WHERE "+key, r.Mission, r.Node, r.Number)
	case "node.output":
		return db.Execute("SELECT node_id, attempt_no, status, review_verdict, output_text FROM workflow_node_runs WHERE "+key,
			r.Mission, r.Node, r.Number)
	case "node.allowed":
		if r.Generation == nil {
			return nil, errors.New("missing owner generation")
		}
		return db.Execute(allowed, r.Mission, *r.Generation)
	case "node.checkpoint":
		return db.Execute("SELECT 1 FROM workflow_node_runs WHERE "+key+" AND status='awaiting_human' AND attempt_no=("+latestNumber+")",
			r.Mission, r.Node, r.Number, r.Mission, r.Node)
	case "node.insert", "node.update":
		return write(db, op, r)
	default:
		return nil, fmt.Errorf("unknown node operation %q", op)
	}
}

var invalidRetry = errors.New("retry must be the next attempt of the same workflow node")

func write(db *storedb.DB, op string, r request) (out any, err error) {
	// The caller owns the transaction during mission creation and retry reservation.
	own := !db.InTransaction()
	if own {
		if r.Retry != nil {
			return nil, errors.New("retry requires a reservation transaction")
		}
		if _, err := db.Execute("BEGIN IMMEDIATE"); err != nil {
			return nil, err
		}
		defer func() {
			if err != nil && db.InTransaction() {
				_, undo := db.Execute("ROLLBACK")
				err = errors.Join(err, undo)
			}
		}()
	}
	var result storedb.Result
	if op == "node.insert" {
		result, err = insert(db, r)
	} else {
		result, err = update(db, r)
	}
	if err == invalidRetry {
		return map[string]any{"code": "INVALID_RETRY"}, nil
	}
	if err != nil {
		return nil, err
	}
	if own {
		if _, err = db.Execute("COMMIT"); err != nil {
			return nil, err
		}
	}
	return map[string]any{"rowcount": result.RowCount}, nil
}

func placeholders(n int) string {
	return strings.TrimSuffix(strings.Repeat("?,", n), ",")
}

func insert(db *storedb.DB, r request) (storedb.Result, error) {
	cols := append([]string{"id", "kind", "title"}, mutable...)
	args := []any{r.Mission, r.Node, r.Number}
	for _, col := range cols {
		v, ok := r.Fields[col]
		if !ok {
			return storedb.Result{}, fmt.Errorf("missing node field %q", col)
		}
		if v == nil {
			args = append(args, nil)
		} else {
			args = append(args, *v)
		}
	}
	return db.Execute("INSERT INTO workflow_node_runs (mission_id,node_id,attempt_no,"+strings.Join(cols, ",")+
		") VALUES ("+placeholders(len(args))+")", args...)
}

func update(db *storedb.DB, r request) (storedb.Result, error) {
	var sets []string
	var args []any
	for _, col := range mutable {
		v, ok := r.Fields[col]
		if !ok {
			continue
		}
		sets = append(sets, col+" = ?")
		if v == nil {
			args = append(args, nil)
		} else {
			args = append(args, *v)
		}
	}
	if len(sets) != len(r.Fields) {
		return storedb.Result{}, errors.New("invalid node update field")
	}
	if len(sets) == 0 || (r.Statuses != nil && len(r.Statuses) == 0) {
		return storedb.Result{}, nil
	}

	where := key
	args = append(args, r.Mission, r.Node, r.Number)
	if r.Statuses != nil {
		where += " AND status IN (" + placeholders(len(r.Statuses)) + ")"
		for _, status := range r.Statuses {
			args = append(args, status)
		}
	}
	for _, generation := range []*int64{r.Generation, r.Checkpoint} {
		if generation != nil {
			where += " AND EXISTS (" + allowed + ")"
			args = append(args, r.Mission, *generation)
		}
	}
	if r.Checkpoint != nil {
		where += " AND status='awaiting_human'"
	}
	if r.Checkpoint != nil || r.Retry != nil {
		where += " AND attempt_no=(" + latestNumber + ")"
		args = append(args, r.Mission, r.Node)
	}
	if r.Retry != nil && (r.Retry.Mission != r.Mission || r.Retry.Node != r.Node || r.Retry.Number != r.Number+1) {
		// Stale workers see a no-op even if they supplied an invalid retry.
		matches, err := db.Execute("SELECT 1 FROM workflow_node_runs WHERE "+where, args[len(sets):]...)
		if err != nil || len(matches.Rows) == 0 {
			return storedb.Result{}, err
		}
		return storedb.Result{}, invalidRetry
	}
	return db.Execute("UPDATE workflow_node_runs SET "+strings.Join(sets, ", ")+" WHERE "+where, args...)
}
