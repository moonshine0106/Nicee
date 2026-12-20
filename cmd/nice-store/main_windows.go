// Command nice-store owns one SQLite connection for the lifetime of one
// private worker pipe. No TCP listener, inherited credentials, or renderer RPC.
package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"nice.studio/mygo/internal/approvaldb"
	"nice.studio/mygo/internal/nodestate"
	"nice.studio/mygo/internal/records"
	"nice.studio/mygo/internal/storedb"
	"nice.studio/mygo/internal/taskstate"
)

const maxFrame = 96 << 20

type request struct {
	ID      uint64          `json:"id"`
	Op      string          `json:"op"`
	Payload json.RawMessage `json:"payload"`
	Trace   bool            `json:"trace"`
}
type reply struct {
	ID      uint64   `json:"id"`
	Tx      bool     `json:"transaction"`
	Result  any      `json:"result,omitempty"`
	Code    int      `json:"code,omitempty"`
	Message string   `json:"message,omitempty"`
	Trace   []string `json:"trace,omitempty"`
}
type session struct {
	db       *storedb.DB
	path     string
	readOnly bool
	counts   map[string]uint64
}

func checkedPath(path string, readOnly bool) error {
	if !filepath.IsAbs(path) || filepath.Clean(path) != path || strings.HasPrefix(path, `\\`) || strings.Contains(path[2:], ":") {
		return errors.New("invalid database path")
	}
	dir := filepath.Dir(path)
	canonical, err := filepath.EvalSymlinks(dir)
	if err != nil || !strings.EqualFold(dir, canonical) {
		return errors.New("invalid state directory")
	}
	for _, suffix := range []string{"", "-wal", "-shm", "-journal"} {
		p := path + suffix
		f, err := os.Lstat(p)
		if os.IsNotExist(err) && (suffix != "" || !readOnly) {
			continue
		}
		if err != nil || !f.Mode().IsRegular() {
			return errors.New("invalid state file")
		}
		name, err := syscall.UTF16PtrFromString(p)
		if err != nil {
			return err
		}
		h, err := syscall.CreateFile(name, 0, syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE|syscall.FILE_SHARE_DELETE, nil,
			syscall.OPEN_EXISTING, syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
		if err != nil {
			if suffix != "" && os.IsNotExist(err) {
				continue
			}
			return errors.New("state file unavailable")
		}
		var info syscall.ByHandleFileInformation
		err = syscall.GetFileInformationByHandle(h, &info)
		syscall.CloseHandle(h)
		if err != nil || info.NumberOfLinks != 1 || info.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
			return errors.New("linked database file")
		}
	}
	return nil
}

