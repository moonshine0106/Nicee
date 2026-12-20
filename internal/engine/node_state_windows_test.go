package engine

import (
	"errors"
	"path/filepath"
	"testing"

	"nice.studio/mygo/internal/records"
	"nice.studio/mygo/internal/storedb"
)

func nodeStateFixture(t *testing.T) *flowRun {
	t.Helper()
	db, err := storedb.Open(filepath.Join(t.TempDir(), "nodes.db"), 1000)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	if err = db.Tx(records.InitSchema); err != nil {
		t.Fatal(err)
	}
	s := &Server{db: db, workerPID: 7, workerTime: 81}
	for _, q := range []string{
		`INSERT INTO missions(mission_id,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,
 worker_pid,worker_create_time_ns,created_at,updated_at) VALUES('m','goal','repo','common','main','base','running','{}',7,81,'','')`,
		`INSERT INTO workflow_runs(mission_id,snapshot_json,snapshot_sha256,status,created_at,updated_at) VALUES('m','{}','hash','running','','')`,
		`INSERT INTO workflow_node_runs(id,mission_id,node_id,kind,title,status,provider,native_model,reasoning_level,candidate_id)
 VALUES('n','m','node','execute','title','pending','mock','model','','c')`,
	} {
		if err = s.exec(q); err != nil {
			t.Fatal(err)
		}
	}
	return &flowRun{s: s, mid: "m", gen: 1}
}

func TestNodeTransitions(t *testing.T) {
	s := nodeStateFixture(t).s
	type step struct {
		name, from, to string
		apply          func(nodeAttempt) error
	}
	steps := []step{
		{"start", "pending", "running", func(a nodeAttempt) error { return a.schedule("running") }},
		{"dispatch", "ready", "running", func(a nodeAttempt) error { return a.schedule("running") }},
		{"enqueue", "pending", "ready", func(a nodeAttempt) error { return a.schedule("ready") }},
		{"block", "ready", "blocked", func(a nodeAttempt) error { return a.schedule("blocked") }},
		{"cooldown", "pending", "awaiting_human", func(a nodeAttempt) error { return a.pauseQuota(Obj{}) }},
		{"resume", "awaiting_human", "ready", func(a nodeAttempt) error { return a.resumeQuota(Obj{}) }},
		{"human", "awaiting_human", "completed", nodeAttempt.completeCheckpoint},
		{"approved", "awaiting_approval", "completed", nodeAttempt.completeCheckpoint},
		{"adopt", "paused_unknown", "ready", func(a nodeAttempt) error { return a.resumeWriter(Obj{}, "adopt_committed_candidate") }},
		{"read", "running", "ready", func(a nodeAttempt) error { return a.reconcile(nil) }},
		{"registered", "paused_unknown", "ready", func(a nodeAttempt) error { return a.reconcile(Obj{"probe_state": "already_registered"}) }},
		{"uncertain", "running", "paused_unknown", func(a nodeAttempt) error { return a.reconcile(Obj{}) }},
		{"still unknown", "paused_unknown", "paused_unknown", func(a nodeAttempt) error { return a.reconcile(Obj{}) }},
	}
	for _, status := range []string{"completed", "ready", "awaiting_approval", "paused_conflict", "paused_unknown", "awaiting_human", "failed"} {
		steps = append(steps, step{"finish " + status, "running", status, func(a nodeAttempt) error {
			return a.finish(nodeResult{status: status, output: Obj{}, info: Obj{}})
		}})
	}
	for _, tc := range steps {
		t.Run(tc.name, func(t *testing.T) {
			// A passing source check alone must never overwrite a newer persisted state.
			for _, pair := range [][2]string{{tc.from, tc.from}, {tc.from, "cancelled"}, {"cancelled", "cancelled"}} {
				observed, stored := pair[0], pair[1]
				if err := s.exec("UPDATE workflow_node_runs SET status=?,error_code='PROVIDER_QUOTA_EXHAUSTED'", stored); err != nil {
					t.Fatal(err)
				}
				row := Obj{"id": "n", "status": observed, "candidate_id": "c"}
				err := s.tx(func(db *storedb.DB) error { return tc.apply(nodeAttempt{db, row}) })
				want, code := tc.to, ""
				if stored == "cancelled" {
					want, code = stored, "STALE_MISSION_GENERATION"
				}
				if errorCode(err) != code {
					t.Fatalf("observed %s, stored %s: %v", observed, stored, err)
				}
				got, e := s.one("SELECT status,candidate_id FROM workflow_node_runs WHERE id='n'")
				if e != nil || got["status"] != want || got["candidate_id"] != "c" {
					t.Fatalf("want %s, got %v (%v)", want, got, e)
				}
				if err != nil && row["status"] != observed {
					t.Fatal("failed write changed scheduler snapshot")
				}
			}
		})
	}
}

