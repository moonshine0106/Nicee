package taskstate

import (
	"errors"

	"nice.studio/mygo/internal/storedb"
)

// Generation checks are optional for legacy callers. Checkpoint actions always
// require an active run and a confirmed owner, even without a separate guard.
func (r request) ownerGuard(db *storedb.DB) (string, error) {
	if r.Generation == nil {
		return "", nil
	}
	res, err := db.Execute("SELECT owner_generation,pause_reason FROM missions WHERE mission_id=?", r.ID)
	if err != nil {
		return "", err
	}
	if len(res.Rows) == 0 || res.Rows[0][0] != *r.Generation {
		return "stale_generation", nil
	}
	if res.Rows[0][1] == "OWNER_TREE_EXIT_UNPROVEN" {
		return "owner_unconfirmed", nil
	}
	return "", nil
}

func (r request) actionAllowed(db *storedb.DB, generation int64) (bool, error) {
	res, err := db.Execute(`SELECT 1 FROM missions AS m JOIN workflow_runs AS w USING (mission_id)
        WHERE m.mission_id=? AND m.owner_generation=? AND m.pause_reason!='OWNER_TREE_EXIT_UNPROVEN'
        AND w.status NOT IN ('completed','failed','cancelled')`, r.ID, generation)
	return len(res.Rows) > 0, err
}

// Updating a guarded workflow that no longer exists must not touch its mission.
// Cancellation has different semantics: it also converges partially cancelled runs.
func (r request) setStatus(db *storedb.DB, status string, reason *string, guard string, converge bool) (int64, error) {
	run, err := db.Execute("UPDATE workflow_runs SET status=?,updated_at=? WHERE mission_id=?"+guard, status, r.Now, r.ID)
	if err != nil || (run.RowCount == 0 && guard != "" && !converge) {
		return 0, err
	}
	if reason == nil {
		_, err = db.Execute("UPDATE missions SET status=?,updated_at=? WHERE mission_id=?"+guard, status, r.Now, r.ID)
	} else {
		_, err = db.Execute("UPDATE missions SET status=?,pause_reason=?,updated_at=? WHERE mission_id=?"+guard,
			status, *reason, r.Now, r.ID)
	}
	return run.RowCount, err
}

func (r request) updateWorkflow(db *storedb.DB) (response, error) {
	if r.Status == nil {
		return nil, errors.New("update_workflow requires status")
	}
	code, err := r.ownerGuard(db)
	if err != nil {
		return nil, err
	}
	if code != "" && !(code == "owner_unconfirmed" && r.Recovery) {
		return response{"count": 0}, nil
	}
	guard := ""
	if r.NonTerminal {
		guard = active
	}
	count, err := r.setStatus(db, *r.Status, r.Reason, guard, false)
	return response{"count": count}, err
}

func (r request) complete(db *storedb.DB) (response, error) {
	if r.NodeIDs == nil {
		return nil, errors.New("complete_workflow requires node_ids")
	}
	incomplete := []string{}
	if r.Generation != nil {
		allowed, err := r.actionAllowed(db, *r.Generation)
		if err != nil || !allowed {
			return response{"complete": false, "incomplete": incomplete, "count": 0}, err
		}
	}
	res, err := db.Execute(`SELECT r.node_id,r.status FROM workflow_node_runs r JOIN (
        SELECT node_id,MAX(attempt_no) AS latest FROM workflow_node_runs
        WHERE mission_id=? GROUP BY node_id
    ) n ON r.node_id=n.node_id AND r.attempt_no=n.latest WHERE r.mission_id=?`, r.ID, r.ID)
	if err != nil {
		return nil, err
	}
	done := make(map[string]bool, len(res.Rows))
	for _, row := range res.Rows {
		if id, ok := row[0].(string); ok {
			done[id] = row[1] == "completed"
		}
	}
	for _, id := range r.NodeIDs {
		if !done[id] {
			incomplete = append(incomplete, id)
		}
	}
	if len(incomplete) > 0 {
		return response{"complete": false, "incomplete": incomplete, "count": 0}, nil
	}
	reason := ""
	count, err := r.setStatus(db, "completed", &reason, active, false)
	return response{"complete": true, "incomplete": incomplete, "count": count}, err
}

func (r request) cancel(db *storedb.DB) (response, error) {
	if r.Reason == nil {
		return nil, errors.New("cancel_workflow requires pause_reason")
	}
	if code, err := r.ownerGuard(db); err != nil || code != "" {
		return response{"code": code, "count": 0}, err
	}
	if ck := r.Checkpoint; ck != nil {
		ok, err := r.actionAllowed(db, ck.Generation)
		if err != nil || !ok {
			return response{"code": "stale_checkpoint", "count": 0}, err
		}
		res, err := db.Execute(`SELECT attempt_no,status FROM workflow_node_runs
            WHERE mission_id=? AND node_id=? ORDER BY attempt_no DESC LIMIT 1`, r.ID, ck.ID)
		if err != nil {
			return nil, err
		}
		if len(res.Rows) == 0 || res.Rows[0][0] != ck.Attempt || res.Rows[0][1] != "awaiting_human" {
			return response{"code": "stale_checkpoint", "count": 0}, nil
		}
	}
	run, err := db.Execute("SELECT status FROM workflow_runs WHERE mission_id=?", r.ID)
	if err != nil {
		return nil, err
	}
	if len(run.Rows) == 0 {
		return response{"code": "missing", "count": 0}, nil
	}
	if status := run.Rows[0][0]; status == "completed" || status == "failed" {
		return response{"code": status, "count": 0}, nil
	}
	nodes, err := db.Execute(`UPDATE workflow_node_runs SET status='cancelled',error_code='CANCELLED',
        error_message='任务已停止',ended_at=COALESCE(ended_at,?) WHERE mission_id=?
        AND status IN ('pending','ready','running','awaiting_approval','awaiting_human','paused_conflict','paused_unknown')`,
		r.Now, r.ID)
	if err != nil {
		return nil, err
	}
	count, err := r.setStatus(db, "cancelled", r.Reason, active, true)
	return response{"code": "cancelled", "count": max(count, nodes.RowCount)}, err
}