func (s *session) open(raw json.RawMessage) (any, error) {
	var p struct {
		Path string `json:"path"`
		Mode string `json:"mode"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, err
	}
	if err := checkedPath(p.Path, p.Mode != "rw"); err != nil {
		return nil, err
	}
	var db *storedb.DB
	var err error
	switch p.Mode {
	case "rw":
		db, err = storedb.Open(p.Path, 5000)
	case "ro":
		db, err = storedb.OpenReadOnly(p.Path, 2000, false)
	case "archive":
		db, err = storedb.OpenReadOnly(p.Path, 0, true)
	default:
		return nil, errors.New("unknown open mode")
	}
	if err != nil {
		return nil, err
	}
	s.db, s.path, s.readOnly = db, p.Path, p.Mode != "rw"
	s.counts = make(map[string]uint64)
	return map[string]int{"protocol": 1}, nil
}

func (s *session) execute(r request) (any, error) {
	if s.db == nil {
		if r.Op != "store.open" {
			return nil, errors.New("database not open")
		}
		return s.open(r.Payload)
	}
	if r.Op == "store.stats" {
		return s.counts, nil
	}
	if r.Op == "store.close" {
		err := s.db.Close()
		s.db = nil
		return true, err
	}
	if s.readOnly && r.Op != "store.execute" {
		return nil, errors.New("read-only state connection")
	}
	switch r.Op {
	case "store.execute":
		var p struct {
			SQL   string        `json:"sql"`
			Args  []any         `json:"args"`
			Named storedb.Named `json:"named"`
		}
		d := json.NewDecoder(bytes.NewReader(r.Payload))
		d.UseNumber()
		if err := d.Decode(&p); err != nil {
			return nil, err
		}
		if p.Named != nil {
			for key, arg := range p.Named {
				v, err := parameter(arg)
				if err != nil {
					return nil, err
				}
				p.Named[key] = v
			}
			return s.db.Execute(p.SQL, p.Named)
		}
		for i, arg := range p.Args {
			v, err := parameter(arg)
			if err != nil {
				return nil, err
			}
			p.Args[i] = v
		}
		return s.db.Execute(p.SQL, p.Args...)
	case "store.backup":
		var p struct {
			Path string `json:"path"`
		}
		if err := json.Unmarshal(r.Payload, &p); err != nil {
			return nil, err
		}
		if !strings.HasPrefix(p.Path, s.path+".v") || !strings.HasSuffix(p.Path, ".tmp") ||
			filepath.Dir(p.Path) != filepath.Dir(s.path) || strings.Contains(filepath.Base(p.Path), ":") || filepath.Clean(p.Path) != p.Path {
			return nil, errors.New("invalid backup location")
		}
		return true, s.db.Backup(p.Path)
	}
	family, _, _ := strings.Cut(r.Op, ".")
	switch family {
	case "approval":
		return approvaldb.Handle(s.db, r.Op, r.Payload)
	case "node":
		return nodestate.Handle(s.db, r.Op, r.Payload)
	case "task":
		return taskstate.Handle(s.db, r.Op, r.Payload)
	case "records":
		return records.Handle(s.db, r.Op, r.Payload)
	}
	return nil, errors.New("unknown store operation")
}

func parameter(arg any) (any, error) {
	if blob, ok := arg.(map[string]any); ok {
		value, ok := blob["$bytes"].(string)
		if !ok || len(blob) != 1 {
			return nil, errors.New("invalid parameter")
		}
		return base64.StdEncoding.DecodeString(value)
	}
	return arg, nil
}

// []byte must stay distinct from text, including empty blobs and embedded NULs.
func encodeBlobs(result any) {
	var rows [][]any
	switch v := result.(type) {
	case storedb.Result:
		rows = v.Rows
	case *storedb.Result:
		rows = v.Rows
	}
	for _, row := range rows {
		for i, v := range row {
			if b, ok := v.([]byte); ok {
				row[i] = map[string]string{"$bytes": base64.StdEncoding.EncodeToString(b)}
			}
		}
	}
}

func (s *session) process(r request) reply {
	resp := reply{ID: r.ID}
	if r.Trace && s.db != nil && r.Op != "store.close" {
		s.db.SetTrace(func(sql string) { resp.Trace = append(resp.Trace, sql) })
		defer s.db.SetTrace(nil)
	}
	result, err := s.execute(r)
	if s.db != nil {
		resp.Tx = s.db.InTransaction()
	}
	if err != nil {
		resp.Code, resp.Message = 1, err.Error()
		var dbErr *storedb.Error
		if errors.As(err, &dbErr) {
			resp.Code, resp.Message = dbErr.Code, dbErr.Message
		}
		return resp
	}
	if r.Op != "store.stats" && s.db != nil {
		s.counts[r.Op]++
	}
	encodeBlobs(result)
	resp.Result = result
	return resp
}

func serve(in io.Reader, out io.Writer) error {
	var s session
	defer func() {
		if s.db != nil {
			_ = s.db.Close()
		}
	}()
	scan := bufio.NewScanner(in)
	scan.Buffer(make([]byte, 32<<10), maxFrame)
	var last uint64
	for scan.Scan() {
		var r request
		if err := json.Unmarshal(scan.Bytes(), &r); err != nil || r.ID <= last || len(r.Op) > 80 || !bytes.HasPrefix(r.Payload, []byte("{")) {
			return errors.New("invalid store frame")
		}
		last = r.ID
		response := s.process(r)
		data, err := json.Marshal(response)
		if err != nil || len(data) >= maxFrame {
			return fmt.Errorf("cannot encode store response")
		}
		if _, err = out.Write(append(data, '\n')); err != nil {
			return err
		}
		if s.db == nil {
			return nil
		}
	}
	return scan.Err()
}

func main() {
	if len(os.Args) != 2 || os.Args[1] != "--stdio" || serve(os.Stdin, os.Stdout) != nil {
		os.Exit(1)
	}
}
