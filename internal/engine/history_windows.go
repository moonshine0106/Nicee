package engine

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
	"unicode"
	"unicode/utf8"
	"unsafe"

	"nice.studio/mygo/internal/storedb"
)

var (
	historyID      = regexp.MustCompile(`^msn_[0-9a-f]{12}$`)
	historySecret  = regexp.MustCompile(`(?i)(?s:-----BEGIN.*)|\b(?:bearer|basic)\s+\S+|\b(?:sk-|gh[pousr]_|akia|aiza|xox[baprs]-|npm_|hf_)[a-z0-9_-]{5,}|eyJ[a-z0-9_-]{4,}\.[a-z0-9_-]{4,}(?:\.[a-z0-9_-]*)?|[a-z][a-z0-9+.-]*://[^\s/?#"'<>]+@|\b(?:[a-z0-9_-]+[_-])?(?:api[_-]?key|secret|token|password|passwd|pwd|authorization|credential|private[_-]?key|access[_-]?key|session[_-]?secret)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;&]+)`)
	historyInvalid = fail("LEGACY_HISTORY_INVALID", "旧版历史数据库无法安全读取或结构不一致。")
	historyActive  = fail("LEGACY_HISTORY_ACTIVE", "旧版数据库正在使用或已变化，请关闭旧版 Nice 后重试。")
	historyReads   = make(chan struct{}, 1)
)

func viewScrub(raw string) string { return historySecret.ReplaceAllString(raw, "[REDACTED]") }
func (s *Server) notes() (Obj, error) {
	row, err := s.one("SELECT notes_json FROM project_notes WHERE common_dir=?", strings.ToLower(filepath.Clean(s.common)))
	if err != nil {
		return nil, err
	}
	notes := decode(str(row["notes_json"]))
	if notes == nil {
		notes = Obj{}
	}
	return notes, nil
}
func (s *Server) projectNotes(p Obj) (Obj, error) {
	if raw, ok := p["notes"]; ok {
		fields := obj(raw)
		invalid := fail("INVALID_PROJECT_NOTES", "项目记录格式无效，每项最多 2000 字。")
		if fields == nil {
			return nil, invalid
		}
		notes := Obj{"preferences": "", "launch": "", "tests": "", "decisions": ""}
		for key, v := range fields {
			text, ok := v.(string)
			if !ok || notes[key] == nil || utf8.RuneCountInString(text) > 2000 {
				return nil, invalid
			}
			notes[key] = viewClip(viewScrub(strings.TrimSpace(text)), 2000)
		}
		if err := s.exec("INSERT OR REPLACE INTO project_notes(common_dir,notes_json) VALUES(?,?)", strings.ToLower(filepath.Clean(s.common)), jsonText(notes)); err != nil {
			return nil, err
		}
		return Obj{"notes": notes}, nil
	}
	notes, err := s.notes()
	return Obj{"notes": notes}, err
}

func (s *Server) legacyHistory(ctx context.Context) (Obj, error) {
	root := os.Getenv("LOCALAPPDATA")
	if root == "" {
		return Obj{"missions": []Obj{}, "has_more": false}, nil
	}
	if !filepath.IsAbs(root) || len(filepath.VolumeName(root)) != 2 || strings.Contains(root, "..") {
		return nil, historyInvalid
	}
	drive, _ := syscall.UTF16PtrFromString(filepath.VolumeName(root) + "\\")
	kind, _, _ := syscall.NewLazyDLL("kernel32.dll").NewProc("GetDriveTypeW").Call(uintptr(unsafe.Pointer(drive)))
	if kind != 3 {
		return nil, historyInvalid
	}
	repo, common := s.repo, s.common
	path := filepath.Join(root, "Nice", "missions", digest(common)[:24], "nice.db")
	select {
	case historyReads <- struct{}{}:
	default:
		return nil, historyActive
	}
	type result struct {
		data Obj
		err  error
	}
	done := make(chan result, 1)
	go func() {
		defer func() { <-historyReads }()
		data, err := readHistory(path, repo, common)
		done <- result{data, err}
	}()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(4 * time.Second):
		return nil, historyInvalid
	case result := <-done:
		return result.data, result.err
	}
}

func historySidecars(path string) error {
	for _, suffix := range []string{"-wal", "-shm", "-journal"} {
		if _, err := os.Lstat(path + suffix); !errors.Is(err, os.ErrNotExist) {
			return historyActive
		}
	}
	return nil
}

