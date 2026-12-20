package missiondb

import (
	"errors"
	"time"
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
		if e.Generation < 1 || e.ID == "" || len(e.ID) > 128 {
			failed = append(failed, errors.New("invalid mission identity"))
			continue
		}
		grouped[e.Path] = append(grouped[e.Path], e)
	}
	flag := int64(0)
	if cleaned {
		flag = 1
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
		err = db.record(group, owner, flag)
		db.close()
		if err != nil {
			failed = append(failed, err)
		}
	}
	return errors.Join(failed...)
}

func (d *database) record(group []Entry, owner Owner, flag int64) error {
	if err := d.query("BEGIN IMMEDIATE", nil); err != nil {
		return err
	}
	done := false
	defer func() {
		if !done {
			_ = d.query("ROLLBACK", nil)
		}
	}()
	for _, e := range group {
		err := d.query("UPDATE missions SET job_tree_cleaned=? WHERE mission_id=? AND owner_generation=? "+
			"AND supervisor_pid=? AND supervisor_create_time_ns=? AND worker_pid=? AND worker_create_time_ns=?",
			nil, flag, e.ID, e.Generation, owner.SupervisorPID, owner.SupervisorTime, owner.WorkerPID, owner.WorkerTime)
		if err != nil {
			return err
		}
	}
	if err := d.query("COMMIT", nil); err != nil {
		return err
	}
	done = true
	return nil
}
