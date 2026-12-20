// Package storedb exposes one SQLite connection per Nice store session.
// The portable Windows build loads the operating system's winsqlite3.dll.
package storedb

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"unicode/utf8"
	"unsafe"
)

const (
	sqliteRow   = 100
	sqliteDone  = 101
	sqliteBusy  = 5
	sqliteNoMem = 7
	sqliteOpen  = 14
	sqliteBig   = 18
	sqliteType  = 20
	sqliteUsage = 21
	sqliteRange = 25

	maxSQL    = 1 << 20
	maxValue  = 32 << 20
	maxResult = 64 << 20
	maxRows   = 100000
)

type Error struct {
	Code    int
	Message string
}

func (e *Error) Error() string { return e.Message }

func IsTooLarge(err error) bool {
	var e *Error
	return errors.As(err, &e) && e.Code == sqliteBig
}

type Result struct {
	Columns  []string `json:"columns"`
	Rows     [][]any  `json:"rows"`
	RowCount int64    `json:"rowcount"`
}

func (r Result) Maps() []map[string]any {
	rows := make([]map[string]any, len(r.Rows))
	for i, values := range r.Rows {
		row := make(map[string]any, len(r.Columns))
		for j, k := range r.Columns {
			row[k] = values[j]
		}
		rows[i] = row
	}
	return rows
}

// Operations are serialized, including reading connection-local counters.
// A caller issuing multiple statements in a transaction owns that session.
type DB struct {
	mu sync.Mutex
	h  uintptr
}

func libraryPath() (string, error) {
	root := os.Getenv("SystemRoot")
	if !filepath.IsAbs(root) {
		return "", fmt.Errorf("invalid SystemRoot")
	}
	return filepath.Join(root, "System32", "winsqlite3.dll"), nil
}

var (
	sqlite     = make(map[string]*syscall.Proc)
	kernel     = syscall.NewLazyDLL("kernel32.dll")
	moveMemory = kernel.NewProc("RtlMoveMemory")
	strlen     = kernel.NewProc("lstrlenA")
)

// Resolve all entry points before creating any database file. Keep the DLL
// loaded for the process lifetime, even when the last connection closes.
var loadSQLite = sync.OnceValue(func() error {
	path, err := libraryPath()
	if err != nil {
		return err
	}
	dll, err := syscall.LoadDLL(path)
	if err != nil {
		return err
	}
	for _, name := range strings.Fields(`
		initialize open_v2 close_v2 busy_timeout limit errmsg errstr get_autocommit
		prepare_v2 step finalize bind_parameter_count bind_parameter_name bind_null bind_int64
		bind_double bind_text bind_blob column_count column_name column_type
		column_int64 column_double column_text column_blob column_bytes
		changes errcode
	`) {
		p, err := dll.FindProc("sqlite3_" + name)
		if err != nil {
			dll.Release()
			return err
		}
		sqlite[name] = p
	}
	// Explicit initialization also handles SQLite builds with OMIT_AUTOINIT.
	if rc, _, _ := sqlite["initialize"].Call(); rc != 0 {
		return fmt.Errorf("sqlite3_initialize failed: %d", rc)
	}
	return nil
})

func copyBytes(p, n uintptr) []byte {
	b := make([]byte, n)
	if n != 0 {
		moveMemory.Call(uintptr(unsafe.Pointer(&b[0])), p, n)
	}
	return b
}

func cString(p uintptr) string {
	if p == 0 {
		return ""
	}
	n, _, _ := strlen.Call(p)
	return string(copyBytes(p, n))
}

func (d *DB) failure(rc uintptr) error {
	var p uintptr
	if d.h != 0 {
		code, _, _ := sqlite["errcode"].Call(d.h)
		if code&255 == rc&255 {
			p, _, _ = sqlite["errmsg"].Call(d.h)
		}
	}
	if p == 0 {
		p, _, _ = sqlite["errstr"].Call(rc)
	}
	return &Error{int(rc & 255), cString(p)}
}

