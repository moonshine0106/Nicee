package taskstate

import (
	"errors"

	"nice.studio/mygo/internal/storedb"
)

func (r Task) Cancel(db *storedb.DB, reason string, ck *Checkpoint) (Result, error) {
	if reason == "" {
		return Result{}, errors.New("missing cancellation reason")
	}
	return r.write(db, func(db *storedb.DB) (Result, error) {
		res, err := db.Execute("SELECT owner_generation,pause_reason FROM missions WHERE mission_id=?", r.ID)
		if err != nil {
			return Result{}, err
		}
		if len(res.Rows) == 0 || res.Rows[0][0] != r.Generation {
			return Result{Code: "stale_generation"}, nil
		}
		if res.Rows[0][1] == "OWNER_TREE_EXIT_UNPROVEN" {
			return Result{Code: "owner_unconfirmed"}, nil
		}
		if ck != nil {
			if res.Rows[0][1] == nil {
				return Result{Code: "stale_checkpoint"}, nil
			}
			res, err := db.Execute(`SELECT attempt_no,status FROM workflow_node_runs
            WHERE mission_id=? AND node_id=? ORDER BY attempt_no DESC LIMIT 1`, r.ID, ck.ID)
			if err != nil {
				return Result{}, err
			}
			if len(res.Rows) == 0 || res.Rows[0][0] != ck.Attempt || res.Rows[0][1] != "awaiting_human" {
				return Result{Code: "stale_checkpoint"}, nil
			}
		}
		run, err := db.Execute("SELECT status FROM workflow_runs WHERE mission_id=?", r.ID)
		if err != nil {
			return Result{}, err
		}
		if ck != nil && (len(run.Rows) == 0 || run.Rows[0][0] == nil || run.Rows[0][0] == "completed" || run.Rows[0][0] == "failed" || run.Rows[0][0] == "cancelled") {
			return Result{Code: "stale_checkpoint"}, nil
		}
		if len(run.Rows) == 0 {
			return Result{Code: "missing"}, nil
		}
		if status, _ := run.Rows[0][0].(string); status == "completed" || status == "failed" {
			return Result{Code: status}, nil
		}
		nodes, err := db.Execute(`UPDATE workflow_node_runs SET status='cancelled',error_code='CANCELLED',
        error_message='任务已停止',ended_at=COALESCE(ended_at,?) WHERE mission_id=?
        AND status IN ('pending','ready','running','awaiting_approval','awaiting_human','paused_conflict','paused_unknown')`,
			r.Now, r.ID)
		if err != nil {
			return Result{}, err
		}
		// Converge both rows even if one was already cancelled.
		result, err := db.Execute("UPDATE workflow_runs SET status='cancelled',updated_at=? WHERE mission_id=?"+active, r.Now, r.ID)
		if err != nil {
			return Result{}, err
		}
		count := result.RowCount
		_, err = db.Execute("UPDATE missions SET status='cancelled',pause_reason=?,updated_at=? WHERE mission_id=?"+active, reason, r.Now, r.ID)
		return Result{Code: "cancelled", Count: max(count, nodes.RowCount)}, err
	})
}
