// Package engine hosts the desktop workflow protocol. One process owns one
// bound workspace. A running job pins its binding until its last callback exits.
package engine

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"nice.studio/mygo/internal/missiondb"
	"nice.studio/mygo/internal/providers"
	"nice.studio/mygo/internal/storedb"
)

type Obj = map[string]any

func str(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}
func num(v any) int {
	switch n := v.(type) {
	case bool:
		if n {
			return 1
		}
	case int:
		return n
	case int64:
		return int(n)
	case float64:
		if n == float64(int(n)) {
			return int(n)
		}
	}
	n, _ := strconv.Atoi(str(v))
	return n
}
func obj(v any) Obj { m, _ := v.(Obj); return m }
func arr(v any) []any {
	switch t := v.(type) {
	case []any:
		return t
	case []Obj:
		b := make([]any, len(t))
		for i := range t {
			b[i] = t[i]
		}
		return b
	case []string:
		b := make([]any, len(t))
		for i := range t {
			b[i] = t[i]
		}
		return b
	}
	return nil
}
func decode(s string) Obj   { var m Obj; _ = json.Unmarshal([]byte(s), &m); return m }
func jsonText(v any) string { b, _ := json.Marshal(v); return string(b) }
func id(prefix string) string {
	var b [6]byte
	rand.Read(b[:])
	return prefix + hex.EncodeToString(b[:])
}
func now() string            { return time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00") }
func digest(s string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(s))) }

type rpcError struct{ Code, Message string }

func (e *rpcError) Error() string { return e.Message }
func fail(code, msg string) error { return &rpcError{code, msg} }
func errorCode(err error) string {
	if err == nil {
		return ""
	}
	var e *rpcError
	if errors.As(err, &e) {
		return e.Code
	}
	return "WORKER_ERROR"
}

type Server struct {
	actionMu                                                               sync.Mutex
	repo, branch, common, handle, dbPath, stateDir, manifest, gitExe, home string
	mock                                                                   bool
	supervisorPID, workerPID                                               int
	supervisorTime, workerTime                                             int64
	db                                                                     *storedb.DB
	dbMu, gitMu, outMu, jobsMu, manifestMu, promptMu, webMu, statsMu       sync.Mutex
	pin                                                                    sync.RWMutex
	ctx                                                                    context.Context
	out                                                                    io.Writer
	running                                                                map[string]context.CancelFunc
	jobs                                                                   sync.WaitGroup
	retired                                                                int
	owners                                                                 map[string]missiondb.Entry
	prompts                                                                map[string]*prompt
	checks                                                                 map[string]chan Obj
	previews                                                               map[string]func()
	stats                                                                  map[string]int
	frozenConfig                                                           string
}

func (s *Server) count(name string) { s.statsMu.Lock(); s.stats[name]++; s.statsMu.Unlock() }
func (s *Server) runningHere() bool {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()
	return len(s.running) > 0 || s.retired > 0
}
func (s *Server) active(mid string) bool {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()
	return s.running[mid] != nil
}
func (s *Server) stop(mid string) bool {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()
	if f := s.running[mid]; f != nil {
		f()
		return true
	}
	return false
}
func (s *Server) start(mid string, run func(context.Context)) error {
	s.jobsMu.Lock()
	defer s.jobsMu.Unlock()
	if s.ctx.Err() != nil {
		return s.ctx.Err()
	}
	if _, ok := s.running[mid]; ok {
		return fail("MISSION_ALREADY_RUNNING", "任务已在执行。")
	}
	ctx, cancel := context.WithCancel(s.ctx)
	s.running[mid] = cancel
	s.jobs.Add(1)
	go func() {
		defer s.jobs.Done()
		defer func() {
			cancel()
			s.jobsMu.Lock()
			delete(s.running, mid)
			s.retired++
			s.jobsMu.Unlock()
			if s.ctx.Err() == nil {
				s.flowIdle(mid)
			}
			s.jobsMu.Lock()
			s.retired--
			s.jobsMu.Unlock()
		}()
		run(ctx)
	}()
	return nil
}
func (s *Server) register(mid string, generation int) error {
	if s.manifest == "" {
		return nil
	}
	s.manifestMu.Lock()
	defer s.manifestMu.Unlock()
	s.owners[s.dbPath+"\x00"+mid] = missiondb.Entry{Path: s.dbPath, ID: mid, Generation: int64(generation)}
	entries := make([]missiondb.Entry, 0, len(s.owners))
	for _, o := range s.owners {
		entries = append(entries, o)
	}
	temp := strings.TrimSuffix(s.manifest, ".json") + ".tmp"
	if err := os.WriteFile(temp, []byte(jsonText(Obj{"missions": entries})), 0600); err != nil {
		return err
	}
	return os.Rename(temp, s.manifest)
}