func Open(path string, timeoutMS int) (*DB, error) {
	return open(path, timeoutMS, 2|4, maxValue) // READWRITE | CREATE
}

// OpenExisting is for recovery writes. Never recreate a missing database.
func OpenExisting(path string, timeoutMS int) (*DB, error) {
	return open(path, timeoutMS, 2, maxValue)
}

// OpenReadOnly never creates the database. An immutable connection is only
// appropriate for an inactive archive, since it skips locking and WAL recovery.
func OpenReadOnly(path string, timeoutMS int, immutable bool) (*DB, error) {
	flags, limit := uintptr(1), maxValue // READONLY
	if immutable {
		abs, err := filepath.Abs(path)
		if err != nil || path == "" || !utf8.ValidString(path) || strings.ContainsRune(path, 0) || len(filepath.VolumeName(abs)) != 2 {
			return nil, &Error{sqliteOpen, "invalid archive path"}
		}
		u := url.URL{Scheme: "file", Path: "/" + filepath.ToSlash(abs), RawQuery: "immutable=1"}
		path = u.String()
		flags |= 0x40 // URI
		limit = 1 << 20
	}
	d, err := open(path, timeoutMS, flags, limit)
	if err != nil {
		return nil, err
	}
	for _, sql := range []string{"PRAGMA trusted_schema=OFF", "PRAGMA query_only=ON"} {
		if _, err := d.Execute(sql); err != nil {
			d.Close()
			return nil, err
		}
	}
	return d, nil
}

func open(path string, timeoutMS int, flags uintptr, limit int) (*DB, error) {
	if timeoutMS < 0 || timeoutMS > math.MaxInt32 {
		return nil, &Error{sqliteRange, "invalid SQLite timeout"}
	}
	raw, err := syscall.BytePtrFromString(path)
	if err != nil || path == "" || !utf8.ValidString(path) {
		return nil, &Error{sqliteOpen, "invalid database path"}
	}
	if err = loadSQLite(); err != nil {
		return nil, &Error{sqliteOpen, err.Error()}
	}
	d := new(DB)
	flags |= 0x10000 // FULLMUTEX
	rc, _, _ := sqlite["open_v2"].Call(uintptr(unsafe.Pointer(raw)), uintptr(unsafe.Pointer(&d.h)), flags, 0)
	if rc == 0 {
		rc, _, _ = sqlite["busy_timeout"].Call(d.h, uintptr(timeoutMS))
	}
	if rc != 0 {
		err = d.failure(rc)
		d.Close()
		return nil, err
	}
	sqlite["limit"].Call(d.h, 0, uintptr(limit)) // SQLITE_LIMIT_LENGTH
	sqlite["limit"].Call(d.h, 7, 0)              // SQLITE_LIMIT_ATTACHED
	return d, nil
}

func (d *DB) Close() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.h != 0 {
		if rc, _, _ := sqlite["close_v2"].Call(d.h); rc != 0 {
			return d.failure(rc)
		}
		d.h = 0
	}
	return nil
}

func (d *DB) InTransaction() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.h != 0 && d.inTransaction()
}

func (d *DB) inTransaction() bool {
	auto, _, _ := sqlite["get_autocommit"].Call(d.h)
	return auto == 0
}

// Tx requires exclusive ownership of this session for the entire callback.
// Nested writes roll back to their savepoint without closing the outer transaction.
func (d *DB) Tx(fn func(*DB) error) error {
	return d.transaction("BEGIN IMMEDIATE", fn)
}

// Reader exposes only single SELECT statements inside a deferred transaction.
// The caller owns the session for the callback, just as for Tx.
type Reader struct{ db *DB }

func (r Reader) Query(sql string, args ...any) (Result, error) {
	if word, _ := sqlWord(sql); word != "SELECT" {
		return Result{}, &Error{sqliteUsage, "snapshot requires a SELECT"}
	}
	return r.db.Execute(sql, args...)
}

