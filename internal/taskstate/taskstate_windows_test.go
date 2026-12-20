package taskstate

import (
	"reflect"
	"strings"
	"testing"

	"nice.studio/mygo/internal/storedb"
)

func execSQL(t *testing.T, db *storedb.DB, sql string) [][]any {
	t.Helper()
	res, err := db.Execute(sql)
	if err != nil {
		t.Fatalf("%s: %v", sql, err)
	}
	return res.Rows
}

func fixture(t *testing.T) *storedb.DB {
	t.Helper()
	db, err := storedb.Open(":memory:", 1000)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	for _, s := range []string{
		`CREATE TABLE missions(mission_id PRIMARY KEY,status,pause_reason,updated_at,owner_generation,
            supervisor_pid,supervisor_create_time_ns,worker_pid,worker_create_time_ns,job_tree_cleaned)`,
		`INSERT INTO missions VALUES ('m','running','','old',3,1,2,3,4,1)`,
		`CREATE TABLE approvals(mission_id,status,mission_generation,dispatch_state,revoked_reason,decided_at)`,
		`INSERT INTO approvals(mission_id,status,mission_generation) VALUES ('m','pending',NULL),
            ('m','pending',3),('m','pending',4),('m','approved',2),('other','pending',1)`,
		`CREATE TABLE workflow_merge_authorizations(mission_id,status,owner_generation,revoked_reason,updated_at)`,
		`INSERT INTO workflow_merge_authorizations(mission_id,status,owner_generation)
            VALUES ('m','authorized',3),('m','authorized',4),('m','merged',2)`,
		`CREATE TABLE workflow_runs(mission_id,status,updated_at)`,
		`INSERT INTO workflow_runs VALUES('m','running','old')`,
		`CREATE TABLE workflow_node_runs(mission_id,node_id,attempt_no,status,error_code,error_message,ended_at)`,
		`INSERT INTO workflow_node_runs VALUES ('m','a',1,'completed',NULL,NULL,'old'),
            ('m','a',2,'awaiting_human',NULL,NULL,NULL),('m','b',1,'ready',NULL,NULL,'keep')`,
	} {
		execSQL(t, db, s)
	}
	return db
}

var task = Task{ID: "m", Now: "new", Generation: 3}

func testOwner() Owner {
	created := int64(1781234567890123456)
	return Owner{WorkerCreated: &created, ResetCleaned: true}
}

func TestAdvanceRevokesOnlyStaleGrants(t *testing.T) {
	db := fixture(t)
	out, err := task.Advance(db, testOwner())
	if err != nil || out.Generation != int64(4) {
		t.Fatal(out, err)
	}
	for query, want := range map[string][][]any{
		"SELECT owner_generation,worker_create_time_ns,supervisor_pid,job_tree_cleaned FROM missions": {{int64(4), int64(1781234567890123456), nil, int64(0)}},
		"SELECT status FROM approvals ORDER BY rowid":                                                 {{"expired"}, {"expired"}, {"pending"}, {"approved"}, {"pending"}},
		"SELECT status FROM workflow_merge_authorizations ORDER BY rowid":                             {{"revoked"}, {"authorized"}, {"merged"}},
	} {
		if got := execSQL(t, db, query); !reflect.DeepEqual(got, want) {
			t.Fatalf("%s: got %v want %v", query, got, want)
		}
	}
}

func TestLateFailureRollsBackOnlyTaskWrites(t *testing.T) {
	db := fixture(t)
	execSQL(t, db, `CREATE TRIGGER reject BEFORE UPDATE ON workflow_merge_authorizations
        BEGIN SELECT RAISE(ABORT,'late failure'); END`)
	for _, outer := range []bool{false, true} {
		if outer {
			execSQL(t, db, "BEGIN IMMEDIATE")
			execSQL(t, db, "UPDATE missions SET updated_at='outer'")
		}
		if out, err := task.Advance(db, testOwner()); err == nil || out != (Result{}) {
			t.Fatal("expected empty result on final statement failure", out, err)
		}
		if db.InTransaction() != outer {
			t.Fatal("changed caller transaction boundary")
		}
		row := execSQL(t, db, "SELECT owner_generation,updated_at,(SELECT COUNT(*) FROM approvals WHERE status='expired') FROM missions")[0]
		if row[0] != int64(3) || row[2] != int64(0) || (outer && row[1] != "outer") {
			t.Fatal(row)
		}
		if outer {
			execSQL(t, db, "ROLLBACK")
		}
	}
}

func TestCancelHonorsCheckpointAndExistingEndTime(t *testing.T) {
	db := fixture(t)
	for _, attempt := range []int{1, 2} {
		out, err := task.Cancel(db, "stop", &Checkpoint{ID: "a", Attempt: int64(attempt)})
		if err != nil {
			t.Fatal(err)
		}

		if attempt == 1 && out.Code != "stale_checkpoint" {
			t.Fatal(out)
		}
		if attempt == 2 && (out.Code != "cancelled" || out.Count != int64(2)) {
			t.Fatal(out)
		}
	}
	got := execSQL(t, db, "SELECT status,ended_at FROM workflow_node_runs ORDER BY rowid")
	want := [][]any{{"completed", "old"}, {"cancelled", "new"}, {"cancelled", "keep"}}
	if !reflect.DeepEqual(got, want) {
		t.Fatal(got)
	}
}

func TestMalformedWritesDoNotChangeState(t *testing.T) {
	db := fixture(t)
	for _, bad := range []Task{{Now: "new", Generation: 3}, {ID: "m", Generation: 3}, {ID: "m", Now: "new"}} {
		if _, err := bad.Advance(db, testOwner()); err == nil || db.InTransaction() {
			t.Fatal(bad, err)
		}
	}
	if _, err := task.Cancel(db, "", nil); err == nil || db.InTransaction() {
		t.Fatal("empty reason", err)
	}
	if got, err := (Task{ID: "m", Now: "new", Generation: 2}).Cancel(db, "stop", nil); err != nil || got.Code != "stale_generation" {
		t.Fatal(got, err)
	}
	// Fail the last write, after the nodes and workflow have both been updated.
	execSQL(t, db, `CREATE TRIGGER reject_cancel BEFORE UPDATE ON missions BEGIN SELECT RAISE(ABORT,'cancel failed'); END`)
	out, err := task.Cancel(db, "stop", nil)
	if err == nil || out != (Result{}) || !strings.Contains(err.Error(), "cancel failed") || db.InTransaction() {
		t.Fatal(out, err)
	}
	row := execSQL(t, db, "SELECT owner_generation,status,updated_at FROM missions")[0]
	if row[0] != int64(3) || row[1] != "running" || row[2] != "old" {
		t.Fatal(row)
	}
	if got := execSQL(t, db, "SELECT status,updated_at FROM workflow_runs")[0]; got[0] != "running" || got[1] != "old" {
		t.Fatal(got)
	}
	if got := execSQL(t, db, "SELECT status,ended_at FROM workflow_node_runs ORDER BY rowid"); !reflect.DeepEqual(got, [][]any{{"completed", "old"}, {"awaiting_human", nil}, {"ready", "keep"}}) {
		t.Fatal(got)
	}
}
