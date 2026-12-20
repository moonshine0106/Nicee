package storedb

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func testDB(t *testing.T, path string) *DB {
	t.Helper()
	db, err := Open(path, 20)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := db.Close(); err != nil {
			t.Error(err)
		}
	})
	return db
}

func execute(t *testing.T, db *DB, sql string, args ...any) Result {
	t.Helper()
	r, err := db.Execute(sql, args...)
	if err != nil {
		t.Fatalf("%s: %v", sql, err)
	}
	return r
}

func wantCode(t *testing.T, err error, code int) {
	t.Helper()
	var se *Error
	if !errors.As(err, &se) || se.Code != code || se.Message == "" {
		t.Fatalf("expected SQLite %d, got %#v", code, err)
	}
}

func TestValues(t *testing.T) {
	db := testDB(t, ":memory:")
	args := []any{
		nil, -23, int64(math.MinInt64), json.Number("9223372036854775807"),
		true, false, -0.00321, json.Number("3.141592653589793"), json.Number("1e-11"),
		"花🌸\x00\n叶", "", []byte{0, 255, 19, 0}, []byte{},
	}
	want := []any{
		nil, int64(-23), int64(math.MinInt64), int64(math.MaxInt64),
		int64(1), int64(0), -0.00321, float64(math.Pi), 1e-11,
		"花🌸\x00\n叶", "", []byte{0, 255, 19, 0}, []byte{},
	}
	execute(t, db, "CREATE TABLE vals(a,b,c,d,e,f,g,h,i,j,k,l,m)")
	execute(t, db, "INSERT INTO vals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", args...)
	r := execute(t, db, "SELECT * FROM vals")
	if !reflect.DeepEqual(r.Rows, [][]any{want}) {
		t.Fatalf("values changed: %#v", r.Rows)
	}
	r = execute(t, db, "SELECT j AS 标题, k AS 标题 FROM vals WHERE 0")
	if !reflect.DeepEqual(r.Columns, []string{"标题", "标题"}) || r.Rows == nil || len(r.Rows) != 0 {
		t.Fatalf("empty result lost columns: %#v", r)
	}
	if path, _ := libraryPath(); filepath.Base(path) == "sqlite3.dll" {
		r = execute(t, db, `SELECT json_extract('{"ok":17}', '$.ok')`)
		if r.Rows[0][0] != int64(17) {
			t.Fatal("JSON1 missing")
		}
	}
}

func TestEach(t *testing.T) {
	db := testDB(t, ":memory:")
	wantCode(t, db.Each("PRAGMA query_only=ON", nil), sqliteUsage)
	if execute(t, db, "PRAGMA query_only").Rows[0][0] != int64(0) {
		t.Fatal("nil visitor changed connection state")
	}
	stop := errors.New("stop")
	var rows []any
	err := db.Each("SELECT ? UNION ALL SELECT 2 UNION ALL SELECT 3", func(row []any) error {
		rows = append(rows, row[0])
		if len(rows) == 2 {
			return stop
		}
		return nil
	}, 1)
	if !errors.Is(err, stop) || !reflect.DeepEqual(rows, []any{int64(1), int64(2)}) {
		t.Fatal(rows, err)
	}
	execute(t, db, "SELECT 1")
}