func (s *Server) rows(q string, args ...any) ([]Obj, error) {
	s.dbMu.Lock()
	defer s.dbMu.Unlock()
	result, err := s.db.Execute(q, args...)
	if err != nil {
		return nil, err
	}
	rows := make([]Obj, 0, len(result.Rows))
	for _, values := range result.Rows {
		row := Obj{}
		for j, c := range result.Columns {
			row[c] = values[j]
		}
		rows = append(rows, row)
	}
	return rows, nil
}
func (s *Server) one(q string, args ...any) (Obj, error) {
	rows, err := s.rows(q, args...)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	return rows[0], nil
}
func (s *Server) exec(q string, args ...any) error {
	s.dbMu.Lock()
	defer s.dbMu.Unlock()
	_, e := s.db.Execute(q, args...)
	return e
}
func (s *Server) tx(fn func(*storedb.DB) error) error {
	s.dbMu.Lock()
	defer s.dbMu.Unlock()
	db := s.db
	if _, err := db.Execute("BEGIN IMMEDIATE"); err != nil {
		return err
	}
	defer func() {
		if db.InTransaction() {
			db.Execute("ROLLBACK")
		}
	}()
	if err := fn(db); err != nil {
		return err
	}
	_, err := db.Execute("COMMIT")
	return err
}
func (s *Server) send(frame Obj) {
	data, e := json.Marshal(frame)
	if e != nil || len(data) >= (1<<20)-1 {
		if frame["id"] == nil {
			return
		}
		data, _ = json.Marshal(Obj{"id": frame["id"], "ok": false, "error": Obj{"code": "FRAME_TOO_LARGE", "message": "结果超过传输上限，请分页查看。"}})
	}
	s.outMu.Lock()
	defer s.outMu.Unlock()
	s.out.Write(append(data, '\n'))
}
func (s *Server) emit(event string, p Obj) { s.send(Obj{"event": event, "payload": p}) }
func (s *Server) notify(mid string) {
	if d, e := s.detail(mid); e == nil {
		s.emit("mission_state_changed", Obj{"detail": d})
		if a := obj(d["pending_approval"]); a != nil {
			s.emit("approval_requested", Obj{"approval": a})
		}
	}
}
func (s *Server) dispatch(ctx context.Context, method string, p Obj) (Obj, error) {
	switch method {
	case "ping":
		s.statsMu.Lock()
		defer s.statsMu.Unlock()
		stats := Obj{}
		for k, n := range s.stats {
			stats[k] = n
		}
		return Obj{"protocol_version": 2, "pong": true, "pid": s.workerPID, "runtime": "go", "engine": stats, "go_decisions": stats}, nil
	case "bind_workspace":
		if !s.pin.TryLock() {
			return nil, fail("WORKSPACE_BUSY", "项目仍在使用，请稍后切换。")
		}
		defer s.pin.Unlock()
		if s.runningHere() {
			return nil, fail("WORKSPACE_BUSY", "请先停止当前项目中的任务。")
		}
		return s.bind(ctx, p)
	case "web_check_result", "close_web_preview":
		return s.webRPC(ctx, method, p)
	case "discover_models":
		return providers.Discover(ctx)
	}
	s.pin.RLock()
	defer s.pin.RUnlock()
	if s.db == nil {
		return nil, fail("WORKSPACE_REQUIRED", "请先打开项目。")
	}
	if h := str(p["workspace_handle"]); h != "" && h != s.handle {
		return nil, fail("WORKSPACE_MISMATCH", "工作区已切换。")
	}
	if r := str(p["repo_path"]); r != "" && !strings.EqualFold(filepath.Clean(r), s.repo) {
		return nil, fail("WORKSPACE_MISMATCH", "任务不属于当前工作区。")
	}
	if mid := str(p["mission_id"]); mid != "" {
		row, e := s.one("SELECT repo_root FROM missions WHERE mission_id=?", mid)
		if e != nil {
			return nil, e
		}
		if row == nil || !strings.EqualFold(str(row["repo_root"]), s.repo) {
			return nil, fail("MISSION_NOT_FOUND", "当前项目中没有此任务。")
		}
	}
	switch method {
	case "list_missions", "get_mission_detail", "get_mission", "get_workflow_node_output", "get_model_speech", "project_bill", "version_file_changes", "legacy_history", "project_notes", "preview_iteration", "get_project_policy", "sign_project_policy", "revoke_project_policy":
		return s.view(ctx, method, p)
	case "web_screenshot", "open_web_preview":
		return s.webRPC(ctx, method, p)
	case "resolve_approval":
		return s.resolve(p)
	case "confirm_workflow_candidate_merge", "configure_workflow_gates", "run_workflow_candidate_gates", "run_workflow_candidate_review", "get_workflow_candidate_diff", "authorize_workflow_candidate_protected_paths", "rebase_workflow_candidate":
		return s.candidateRPC(ctx, method, p)
	default:
		return s.flow(ctx, method, p)
	}
}

