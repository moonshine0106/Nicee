package nodestate

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"nice.studio/mygo/internal/storedb"
)

func setup(t *testing.T) *storedb.DB {
	t.Helper()
	db, err := storedb.Open(filepath.Join(t.TempDir(), "节点.db"), 500)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	for _, sql := range []string{
		"CREATE TABLE missions(mission_id TEXT PRIMARY KEY, owner_generation INTEGER, pause_reason TEXT)",
		"CREATE TABLE workflow_runs(mission_id TEXT PRIMARY KEY, status TEXT)",
		"CREATE TABLE workflow_node_runs(mission_id TEXT, node_id TEXT, attempt_no INTEGER, status TEXT, review_verdict TEXT, output_text TEXT, UNIQUE(mission_id,node_id,attempt_no))",
		"INSERT INTO missions VALUES ('m',9007199254740993,'')",
		"INSERT INTO workflow_runs VALUES ('m','running')",
		`INSERT INTO workflow_node_runs VALUES
            ('m','b',1,'awaiting_human',NULL,'old'),('m','a',1,'pending',NULL,''),
            ('m','b',2,'awaiting_human',NULL,'新'),('x','b',3,'running',NULL,'')`,
	} {
		if _, err := db.Execute(sql); err != nil {
			t.Fatal(err)
		}
	}
	return db
}

func TestLatestAndOutput(t *testing.T) {
	db := setup(t)
	get := func(op, raw string) storedb.Result {
		t.Helper()
		out, err := Handle(db, op, json.RawMessage(raw))
		if err != nil {
			t.Fatal(err)
		}
		return out.(storedb.Result)
	}
	rows := get("node.latest", `{"mission_id":"m"}`).Rows
	if len(rows) != 2 || rows[0][5] != "新" || rows[1][1] != "a" {
		t.Fatal(rows)
	}
	one := get("node.output", `{"mission_id":"m","node_id":"b","attempt_no":2}`)
	if !reflect.DeepEqual(one.Columns, []string{"node_id", "attempt_no", "status", "review_verdict", "output_text"}) ||
		len(one.Rows) != 1 || one.Rows[0][4] != "新" {
		t.Fatal(one)
	}
}

func TestFencesAndTransactionOwnership(t *testing.T) {
	db := setup(t)
	req := map[string]any{
		"mission_id": "m", "node_id": "b", "attempt_no": 1, "fields": map[string]string{"status": "ready"},
		"checkpoint_generation": int64(9007199254740993),
	}
	check := func(want int64) {
		t.Helper()
		raw, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		out, err := Handle(db, "node.update", raw)
		if err != nil || out.(map[string]any)["rowcount"] != want {
			t.Fatalf("got %v %v, want %d", out, err, want)
		}
	}
	check(0) // An older checkpoint is still awaiting human input.
	req["attempt_no"] = 2
	req["expected_generation"] = int64(9007199254740992)
	check(0)
	delete(req, "expected_generation")
	req["only_if_statuses"] = []string{}
	check(0)
	req["only_if_statuses"] = []string{"awaiting_human"}
	if _, err := db.Execute("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	check(1)
	if _, err := db.Execute("ROLLBACK"); err != nil {
		t.Fatal(err)
	}
	check(1)
	check(0)
	_, err := Handle(db, "node.update", json.RawMessage(`{"mission_id":"m","node_id":"b","attempt_no":2,"fields":{"id":"oops"}}`))
	if err == nil || db.InTransaction() {
		t.Fatal("invalid field accepted or transaction left open")
	}
}

func TestInsertRollbackAndRetryIdentity(t *testing.T) {
	db := setup(t)
	fields := map[string]any{"id": "b3", "kind": "execute", "title": "重试"}
	for _, col := range mutable {
		if col != "status" && col != "review_verdict" && col != "output_text" {
			if _, err := db.Execute("ALTER TABLE workflow_node_runs ADD COLUMN " + col + " TEXT"); err != nil {
				t.Fatal(err)
			}
		}
		fields[col] = nil
	}
	for _, col := range []string{"id", "kind", "title"} {
		if _, err := db.Execute("ALTER TABLE workflow_node_runs ADD COLUMN " + col + " TEXT"); err != nil {
			t.Fatal(err)
		}
	}
	fields["status"], fields["output_text"] = "ready", strings.Repeat("字", 2048)
	raw, err := json.Marshal(map[string]any{"mission_id": "m", "node_id": "b", "attempt_no": 3, "fields": fields})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Execute("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	badRetry := json.RawMessage(`{"mission_id":"m","node_id":"b","attempt_no":2,"fields":{"status":"failed"},"retry":{"mission_id":"m","node_id":"b","attempt_no":4}}`)
	result, err := Handle(db, "node.update", badRetry)
	if err != nil || result.(map[string]any)["code"] != "INVALID_RETRY" {
		t.Fatalf("%v %v", result, err)
	}
	if _, err = Handle(db, "node.insert", raw); err != nil {
		t.Fatal(err)
	}
	rows, err := db.Execute("SELECT status,output_text FROM workflow_node_runs WHERE mission_id='m' AND node_id='b' ORDER BY attempt_no")
	if err != nil || len(rows.Rows) != 3 || rows.Rows[1][0] != "awaiting_human" || rows.Rows[2][1] != fields["output_text"] {
		t.Fatal("changed wrong attempt", err)
	}
	if _, err = db.Execute("ROLLBACK"); err != nil {
		t.Fatal(err)
	}
	if _, err = Handle(db, "node.insert", raw); err != nil {
		t.Fatal(err)
	}
	if _, err = Handle(db, "node.insert", raw); err == nil || db.InTransaction() {
		t.Fatal("duplicate accepted or transaction left open")
	}
}