func TestNodeWriteGuards(t *testing.T) {
	r := nodeStateFixture(t)
	s := r.s
	start := func(db *storedb.DB) error {
		return (nodeAttempt{db, Obj{"id": "n", "status": "pending"}}).schedule("running")
	}
	if err := start(s.db); errorCode(err) != "STALE_MISSION_GENERATION" {
		t.Fatalf("outside transaction: %v", err)
	}
	for _, field := range []string{"owner_generation=2", "worker_pid=8", "worker_create_time_ns=82", "status='paused'", "pause_reason='OWNER_TREE_EXIT_UNPROVEN'"} {
		// A savepoint under a test-only transaction restores each simulated change.
		err := s.db.Tx(func(db *storedb.DB) error {
			if _, err := db.Execute("UPDATE missions SET " + field); err != nil {
				return err
			}
			return r.guardedTx(start)
		})
		if errorCode(err) != "STALE_MISSION_GENERATION" {
			t.Fatalf("%s accepted: %v", field, err)
		}
	}
	rollback := errors.New("abort batch")
	err := r.guardedTx(func(db *storedb.DB) error {
		if err := start(db); err != nil {
			return err
		}
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	row, err := s.one("SELECT status FROM workflow_node_runs WHERE id='n'")
	if err != nil || row["status"] != "pending" {
		t.Fatalf("partial dispatch: %v %v", row, err)
	}
	if err = s.exec("UPDATE workflow_node_runs SET status='awaiting_human',error_code='CHECKPOINT_AWAITING_HUMAN'"); err != nil {
		t.Fatal(err)
	}
	err = s.tx(func(db *storedb.DB) error {
		return (nodeAttempt{db, Obj{"id": "n", "status": "awaiting_human"}}).resumeQuota(Obj{})
	})
	if errorCode(err) != "STALE_MISSION_GENERATION" {
		t.Fatalf("non-quota checkpoint resumed: %v", err)
	}
}

func TestNodeDenialScope(t *testing.T) {
	s := nodeStateFixture(t).s
	if err := s.exec("UPDATE workflow_node_runs SET status='awaiting_approval'"); err != nil {
		t.Fatal(err)
	}
	if err := s.exec(`INSERT INTO workflow_node_runs(id,mission_id,node_id,kind,title,status,provider,native_model,reasoning_level,candidate_id)
 VALUES('n2','m','node2','execute','title','awaiting_approval','mock','model','','c')`); err != nil {
		t.Fatal(err)
	}
	for _, mid := range []string{"other", "m", "m"} {
		if err := s.tx(func(db *storedb.DB) error { return denyCandidateNodes(db, mid, "c") }); err != nil {
			t.Fatal(err)
		}
		rows, err := s.rows("SELECT status FROM workflow_node_runs WHERE error_code='PROTECTED_PATH_DENIED' AND status='awaiting_human'")
		if err != nil || mid == "other" && len(rows) != 0 || mid == "m" && len(rows) != 2 {
			t.Fatalf("%s: %v %v", mid, rows, err)
		}
	}
}