func (d *DB) ReadTx(fn func(Reader) error) error {
	return d.transaction("BEGIN", func(db *DB) error { return fn(Reader{db}) })
}

func (d *DB) transaction(begin string, fn func(*DB) error) (err error) {
	commit, undo := "COMMIT", "ROLLBACK"
	nested := d.InTransaction()
	if nested {
		begin, commit, undo = "SAVEPOINT nice_tx", "RELEASE nice_tx", "ROLLBACK TO nice_tx"
	}
	if _, err = d.Execute(begin); err != nil {
		return err
	}
	done := false
	defer func() {
		if done || !d.InTransaction() {
			return
		}
		if _, e := d.Execute(undo); e != nil {
			err = errors.Join(err, e)
			return
		}
		if nested {
			if _, e := d.Execute(commit); e != nil {
				err = errors.Join(err, e)
			}
		}
	}()
	if err = fn(d); err == nil {
		_, err = d.Execute(commit)
		done = err == nil
	}
	return err
}

func (d *DB) bind(stmt, index uintptr, v any) error {
	var rc uintptr
	switch a := v.(type) {
	case nil:
		rc, _, _ = sqlite["bind_null"].Call(stmt, index)
	case bool:
		var n uintptr
		if a {
			n = 1
		}
		rc, _, _ = sqlite["bind_int64"].Call(stmt, index, n)
	case int:
		rc, _, _ = sqlite["bind_int64"].Call(stmt, index, uintptr(a))
	case int64:
		rc, _, _ = sqlite["bind_int64"].Call(stmt, index, uintptr(a))
	case json.Number:
		if strings.ContainsAny(string(a), ".eE") {
			if f, err := a.Float64(); err == nil {
				return d.bind(stmt, index, f)
			}
		} else if n, err := a.Int64(); err == nil {
			return d.bind(stmt, index, n)
		}
		return &Error{sqliteRange, "invalid or out-of-range SQLite number"}
	case float64:
		if math.IsNaN(a) || math.IsInf(a, 0) {
			return &Error{sqliteType, "non-finite SQLite parameter"}
		}
		// On Windows amd64, syscall passes the third argument in XMM2 too.
		rc, _, _ = sqlite["bind_double"].Call(stmt, index, uintptr(math.Float64bits(a)))
	case string, []byte:
		var p *byte
		var n int
		var empty byte
		proc := sqlite["bind_blob"]
		if s, ok := a.(string); ok {
			if !utf8.ValidString(s) {
				return &Error{sqliteType, "invalid UTF-8 parameter"}
			}
			proc, p, n = sqlite["bind_text"], unsafe.StringData(s), len(s)
		} else {
			b := a.([]byte)
			p, n = unsafe.SliceData(b), len(b)
		}
		if n > maxValue {
			return &Error{sqliteBig, "SQLite parameter too large"}
		}
		if n == 0 {
			p = &empty // NULL pointer would bind SQL NULL.
		}
		// SQLITE_TRANSIENT copies exactly n bytes, including embedded NULs.
		rc, _, _ = proc.Call(stmt, index, uintptr(unsafe.Pointer(p)), uintptr(n), ^uintptr(0))
	default:
		return &Error{sqliteType, fmt.Sprintf("unsupported SQLite parameter %T", v)}
	}
	if rc != 0 {
		return d.failure(rc)
	}
	return nil
}