func TestStatements(t *testing.T) {
	db := testDB(t, ":memory:")
	execute(t, db, "CREATE TABLE data(id INTEGER PRIMARY KEY, v TEXT UNIQUE)")
	for _, tc := range []struct {
		sql  string
		args []any
		code int
	}{
		{"-- only comment", nil, 21},
		{"/* initial */ PRAGMA query_only=ON; SELECT 1", nil, 21},
		{"PRAGMA query_only=ON", []any{1}, 25},
		{"EXPLAIN PRAGMA query_only=ON; SELECT 1", nil, 21},
		{"/* before */ explain/**/query -- note\n plan PrAgMa query_only=ON; SELECT 1", nil, 21},
		{"EXPLAIN PRAGMA query_only=ON", []any{1}, 25},
		{"INSERT INTO data VALUES(1,'x'); /*tail*/ DELETE FROM data", nil, 21},
		{"INSERT INTO data VALUES(1,'x')\x00; SELECT 1", nil, 21},
		{"INSERT INTO data VALUES(1,?)", nil, 25},
		{"INSERT INTO data VALUES(1,'x')", []any{1}, 25},
		{"SELECT ?", []any{json.Number("9223372036854775808")}, 25},
		{"SELECT ?", []any{math.NaN()}, 20},
		{"SELECT ?", []any{map[string]any{}}, 20},
		{"SELECT CAST(x'ff' AS TEXT)", nil, 20},
		{"SELECT zeroblob(33554433)", nil, 18},
		{strings.Repeat(" ", maxSQL+1), nil, 18},
	} {
		_, err := db.Execute(tc.sql, tc.args...)
		wantCode(t, err, tc.code)
	}
	if execute(t, db, "PRAGMA query_only").Rows[0][0] != int64(0) {
		t.Fatal("rejected PRAGMA changed connection state")
	}
	execute(t, db, "EXPLAIN QUERY PLAN SELECT ? FROM data", 1)
	execute(t, db, "EXPLAIN PRAGMA table_info('table;name')")
	execute(t, db, "PRAGMA table_info('table;name'); -- tail")
	if len(execute(t, db, "SELECT * FROM data").Rows) != 0 {
		t.Fatal("rejected statement was executed")
	}
	const insert = "/* comment */ -- header\n INSERT INTO data VALUES(?,?); -- tail"
	const id = int64(9007199254740993)
	r := execute(t, db, insert, id, "secret;")
	if r.RowCount != 1 || execute(t, db, "SELECT id FROM data").Rows[0][0] != id {
		t.Fatalf("insert failed: %+v", r)
	}
	for sql, n := range map[string]int64{
		"SELECT ';' AS a; /* ; */":           -1,
		"PRAGMA user_version":                -1,
		"EXPLAIN DELETE FROM data":           -1,
		"CREATE TABLE more(x)":               -1,
		"UPDATE data SET v='new' WHERE id=0": 0,
		"DELETE FROM data WHERE id>0":        1,
	} {
		r = execute(t, db, sql)
		if r.RowCount != n {
			t.Fatalf("%s: %+v", sql, r)
		}
	}
}

func TestTransactionStateAndLocks(t *testing.T) {
	path := filepath.Join(t.TempDir(), "事务.db")
	a, b := testDB(t, path), testDB(t, path)
	execute(t, a, "CREATE TABLE data(v UNIQUE)")
	execute(t, a, "BEGIN IMMEDIATE")
	execute(t, a, "INSERT INTO data VALUES(1)")
	_, err := b.Execute("BEGIN IMMEDIATE")
	wantCode(t, err, 5)
	if !a.InTransaction() || b.InTransaction() || len(execute(t, b, "SELECT * FROM data").Rows) != 0 {
		t.Fatal("wrong transaction state or dirty read")
	}
	_, err = a.Execute("INSERT OR ROLLBACK INTO data VALUES(1)")
	wantCode(t, err, 19)
	if a.InTransaction() {
		t.Fatal("SQLite rolled back but connection still marked active")
	}
	execute(t, b, "SAVEPOINT outer_tx")
	execute(t, b, "INSERT INTO data VALUES(2)")
	if !b.InTransaction() {
		t.Fatal("expected open savepoint")
	}
	execute(t, b, "RELEASE outer_tx")
	execute(t, b, "BEGIN")
	execute(t, b, "DELETE FROM data")
	if err := b.Close(); err != nil || b.InTransaction() {
		t.Fatal("close", err)
	}
	_, err = b.Execute("SELECT 1")
	wantCode(t, err, 21)
	if !reflect.DeepEqual(execute(t, a, "SELECT * FROM data").Rows, [][]any{{int64(2)}}) {
		t.Fatal("closing did not roll back pending writes")
	}
}

