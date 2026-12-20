package approvaldb

import (
	"testing"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/records"
	"nice.studio/mygo/internal/storedb"
)

func approvalFixture(t *testing.T) (*storedb.DB, func(string) storedb.Result) {
	t.Helper()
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
	must("BEGIN IMMEDIATE")
	if err := records.InitSchema(db); err != nil {
		t.Fatal(err)
	}
	must(`INSERT INTO missions (mission_id,title,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,owner_generation,created_at,updated_at,stage_models_json)
         VALUES ('m','','','','','','','running',1,'','','{}')`)
	must(`INSERT INTO approvals (id,task_id,approval_type,risk_level,summary,request_json,status,mission_id,mission_generation,operation_summary_sha256,deadline_at,dispatch_state,created_at)
        VALUES ('a','t','other','low','','{}','pending','m',1,'s','2026','pending','')`)
	must("COMMIT")
	return db, must
}
func TestDispatchTransaction(t *testing.T) {
	db, must := approvalFixture(t)
	r := Request{ID: "a", Mission: "m", Generation: 1, Summary: "s", Now: "2026", Approved: true}
	if _, err := r.Decide(db); err == nil {
		t.Fatal("decision outside transaction")
	}
	must("BEGIN IMMEDIATE")
	d, err := r.Decide(db)
	if err != nil || d == nil {
		t.Fatal(d, err)
	}
	if again, e := r.Decide(db); e != nil || again != nil {
		t.Fatal("decision replay", again, e)
	} else if sent, e := again.Dispatch(db, r.Now); sent || e == nil {
		t.Fatal("missing decision dispatched", sent, e)
	}
	check := func(want bool) {
		t.Helper()
		if got, e := d.Dispatch(db, r.Now); e != nil || got != want || !db.InTransaction() {
			t.Fatal(got, e)
		}
	}
	must("SAVEPOINT before_dispatch")
	check(true)
	check(false)
	must("ROLLBACK TO before_dispatch")
	must("UPDATE missions SET owner_generation=2")
	check(false)
	row := must("SELECT status,dispatch_state,revoked_reason FROM approvals").Rows[0]
	if row[0] != "cancelled" || row[1] != "revoked" || row[2] != "APPROVAL_INVALIDATED_BEFORE_DISPATCH" {
		t.Fatal(row)
	}
	must("ROLLBACK")
	if _, err := d.Dispatch(db, r.Now); err == nil {
		t.Fatal("dispatch outside transaction")
	}
}

func TestRejectInvalidTransition(t *testing.T) {
	db, must := approvalFixture(t)
	must("BEGIN IMMEDIATE")
	r := Request{ID: "a", Mission: "m", Summary: "s", Now: "2026"}
	_, missing := r.Decide(db)
	for _, err := range []error{missing, r.Close(db, "approved"), RevokePolicy(db, "", "test", "2026")} {
		if err == nil {
			t.Fatal("invalid approval transition accepted")
		}
		if !db.InTransaction() {
			t.Fatal("caller transaction lost")
		}
		row := must("SELECT status,dispatch_state,revoked_reason,decided_at FROM approvals WHERE id='a'").Rows[0]
		if row[0] != "pending" || row[1] != "pending" || row[2] != nil || row[3] != nil {
			t.Fatal(row)
		}
	}
	must("ROLLBACK")
}

func TestPolicyDispatchRechecksLiveTerms(t *testing.T) {
	db, must := approvalFixture(t)
	must("BEGIN IMMEDIATE")
	must("UPDATE approvals SET deadline_at=NULL")
	if _, err := db.Execute(`INSERT INTO project_policies(policy_id,repo_common_dir_sha256,policy_version_sha256,target_branch,frozen_gate_commands_sha256,signed_at,expires_at)
 VALUES('p',?,'','',?,'2026','2030-01-01T00:00:00Z')`, approval.Digest(""), approval.Digest("[]")); err != nil {
		t.Fatal(err)
	}
	version := approval.PolicyVersion(must("SELECT * FROM project_policies").Maps()[0])
	if _, err := db.Execute("UPDATE project_policies SET policy_version_sha256=?", version); err != nil {
		t.Fatal(err)
	}
	r := Request{ID: "a", Mission: "m", Generation: 1, Summary: "s", Now: "2026-01-01T00:00:00Z", Approved: true, Actor: "project_policy:p", Policy: "p", Version: version}
	d, err := r.Decide(db)
	if err != nil || d == nil {
		t.Fatal(d, err)
	}
	must("SAVEPOINT dispatch")
	for _, tc := range []struct {
		sql, at string
		ok      bool
	}{
		{"UPDATE project_policies SET max_concurrency=3", r.Now, false},
		{"UPDATE project_policies SET revoked_at='now'", r.Now, false},
		{"SELECT 1", "2030-01-01T00:00:00Z", false},
		{"SELECT 1", r.Now, true},
	} {
		must("ROLLBACK TO dispatch")
		must(tc.sql)
		if ok, err := d.Dispatch(db, tc.at); err != nil || ok != tc.ok {
			t.Fatal(tc, ok, err)
		}
	}
	must("ROLLBACK")
}
