package missiondb

import (
	"errors"
	"strings"
	"time"

	"nice.studio/mygo/internal/storedb"
)

type Owner struct {
	SupervisorPID, SupervisorTime, WorkerPID, WorkerTime int64
}
type Entry struct {
	Path       string `json:"db_path"`
	ID         string `json:"mission_id"`
	Generation int64  `json:"owner_generation"`
}

// Ownership is assigned by the worker when creating or taking over a mission.
// Never "repair" an owner from a stale launcher manifest. Only the exact process
// identities and generation that owned the job may certify cleanup.
func Persist(root string, entries []Entry, owner Owner, cleaned bool) error {
	if len(entries) == 0 {
		return nil
	}
	if owner.SupervisorPID <= 0 || owner.WorkerPID <= 0 || owner.SupervisorTime <= 0 || owner.WorkerTime <= 0 {
		return errors.New("missing process identity")
	}
	grouped := map[string][]Entry{}
	var failed []error
	for _, e := range entries {
		if e.Generation < 1 || e.ID == "" || len(e.ID) > 128 || strings.ContainsRune(e.ID, 0) {
			failed = append(failed, errors.New("invalid mission identity"))
			continue
		}
		grouped[e.Path] = append(grouped[e.Path], e)
	}
	deadline := time.Now().Add(4500 * time.Millisecond)
	for path, group := range grouped {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			failed = append(failed, errors.New("cleanup deadline exceeded"))
			break
		}
		db, err := open(root, path, true, int(remaining.Milliseconds()))
		if err != nil {
			failed = append(failed, err)
			continue
		}
		err = db.Tx(func(db *storedb.DB) error {
			for _, e := range group {
				if _, err := db.Execute(`UPDATE missions SET job_tree_cleaned=? WHERE mission_id=? AND owner_generation=?
 AND supervisor_pid=? AND supervisor_create_time_ns=? AND worker_pid=? AND worker_create_time_ns=?`,
					cleaned, e.ID, e.Generation, owner.SupervisorPID, owner.SupervisorTime, owner.WorkerPID, owner.WorkerTime); err != nil {
					return err
				}
			}
			return nil
		})
		db.Close()
		if err != nil {
			failed = append(failed, err)
		}
	}
	return errors.Join(failed...)
}
