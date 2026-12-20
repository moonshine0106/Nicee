package main

import (
	"encoding/json"
	"errors"
	"io"
	"nice.studio/mygo/internal/missiondb"
	"os"
)

func persistCleanup(stateRoot, manifest string, supervisorPID int, supervisorNS int64, workerPID int, workerNS int64, cleaned bool) error {
	f, err := os.Open(manifest)
	if err != nil {
		return err
	}
	defer f.Close()
	const maxManifest = 16 << 20
	raw, err := io.ReadAll(io.LimitReader(f, maxManifest+1))
	if err != nil {
		return err
	}
	if len(raw) > maxManifest {
		return errors.New("oversized ownership manifest")
	}
	var snapshot struct {
		Missions []missiondb.Entry `json:"missions"`
	}
	if err = json.Unmarshal(raw, &snapshot); err != nil {
		return err
	}
	return missiondb.Persist(stateRoot, snapshot.Missions, missiondb.Owner{
		SupervisorPID: int64(supervisorPID), SupervisorTime: supervisorNS, WorkerPID: int64(workerPID), WorkerTime: workerNS,
	}, cleaned)
}