func readHistory(path, repo, common string) (Obj, error) {
	empty := Obj{"missions": []Obj{}, "has_more": false}
	if err := historySidecars(path); err != nil {
		return nil, err
	}
	for dir := filepath.Dir(path); dir != filepath.Dir(dir); dir = filepath.Dir(dir) {
		name, err := syscall.UTF16PtrFromString(dir)
		if err != nil {
			return nil, historyInvalid
		}
		attr, err := syscall.GetFileAttributes(name)
		if errors.Is(err, os.ErrNotExist) {
			return empty, nil
		}
		if err != nil || attr&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 || attr&syscall.FILE_ATTRIBUTE_DIRECTORY == 0 {
			return nil, historyInvalid
		}
	}
	before, err := os.Stat(filepath.Dir(path))
	if err != nil {
		return nil, historyInvalid
	}
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, historyInvalid
	}
	// Keep a read-only handle denying writes and renames for the entire immutable query.
	handle, err := syscall.CreateFile(name, syscall.GENERIC_READ, syscall.FILE_SHARE_READ, nil, syscall.OPEN_EXISTING, syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if errors.Is(err, os.ErrNotExist) {
		return empty, nil
	}
	if err != nil {
		return nil, historyActive
	}
	f := os.NewFile(uintptr(handle), path)
	defer f.Close()
	var meta syscall.ByHandleFileInformation
	if syscall.GetFileInformationByHandle(handle, &meta) != nil || meta.NumberOfLinks != 1 || meta.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
		return nil, historyInvalid
	}
	header := make([]byte, 100)
	if _, err = io.ReadFull(f, header); err != nil || !bytes.HasPrefix(header, []byte("SQLite format 3\x00")) {
		return nil, historyInvalid
	}
	size := uint64(binary.BigEndian.Uint16(header[16:]))
	if size == 1 {
		size = 65536
	}
	pages := uint64(binary.BigEndian.Uint32(header[28:]))
	if size < 512 || size&(size-1) != 0 || pages == 0 || pages*size != uint64(meta.FileSizeHigh)<<32|uint64(meta.FileSizeLow) || !bytes.Equal(header[24:28], header[92:96]) {
		return nil, historyInvalid
	}
	db, err := storedb.OpenReadOnly(path, 0, true)
	if err != nil {
		return nil, historyInvalid
	}
	defer db.Close()
	kind, err := db.Execute("PRAGMA main.table_list('missions')")
	if err != nil || len(kind.Rows) != 1 || kind.Rows[0][2] != "table" {
		return nil, historyInvalid
	}
	columns, err := db.Execute("PRAGMA main.table_xinfo('missions')")
	if err != nil {
		return nil, historyInvalid
	}
	required := map[string]bool{"mission_id": true, "status": true, "title": true, "created_at": true, "updated_at": true, "repo_root": true, "repo_common_dir": true}
	for _, row := range columns.Rows {
		if row[6] == int64(0) {
			delete(required, str(row[1]))
		}
	}
	if len(required) > 0 {
		return nil, historyInvalid
	}
	check, err := db.Execute("PRAGMA main.quick_check('missions')")
	if err != nil || len(check.Rows) != 1 || check.Rows[0][0] != "ok" {
		return nil, historyInvalid
	}
	rows, err := db.Execute(`SELECT mission_id,substr(title,1,1024),status,created_at,updated_at FROM main.missions
 WHERE repo_root COLLATE BINARY=? AND repo_common_dir COLLATE BINARY=? AND status<>'planner_scope'
 ORDER BY updated_at DESC,created_at DESC,mission_id DESC LIMIT 101`, repo, common)
	if err != nil {
		return nil, historyInvalid
	}
	after, err := os.Stat(filepath.Dir(path))
	if err != nil || !os.SameFile(before, after) || before.ModTime() != after.ModTime() || historySidecars(path) != nil {
		return nil, historyActive
	}
	out := []Obj{}
	for _, row := range rows.Rows[:min(100, len(rows.Rows))] {
		title, ok := row[1].(string)
		if !ok || !historyID.MatchString(str(row[0])) {
			return nil, historyInvalid
		}
		for _, v := range row[3:5] {
			if _, err = time.Parse(time.RFC3339Nano, str(v)); err != nil {
				return nil, historyInvalid
			}
		}
		title = strings.Map(func(r rune) rune {
			if unicode.In(r, unicode.Cc, unicode.Cf, unicode.Zl, unicode.Zp) {
				return ' '
			}
			return r
		}, viewScrub(title))
		status := str(row[2])
		switch status {
		case "queued", "running", "paused", "paused_for_human", "awaiting_approval", "awaiting_merge", "completed", "failed", "cancelled", "needs_manual_merge":
		default:
			status = "unknown"
		}
		out = append(out, Obj{"mission_id": row[0], "title": viewClip(strings.Join(strings.Fields(title), " "), 160), "status": status, "created_at": row[3], "updated_at": row[4]})
	}
	return Obj{"missions": out, "has_more": len(rows.Rows) > 100}, nil
}
