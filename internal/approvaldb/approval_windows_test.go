package approvaldb

import (
	"encoding/json"
	"testing"

	"nice.studio/mygo/internal/records"
	"nice.studio/mygo/internal/storedb"
)

func TestDispatchTransaction(t *testing.T) {
	db, err := storedb.Open(":memory:", 1000)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	must := func(sql string) storedb.Result {
		t.Helper()
		res, err := db.Execute(sql)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}
	scope := json.RawMessage(`{"id":"a","mission_id":"m","generation":1,"summary_sha256":"s","now":"2026","approved":true}`)
	if _, err := Handle(db, "approval.dispatch", scope); err == nil {
		t.Fatal("dispatch outside transaction")
	}
	must("BEGIN IMMEDIATE")
	if _, err := records.Handle(db, "records.schema", json.RawMessage("{}")); err != nil {
		t.Fatal(err)
	}
	must(`INSERT INTO missions (mission_id,title,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,owner_generation,created_at,updated_at,stage_models_json)
         VALUES ('m','','','','','','','running',1,'','','{}')`)
	must(`INSERT INTO approvals (id,task_id,approval_type,risk_level,summary,request_json,status,mission_id,mission_generation,operation_summary_sha256,deadline_at,created_at)
        VALUES ('a','t','other','low','','{}','pending','m',1,'s','2026','')`)
	call := func(op string) any {
		t.Helper()
		res, err := Handle(db, "approval."+op, scope)
		if err != nil || !db.InTransaction() {
			t.Fatal(op, err)
		}
		return res
	}
	if len(call("decide").(storedb.Result).Rows) != 1 || len(call("decide").(storedb.Result).Rows) != 0 {
		t.Fatal("decision replay")
	}
	must("SAVEPOINT before_dispatch")
	if call("dispatch") != true || call("dispatch") != false {
		t.Fatal("dispatch replay")
	}
	must("ROLLBACK TO before_dispatch")
	must("UPDATE missions SET owner_generation=2")
	if call("dispatch") != false {
		t.Fatal("stale dispatch")
	}
	row := must("SELECT status,dispatch_state,revoked_reason FROM approvals").Rows[0]
	if row[0] != "cancelled" || row[1] != "revoked" || row[2] != "APPROVAL_INVALIDATED_BEFORE_DISPATCH" {
		t.Fatal(row)
	}
	must("ROLLBACK")
}

func TestRejectInvalidTransition(t *testing.T) {
	db, err := storedb.Open(":memory:", 1000)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	if _, err = db.Execute("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ op, payload string }{
		{"approval.close", `{"status":"approved"}`},
		{"approval.decide", `{"now":"2026"}`},
		{"approval.merge_transition", `{"now":"2026","record":{"owner_generation":3}}`},
		{"approval.dispatch", `{"now":"2026","generation":1,"bypass":true}`},
	} {
		if _, err := Handle(db, tc.op, json.RawMessage(tc.payload)); err == nil {
			t.Fatal(tc.op)
		}
		if !db.InTransaction() {
			t.Fatal("caller transaction lost")
		}
	}
}
