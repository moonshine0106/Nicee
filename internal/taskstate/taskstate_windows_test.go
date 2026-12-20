package taskstate

import (
	"encoding/json"
	"reflect"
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

const advancePayload = `{"mission_id":"m","now":"new","generation":3,"worker_create_time_ns":1781234567890123456,"reset_job_tree_cleaned":true}`

func TestAdvanceRevokesOnlyStaleGrants(t *testing.T) {
	db := fixture(t)
	out, err := Handle(db, "task.advance_generation", json.RawMessage(advancePayload))
	if err != nil || out.(response)["generation"] != int64(4) {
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
		if _, err := Handle(db, "task.advance_generation", json.RawMessage(advancePayload)); err == nil {
			t.Fatal("expected failure on final statement")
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
		payload, _ := json.Marshal(map[string]any{"mission_id": "m", "now": "new", "pause_reason": "stop",
			"checkpoint": map[string]any{"node_id": "a", "attempt_no": attempt, "generation": 3}})
		out, err := Handle(db, "task.cancel_workflow", payload)
		if err != nil {
			t.Fatal(err)
		}
		r := out.(response)
		if attempt == 1 && r["code"] != "stale_checkpoint" {
			t.Fatal(out)
		}
		if attempt == 2 && (r["code"] != "cancelled" || r["count"] != int64(2)) {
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
	for op, raw := range map[string]string{
		"task.update_mission":    `{"mission_id":"m","now":"new","updates":{"status=? WHERE 1 --":"bad"}}`,
		"task.complete_workflow": `{"mission_id":"m","now":"new"}`,
		"task.abort_legacy":      `{"mission_id":"m","now":"new"}`,
	} {
		if _, err := Handle(db, op, json.RawMessage(raw)); err == nil || db.InTransaction() {
			t.Fatal(op, err)
		}
	}
	if got := execSQL(t, db, "SELECT updated_at FROM missions"); got[0][0] != "old" {
		t.Fatal(got)
	}
}

func TestCompletionUsesLatestAttemptsAndLeavesCommitToCaller(t *testing.T) {
	db := fixture(t)
	payload := json.RawMessage(`{"mission_id":"m","now":"new","generation":3,"node_ids":["b","a"]}`)
	complete := func() response {
		t.Helper()
		out, err := Handle(db, "task.complete_workflow", payload)
		if err != nil {
			t.Fatal(err)
		}
		return out.(response)
	}
	if got := complete(); !reflect.DeepEqual(got["incomplete"], []string{"b", "a"}) {
		t.Fatal(got)
	}
	execSQL(t, db, "BEGIN IMMEDIATE")
	execSQL(t, db, "UPDATE workflow_node_runs SET status='completed'")
	if got := complete(); got["complete"] != true || got["count"] != int64(1) || !db.InTransaction() {
		t.Fatal(got)
	}
	query := "SELECT m.status,w.status FROM missions m JOIN workflow_runs w USING(mission_id)"
	if got := execSQL(t, db, query); !reflect.DeepEqual(got, [][]any{{"completed", "completed"}}) {
		t.Fatal(got)
	}
	execSQL(t, db, "ROLLBACK")
	if got := execSQL(t, db, query); !reflect.DeepEqual(got, [][]any{{"running", "running"}}) {
		t.Fatal(got)
	}
}

func TestLegacyAbortRevokesOnlyItsPendingApprovals(t *testing.T) {
	db := fixture(t)
	payload := json.RawMessage(`{"mission_id":"m","now":"new","generation":3}`)
	for _, want := range []int64{0, 1, 0} {
		out, err := Handle(db, "task.abort_legacy", payload)
		if err != nil || out.(response)["count"] != want {
			t.Fatal(out, err)
		}
		execSQL(t, db, "DELETE FROM workflow_runs")
	}
	got := execSQL(t, db, "SELECT status,dispatch_state FROM approvals ORDER BY rowid")
	want := [][]any{{"expired", "revoked"}, {"expired", "revoked"}, {"expired", "revoked"}, {"approved", nil}, {"pending", nil}}
	if !reflect.DeepEqual(got, want) {
		t.Fatal(got)
	}
}
