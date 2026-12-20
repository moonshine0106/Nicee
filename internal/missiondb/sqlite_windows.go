// Package missiondb provides narrow, parameterized access to Nice's existing
// databases. Windows supplies SQLite. No C toolchain or third-party driver is needed.
package missiondb

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

var (
	dll         = syscall.NewLazyDLL(filepath.Join(os.Getenv("SystemRoot"), "System32", "winsqlite3.dll"))
	openDB      = dll.NewProc("sqlite3_open_v2")
	closeDB     = dll.NewProc("sqlite3_close_v2")
	busy        = dll.NewProc("sqlite3_busy_timeout")
	prepare     = dll.NewProc("sqlite3_prepare_v2")
	step        = dll.NewProc("sqlite3_step")
	finish      = dll.NewProc("sqlite3_finalize")
	paramText   = dll.NewProc("sqlite3_bind_text")
	paramInt    = dll.NewProc("sqlite3_bind_int64")
	columnInt   = dll.NewProc("sqlite3_column_int64")
	columnText  = dll.NewProc("sqlite3_column_text")
	columnBytes = dll.NewProc("sqlite3_column_bytes")
	columnType  = dll.NewProc("sqlite3_column_type")
	copyBytes   = syscall.NewLazyDLL("kernel32.dll").NewProc("RtlMoveMemory")
)

type database struct{ h uintptr }
type row uintptr

func sqliteError(op string, code uintptr) error {
	return fmt.Errorf("mission database %s: SQLite %d", op, int32(code))
}

// Never create a database during recovery. Only per-project state directories
// created by the worker can be opened. Refuse aliases, junctions and sidecars
// that point outside that directory.
func checkedPath(stateRoot, path string) (string, error) {
	if !filepath.IsAbs(stateRoot) || !filepath.IsAbs(path) || strings.HasPrefix(path, "\\\\") ||
		filepath.Clean(path) != path || filepath.Base(path) != "nice.db" {
		return "", errors.New("invalid mission database path")
	}
	dir := filepath.Dir(path)
	token := filepath.Base(dir)
	if len(token) != 24 || strings.Trim(token, "0123456789abcdef") != "" || !strings.EqualFold(filepath.Dir(dir), filepath.Clean(stateRoot)) {
		return "", errors.New("database outside project state")
	}
	for _, p := range []string{stateRoot, dir, path, path + "-wal", path + "-shm", path + "-journal"} {
		file, err := os.Lstat(p)
		if err != nil {
			if strings.HasPrefix(p, path+"-") && os.IsNotExist(err) {
				continue
			}
			return "", err
		}
		attr, ok := file.Sys().(*syscall.Win32FileAttributeData)
		if !ok || attr.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 ||
			(p == dir || p == stateRoot) != file.IsDir() || (!file.IsDir() && !file.Mode().IsRegular()) {
			return "", errors.New("unexpected project state entry")
		}
		if !file.IsDir() {
			// A hard link has no reparse attribute. Do not let a second name
			// redirect updates or journaling to an unrelated file.
			name, err := syscall.UTF16PtrFromString(p)
			if err != nil {
				return "", err
			}
			const share = syscall.FILE_SHARE_READ | syscall.FILE_SHARE_WRITE | syscall.FILE_SHARE_DELETE
			h, err := syscall.CreateFile(name, 0, share, nil, syscall.OPEN_EXISTING,
				syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
			if err != nil {
				if p != path && os.IsNotExist(err) {
					continue
				}
				return "", err
			}
			var info syscall.ByHandleFileInformation
			err = syscall.GetFileInformationByHandle(h, &info)
			syscall.CloseHandle(h)
			if err != nil {
				return "", err
			}
			if info.NumberOfLinks != 1 || info.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
				return "", errors.New("linked project state entry")
			}
		}
	}
	return path, nil
}

func open(stateRoot, path string, writable bool, waitMS int) (*database, error) {
	path, err := checkedPath(stateRoot, path)
	if err != nil {
		return nil, err
	}
	for _, p := range []*syscall.LazyProc{openDB, closeDB, busy, prepare, step, finish, paramText, paramInt, columnInt, columnText, columnBytes, columnType, copyBytes} {
		if err = p.Find(); err != nil {
			return nil, err
		}
	}
	raw, err := syscall.BytePtrFromString(path)
	if err != nil {
		return nil, err
	}
	db := new(database)
	flags := uintptr(1) // SQLITE_OPEN_READONLY
	if writable {
		flags = 2
	} // SQLITE_OPEN_READWRITE without CREATE
	rc, _, _ := openDB.Call(uintptr(unsafe.Pointer(raw)), uintptr(unsafe.Pointer(&db.h)), flags, 0)
	if rc != 0 {
		db.close()
		return nil, sqliteError("open", rc)
	}
	if rc, _, _ = busy.Call(db.h, uintptr(waitMS)); rc != 0 {
		db.close()
		return nil, sqliteError("timeout", rc)
	}
	for _, q := range []string{"PRAGMA trusted_schema=OFF", "PRAGMA temp_store=MEMORY"} {
		if err := db.query(q, nil); err != nil {
			db.close()
			return nil, err
		}
	}
	return db, nil
}

func (d *database) close() {
	if d.h != 0 {
		closeDB.Call(d.h)
		d.h = 0
	}
}

// query accepts only fixed application SQL. All paths, IDs and timestamps are bound.
func (d *database) query(sql string, visit func(row) error, args ...any) error {
	text, err := syscall.BytePtrFromString(sql)
	if err != nil {
		return err
	}
	var stmt uintptr
	rc, _, _ := prepare.Call(d.h, uintptr(unsafe.Pointer(text)), uintptr(len(sql)), uintptr(unsafe.Pointer(&stmt)), 0)
	if rc != 0 {
		return sqliteError("prepare", rc)
	}
	defer finish.Call(stmt)
	for i, v := range args {
		switch a := v.(type) {
		case int64:
			rc, _, _ = paramInt.Call(stmt, uintptr(i+1), uintptr(a))
		case string:
			b, err := syscall.BytePtrFromString(a)
			if err != nil {
				return err
			}
			rc, _, _ = paramText.Call(stmt, uintptr(i+1), uintptr(unsafe.Pointer(b)), uintptr(len(a)), ^uintptr(0))
			runtime.KeepAlive(b)
		default:
			return errors.New("unsupported database parameter")
		}
		if rc != 0 {
			return sqliteError("bind", rc)
		}
	}
	for {
		rc, _, _ = step.Call(stmt)
		switch rc {
		case 101:
			return nil // SQLITE_DONE
		case 100: // SQLITE_ROW
			if visit != nil {
				if err := visit(row(stmt)); err != nil {
					return err
				}
			}
		default:
			return sqliteError("step", rc)
		}
	}
}

func (r row) integer(col int) int64 {
	n, _, _ := columnInt.Call(uintptr(r), uintptr(col))
	return int64(n)
}
func (r row) isNull(col int) bool {
	n, _, _ := columnType.Call(uintptr(r), uintptr(col))
	return n == 5
}
func (r row) text(col int) string {
	p, _, _ := columnText.Call(uintptr(r), uintptr(col))
	n, _, _ := columnBytes.Call(uintptr(r), uintptr(col))
	if p == 0 || n == 0 || n > 1<<20 {
		return ""
	}
	buf := make([]byte, int(n))
	copyBytes.Call(uintptr(unsafe.Pointer(&buf[0])), p, n)
	return string(buf)
}