func TestNoAdditionalFiles(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "禁止.db")
	db := testDB(t, filepath.Join(dir, "数据.db"))
	execute(t, db, "CREATE TABLE data(x)")
	for _, sql := range []string{"ATTACH DATABASE ? AS extra", "VACUUM INTO ?"} {
		if _, err := db.Execute(sql, path); err == nil {
			t.Fatalf("unexpectedly accepted %s", sql)
		}
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatalf("extra file created by %s", sql)
		}
	}
	execute(t, db, "INSERT INTO data VALUES(1)")
}

func TestReadOnly(t *testing.T) {
	dir := t.TempDir()
	archive := filepath.Join(dir, "归档 %23#测试.db")
	db := testDB(t, archive)
	execute(t, db, "CREATE TABLE data(x)")
	execute(t, db, "INSERT INTO data VALUES(42)")
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	for _, immutable := range []bool{true, false} {
		ro, err := OpenReadOnly(archive, 0, immutable)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { ro.Close() })
		if execute(t, ro, "SELECT x FROM data").Rows[0][0] != int64(42) {
			t.Fatal("unexpected snapshot")
		}
		if execute(t, ro, "PRAGMA query_only").Rows[0][0] != int64(1) {
			t.Fatal("query_only disabled")
		}
		if r := execute(t, ro, "PRAGMA trusted_schema"); len(r.Rows) > 0 && r.Rows[0][0] != int64(0) {
			t.Fatal("trusted_schema enabled")
		}
		_, err = ro.Execute("DELETE FROM data")
		wantCode(t, err, 8)
		if immutable {
			_, err = ro.Execute("SELECT zeroblob(1048577)")
			wantCode(t, err, 18)
			for _, suffix := range []string{"-wal", "-shm", "-journal"} {
				if _, err = os.Stat(archive + suffix); !os.IsNotExist(err) {
					t.Fatalf("immutable reader created %s", suffix)
				}
			}
		}
		if err := ro.Close(); err != nil {
			t.Fatal(err)
		}
	}
	_, err := OpenReadOnly(filepath.Join(dir, "missing.db"), 0, true)
	wantCode(t, err, 14)
}

func TestRecoveryAndNestedTx(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "missing.db")
	if db, err := OpenExisting(missing, 100); err == nil {
		db.Close()
		t.Fatal("recreated database")
	}
	if _, err := os.Stat(missing); !os.IsNotExist(err) {
		t.Fatal(err)
	}
	db := testDB(t, ":memory:")
	execute(t, db, "CREATE TABLE counts(n INTEGER)")
	if err := db.Tx(func(db *DB) error {
		if _, err := db.Execute("INSERT INTO counts VALUES(1)"); err != nil {
			return err
		}
		func() {
			defer func() {
				if recover() == nil {
					t.Fatal("missing panic")
				}
			}()
			db.Tx(func(db *DB) error {
				execute(t, db, "INSERT INTO counts VALUES(2)")
				panic("interrupted")
			})
		}()
		if !db.InTransaction() {
			t.Fatal("outer transaction lost")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	rows := execute(t, db, "SELECT n FROM counts").Maps()
	if len(rows) != 1 || rows[0]["n"] != int64(1) || db.InTransaction() {
		t.Fatal(rows)
	}
}

func TestReadTxRequiresSelectAndReleasesSession(t *testing.T) {
	db := testDB(t, filepath.Join(t.TempDir(), "view.db"))
	execute(t, db, "CREATE TABLE example(n INTEGER)")
	stop := errors.New("interrupt read")
	err := db.ReadTx(func(q Reader) error {
		for _, sql := range []string{"UPDATE example SET n=1", "BEGIN", "PRAGMA query_only=OFF", "SELECT 1; DELETE FROM example"} {
			if _, err := q.Query(sql); err == nil {
				t.Errorf("allowed %s", sql)
			}
		}
		if _, err := q.Query("SELECT n FROM example"); err != nil {
			return err
		}
		return stop
	})
	if !errors.Is(err, stop) || db.InTransaction() {
		t.Fatalf("read leaked: %v", err)
	}
	execute(t, db, "INSERT INTO example VALUES (1)")
}