func (d *DB) column(stmt, col uintptr, remaining *int) (any, error) {
	kind, _, _ := sqlite["column_type"].Call(stmt, col)
	switch kind {
	case 1:
		n, _, _ := sqlite["column_int64"].Call(stmt, col)
		return int64(n), nil
	case 2:
		// syscall returns XMM0 in its second result on Windows amd64.
		_, bits, _ := sqlite["column_double"].Call(stmt, col)
		f := math.Float64frombits(uint64(bits))
		if math.IsInf(f, 0) || math.IsNaN(f) {
			return nil, &Error{sqliteType, "non-finite SQLite result"}
		}
		return f, nil
	case 3, 4:
		proc := sqlite["column_text"]
		if kind == 4 {
			proc = sqlite["column_blob"]
		}
		p, _, _ := proc.Call(stmt, col)
		n, _, _ := sqlite["column_bytes"].Call(stmt, col)
		if p == 0 && (kind == 3 || n != 0) {
			return nil, d.failure(sqliteNoMem)
		}
		if n > uintptr(*remaining) {
			return nil, &Error{sqliteBig, "SQLite result too large"}
		}
		*remaining -= int(n)
		b := copyBytes(p, n)
		if kind == 4 {
			return b, nil
		}
		if !utf8.Valid(b) {
			return nil, &Error{sqliteType, "invalid UTF-8 SQLite result"}
		}
		return string(b), nil
	case 5:
		return nil, nil
	}
	return nil, &Error{sqliteType, "unexpected SQLite column type"}
}

// SQLite locates the statement boundary, including quoted text and triggers.
// Only whitespace and comments are permitted after that boundary.
func skipComments(s string) string {
	for {
		s = strings.TrimLeft(s, " \t\n\r\f\ufeff")
		switch {
		case strings.HasPrefix(s, "--"):
			_, s, _ = strings.Cut(s, "\n")
		case strings.HasPrefix(s, "/*"):
			_, s, _ = strings.Cut(s[2:], "*/")
		default:
			return s
		}
	}
}

// Some PRAGMAs change connection state during prepare, before pzTail can
// be checked. Reject a second statement before preparing those commands.
func validPragma(s string) bool {
	for {
		s = skipComments(s)
		if len(s) == 0 {
			return true
		}
		ch := s[0]
		s = s[1:]
		switch ch {
		case ';':
			return skipComments(s) == ""
		case '\'', '"', '`', '[':
			if ch == '[' {
				ch = ']'
			}
			end := strings.IndexByte(s, ch)
			if end < 0 {
				return false
			}
			s = s[end+1:]
		}
	}
}

func sqlWord(sql string) (string, string) {
	s := skipComments(sql)
	i := 0
	for i < len(s) && (s[i] >= 'A' && s[i] <= 'Z' || s[i] >= 'a' && s[i] <= 'z') {
		i++
	}
	return strings.ToUpper(s[:i]), s[i:]
}

// Match sqlite3.Cursor.rowcount. Only direct DML reports changes. For WITH,
// EXPLAIN and non-DML, leave RowCount at -1 instead of reporting stale changes.
func isDML(keyword string) bool {
	switch keyword {
	case "INSERT", "UPDATE", "DELETE", "REPLACE":
		return true
	}
	return false
}

// Named uses SQLite's parameter indexes, including repeated names and quoted
// literals that look like placeholders. Never interpolate values into SQL.
type Named map[string]any

func (d *DB) Execute(sql string, args ...any) (Result, error) {
	return d.execute(sql, nil, args...)
}

// Each streams long reports. The visitor runs under the connection lock.
func (d *DB) Each(sql string, visit func([]any) error, args ...any) error {
	if visit == nil {
		return &Error{sqliteUsage, "missing SQLite row visitor"}
	}
	_, err := d.execute(sql, visit, args...)
	return err
}