func (s *Server) reply(ctx context.Context, req Obj) {
	n := req["id"]
	result, err := s.dispatch(ctx, str(req["method"]), obj(req["params"]))
	if err != nil {
		s.send(Obj{"id": n, "ok": false, "error": Obj{"code": errorCode(err), "message": err.Error()}})
		return
	}
	s.send(Obj{"id": n, "ok": true, "result": result})
}

func Serve(root, manifest string, parent int, started int64, mock bool, in io.Reader, out io.Writer) error {
	if !filepath.IsAbs(root) || parent <= 0 || started <= 0 || !filepath.IsAbs(manifest) {
		return errors.New("invalid supervisor arguments")
	}
	h, err := syscall.GetCurrentProcess()
	if err != nil {
		return err
	}
	var created, exit, kernel, user syscall.Filetime
	if err := syscall.GetProcessTimes(h, &created, &exit, &kernel, &user); err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s := &Server{ctx: ctx, out: out, stateDir: root, manifest: manifest, mock: mock, supervisorPID: parent, supervisorTime: started, workerPID: os.Getpid(),
		workerTime: int64(created.HighDateTime)<<32 | int64(created.LowDateTime), running: map[string]context.CancelFunc{}, owners: map[string]missiondb.Entry{},
		prompts: map[string]*prompt{}, checks: map[string]chan Obj{}, previews: map[string]func(){}, stats: map[string]int{}}
	scan := bufio.NewScanner(in)
	scan.Buffer(make([]byte, 8192), 1<<20)
	var calls sync.WaitGroup
	slots := make(chan struct{}, 32)
	for scan.Scan() {
		var req Obj
		if json.Unmarshal(scan.Bytes(), &req) != nil || num(req["id"]) <= 0 {
			return errors.New("invalid request")
		}
		if req["method"] == "control_shutdown" {
			s.send(Obj{"id": req["id"], "ok": true, "result": Obj{}})
			break
		}
		select {
		case slots <- struct{}{}:
			calls.Add(1)
			go func() { defer calls.Done(); defer func() { <-slots }(); s.reply(ctx, req) }()
		default:
			s.send(Obj{"id": req["id"], "ok": false, "error": Obj{"code": "BUSY", "message": "请求过多，请稍后重试。"}})
		}
	}
	cancel()
	calls.Wait()
	s.jobs.Wait()
	for _, closePreview := range s.previews {
		closePreview()
	}
	if s.db != nil {
		s.db.Close()
	}
	return scan.Err()
}
