// Package taskstate performs guarded mission and workflow writes on the store connection.
package taskstate

import (
	"errors"
	"math"

	"nice.studio/mygo/internal/storedb"
)

type Task struct {
	ID, Now    string
	Generation int64
}

type Owner struct {
	SupervisorPID, SupervisorCreated, WorkerPID, WorkerCreated *int64
	ResetCleaned                                               bool
}

type Checkpoint struct {
	ID      string
	Attempt int64
}

type Result struct {
	Code              string
	Generation, Count int64
}

func (r Task) write(db *storedb.DB, apply func(*storedb.DB) (Result, error)) (out Result, err error) {
	if r.ID == "" || r.Now == "" || r.Generation <= 0 {
		return Result{}, errors.New("missing task identity or time")
	}
	err = db.Tx(func(db *storedb.DB) error {
		var e error
		out, e = apply(db)
		return e
	})
	if err != nil {
		return Result{}, err
	}
	return out, nil
}

const active = " AND status NOT IN ('completed','failed','cancelled')"

func nullable(n *int64) any {
	if n == nil {
		return nil
	}
	return *n
}

func (r Task) Advance(db *storedb.DB, owner Owner) (Result, error) {
	return r.write(db, func(db *storedb.DB) (Result, error) {
		res, err := db.Execute("SELECT owner_generation FROM missions WHERE mission_id=?", r.ID)
		if err != nil {
			return Result{}, err
		}
		if len(res.Rows) == 0 {
			return Result{Code: "missing"}, nil
		}
		old, ok := res.Rows[0][0].(int64)
		if !ok || old == math.MaxInt64 {
			return Result{}, errors.New("invalid owner generation")
		}
		if old != r.Generation {
			return Result{Code: "stale_generation", Generation: old}, nil
		}
		next := old + 1
		res, err = db.Execute(`UPDATE missions SET owner_generation=?,supervisor_pid=?,supervisor_create_time_ns=?,
        worker_pid=?,worker_create_time_ns=?,job_tree_cleaned=CASE WHEN ?=1 THEN 0 ELSE job_tree_cleaned END,
        updated_at=? WHERE mission_id=? AND owner_generation=?`,
			next, nullable(owner.SupervisorPID), nullable(owner.SupervisorCreated), nullable(owner.WorkerPID), nullable(owner.WorkerCreated),
			owner.ResetCleaned, r.Now, r.ID, old)
		if err != nil {
			return Result{}, err
		}
		if res.RowCount != 1 {
			return Result{}, errors.New("generation update failed")
		}
		_, err = db.Execute(`UPDATE approvals SET status='expired',dispatch_state='revoked',
        revoked_reason='Superseded by newer owner_generation',decided_at=?
        WHERE mission_id=? AND status='pending' AND (mission_generation IS NULL OR mission_generation<?)`, r.Now, r.ID, next)
		if err != nil {
			return Result{}, err
		}
		_, err = db.Execute(`UPDATE workflow_merge_authorizations SET status='revoked',
        revoked_reason='Superseded by newer owner_generation',updated_at=?
        WHERE mission_id=? AND owner_generation<? AND status='authorized'`, r.Now, r.ID, next)
		return Result{Code: "advanced", Generation: next}, err
	})
}
