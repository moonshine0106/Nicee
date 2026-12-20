package storedb

import (
	"os"
	"path/filepath"
	"unsafe"
)

// Backup copies the committed main database, including WAL frames, into a
// fresh temporary file. The caller publishes it only after this returns nil.
func (d *DB) Backup(path string) (err error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.h == 0 {
		return &Error{sqliteUsage, "database is closed"}
	}
	if d.inTransaction() {
		return &Error{sqliteBusy, "cannot back up during a transaction"}
	}
	if !filepath.IsAbs(path) {
		return &Error{sqliteOpen, "expected an absolute backup path"}
	}
	for _, suffix := range []string{"-wal", "-shm", "-journal"} {
		if _, statErr := os.Lstat(path + suffix); !os.IsNotExist(statErr) {
			return &Error{sqliteOpen, "unsafe backup sidecar"}
		}
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0600)
	if err != nil {
		return &Error{sqliteOpen, err.Error()}
	}
	defer func() {
		if err != nil {
			os.Remove(path)
		}
	}()
	if err = f.Close(); err != nil {
		return &Error{sqliteOpen, err.Error()}
	}
	dst, err := open(path, 0, 2, maxValue) // READWRITE, already created above
	if err != nil {
		return err
	}
	defer func() {
		if closeErr := dst.Close(); err == nil {
			err = closeErr
		}
	}()
	main := [...]byte{'m', 'a', 'i', 'n', 0}
	b, _, _ := sqlite["backup_init"].Call(dst.h, uintptr(unsafe.Pointer(&main[0])), d.h, uintptr(unsafe.Pointer(&main[0])))
	if b == 0 {
		code, _, _ := sqlite["errcode"].Call(dst.h)
		return dst.failure(code)
	}
	step, _, _ := sqlite["backup_step"].Call(b, ^uintptr(0)) // all pages
	rc, _, _ := sqlite["backup_finish"].Call(b)
	if rc != 0 {
		return dst.failure(rc)
	}
	if step != sqliteDone {
		return dst.failure(step)
	}
	return nil
}
