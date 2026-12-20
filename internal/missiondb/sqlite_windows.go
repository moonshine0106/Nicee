// Package missiondb provides narrow, parameterized access to Nice's existing
// databases. Windows supplies SQLite. No C toolchain or third-party driver is needed.
package missiondb

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"nice.studio/mygo/internal/storedb"
)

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

func open(stateRoot, path string, writable bool, waitMS int) (*storedb.DB, error) {
	if _, err := checkedPath(stateRoot, path); err != nil {
		return nil, err
	}
	var db *storedb.DB
	var err error
	if writable {
		db, err = storedb.OpenExisting(path, waitMS)
	} else {
		db, err = storedb.OpenReadOnly(path, waitMS, false)
	}
	if err != nil {
		return nil, err
	}
	if writable {
		_, err = db.Execute("PRAGMA trusted_schema=OFF")
	}
	if err == nil {
		_, err = db.Execute("PRAGMA temp_store=MEMORY")
	}
	if err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}