func (d *DB) execute(sql string, visit func([]any) error, args ...any) (Result, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.h == 0 {
		return Result{}, &Error{sqliteUsage, "database is closed"}
	}
	if len(sql) > maxSQL {
		return Result{}, &Error{sqliteBig, "SQL statement too large"}
	}
	raw, err := syscall.BytePtrFromString(sql)
	if err != nil || !utf8.ValidString(sql) {
		return Result{}, &Error{sqliteUsage, "invalid SQL text"}
	}
	first, rest := sqlWord(sql)
	if first == "" && strings.HasPrefix(rest, ";") {
		return Result{}, &Error{sqliteUsage, "expected one SQL statement"}
	}
	command := first
	if command == "EXPLAIN" {
		command, rest = sqlWord(rest)
		if command == "QUERY" {
			command, rest = sqlWord(rest)
			if command == "PLAN" {
				command, rest = sqlWord(rest)
			}
		}
	}
	if command == "PRAGMA" {
		if !validPragma(rest) {
			return Result{}, &Error{sqliteUsage, "expected one SQL statement"}
		}
		if len(args) != 0 {
			return Result{}, &Error{sqliteRange, "PRAGMA cannot bind parameters"}
		}
	}
	var stmt, tail uintptr
	rc, _, _ := sqlite["prepare_v2"].Call(d.h, uintptr(unsafe.Pointer(raw)), uintptr(len(sql)+1),
		uintptr(unsafe.Pointer(&stmt)), uintptr(unsafe.Pointer(&tail)))
	offset := tail - uintptr(unsafe.Pointer(raw))
	runtime.KeepAlive(raw)
	if rc != 0 {
		return Result{}, d.failure(rc)
	}
	defer sqlite["finalize"].Call(stmt)
	if stmt == 0 || offset > uintptr(len(sql)) || skipComments(sql[offset:]) != "" {
		return Result{}, &Error{sqliteUsage, "expected one SQL statement"}
	}
	count, _, _ := sqlite["bind_parameter_count"].Call(stmt)
	if len(args) == 1 {
		if named, ok := args[0].(Named); ok {
			args = make([]any, count)
			for i := range args {
				p, _, _ := sqlite["bind_parameter_name"].Call(stmt, uintptr(i+1))
				name := cString(p)
				if len(name) < 2 || !strings.ContainsAny(name[:1], ":@$") {
					return Result{}, &Error{sqliteRange, "expected named parameters"}
				}
				value, exists := named[name[1:]]
				if !exists {
					return Result{}, &Error{sqliteRange, "missing named parameter"}
				}
				args[i] = value
			}
		}
	}
	if int(count) != len(args) {
		return Result{}, &Error{sqliteRange, fmt.Sprintf("expected %d parameters, got %d", count, len(args))}
	}
	for i, v := range args {
		if err := d.bind(stmt, uintptr(i+1), v); err != nil {
			return Result{}, err
		}
	}
	// First step can recompile a statement after a concurrent schema change.
	rc, _, _ = sqlite["step"].Call(stmt)
	if rc != sqliteRow && rc != sqliteDone {
		return Result{}, d.failure(rc)
	}
	width, _, _ := sqlite["column_count"].Call(stmt)
	res := Result{Columns: make([]string, width), Rows: [][]any{}, RowCount: -1}
	remaining := maxResult
	for i := range res.Columns {
		p, _, _ := sqlite["column_name"].Call(stmt, uintptr(i))
		if p == 0 {
			return Result{}, d.failure(sqliteNoMem)
		}
		res.Columns[i] = cString(p)
		remaining -= len(res.Columns[i])
		if remaining < 0 {
			return Result{}, &Error{sqliteBig, "SQLite result too large"}
		}
	}
	for rc == sqliteRow {
		remaining -= 24 + 32*int(width)
		if remaining < 0 || len(res.Rows) >= maxRows {
			return Result{}, &Error{sqliteBig, "SQLite result too large"}
		}
		row := make([]any, width)
		for i := range row {
			row[i], err = d.column(stmt, uintptr(i), &remaining)
			if err != nil {
				return Result{}, err
			}
		}
		if visit == nil {
			res.Rows = append(res.Rows, row)
		} else {
			if err = visit(row); err != nil {
				return Result{}, err
			}
			remaining = maxResult
		}
		rc, _, _ = sqlite["step"].Call(stmt)
	}
	if rc != sqliteDone {
		return Result{}, d.failure(rc)
	}
	if isDML(first) {
		n, _, _ := sqlite["changes"].Call(d.h)
		res.RowCount = int64(int32(n))
	}

	return res, nil
}
