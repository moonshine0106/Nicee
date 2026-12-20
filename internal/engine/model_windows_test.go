package engine

import (
	"context"
	"encoding/base64"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"

	"nice.studio/mygo/internal/providers"
)

// Use real local Git worktrees and SQLite. No provider subprocess is launched.
func modelFixture(t *testing.T) *modelTurn {
	t.Helper()
	ctx := t.Context()
	repo := t.TempDir()
	// Windows Git marks loose objects read-only. Restore write access only
	// in this temporary repository before testing.TempDir removes it.
	t.Cleanup(func() {
		_ = filepath.WalkDir(filepath.Join(repo, ".git", "objects"), func(path string, d os.DirEntry, err error) error {
			if err == nil && d.Type().IsRegular() {
				return os.Chmod(path, 0600)
			}
			return nil
		})
	})
	s := &Server{stateDir: t.TempDir(), ctx: ctx, out: io.Discard, stats: map[string]int{}, prompts: map[string]*prompt{}}
	bound, e := s.bind(ctx, Obj{"repo_path": repo, "workspace_handle": "h", "create_project": true})
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { s.db.Close() })
	x := &modelTurn{s: s, mid: "m", nid: "node", gen: 1, model: Obj{"provider": "deepseek_harness", "native_model": providers.OpenKodo, "reasoning_level": "high"}}
	ts := now()
	e = s.exec(`INSERT INTO missions(mission_id,title,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,created_at,updated_at)
 VALUES('m','task','test',?,?,?,?,'running','{}',?,?)`, repo, s.common, s.branch, bound["head_sha"], ts, ts)
	if e != nil {
		t.Fatal(e)
	}
	raw := jsonText(Obj{"goal": "test", "workflow": Obj{}, "mock_mode": false, "base_commit_sha": bound["head_sha"], "target_branch": s.branch})
	if e = s.exec("INSERT INTO workflow_runs(mission_id,snapshot_json,snapshot_sha256,status,created_at,updated_at) VALUES('m',?,?,'running',?,?)", raw, digest(raw), ts, ts); e != nil {
		t.Fatal(e)
	}
	if e = s.exec(`INSERT INTO workflow_node_runs(id,mission_id,node_id,kind,title,status,provider,native_model,reasoning_level)
 VALUES('n','m','node','execute','write','running',?,?,'high')`, x.model["provider"], x.model["native_model"]); e != nil {
		t.Fatal(e)
	}
	x.dir, _, e = s.nodeDir(ctx, "m", "node", 1, true, "")
	if e != nil {
		t.Fatal(e)
	}
	x.forbidden = []string{s.common, s.dbPath, filepath.Join(x.dir, ".git")}
	if e = x.verify(ctx); e != nil {
		t.Fatal(e)
	}
	return x
}

func TestModelWorktreeBoundary(t *testing.T) {
	x := modelFixture(t)
	ctx := t.Context()
	x.dir = x.s.repo
	if x.verify(ctx) == nil {
		t.Fatal("primary checkout")
	}
	dir, cleanup, e := x.s.nodeDir(ctx, x.mid, x.nid, 1, false, "")
	if e != nil {
		t.Fatal(e)
	}
	defer cleanup()
	x.dir = dir
	x.readOnly = true
	if e = x.verify(ctx); e != nil {
		t.Fatal(e)
	}
	if e = x.s.exec("UPDATE missions SET owner_generation=2 WHERE mission_id='m'"); e != nil {
		t.Fatal(e)
	}
	if x.verify(ctx) == nil {
		t.Fatal("stale generation")
	}
}
func TestModelImageManifest(t *testing.T) {
	x := modelFixture(t)
	data := []byte("\x89PNG\r\n\x1a\n1234")
	meta := Obj{"name": "图.png", "mime": "image/png", "sha256": digest(string(data))}
	x.snapshot["inputs"] = Obj{"reader": x.nid, "visual": true, "files": []Obj{meta}}
	doc := decode(jsonText(meta))
	doc["data"] = base64.StdEncoding.EncodeToString(data)
	if e := x.s.exec("INSERT INTO workflow_inputs(mission_id,files_json) VALUES('m',?)", jsonText([]Obj{doc})); e != nil {
		t.Fatal(e)
	}
	if b, e := x.images(); e != nil || len(b) != 1 {
		t.Fatal(e)
	}
	meta["sha256"] = "changed"
	if _, e := x.images(); e == nil {
		t.Fatal("image digest")
	}
}
func TestModelApprovalLifecycle(t *testing.T) {
	x := modelFixture(t)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	facts := func(path string) Obj {
		return Obj{"native_method": "session/request_permission", "category": "file_change", "summary": "修改 " + path,
			"provider": x.model["provider"], "native_model": x.model["native_model"], "cwd": x.dir, "command": "",
			"target_paths": []string{path}, "project_file_paths": []string{path}, "granted_scope": []string{}}
	}
	if !x.authorize(ctx, facts("src/app.go")) {
		t.Fatal("local file denied")
	}
	if x.authorize(ctx, facts(".git/config")) {
		t.Fatal("Git metadata")
	}
	done := make(chan bool, 1)
	go func() { done <- x.authorize(ctx, facts("src/security/main.go")) }()
	var pending Obj
	for pending == nil {
		select {
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		case <-done:
			t.Fatal("protected path resolved without confirmation")
		case <-time.After(20 * time.Millisecond):
			pending = x.s.pending("m")
		}
	}
	reply := Obj{"approval_id": pending["approval_id"], "mission_id": x.mid, "operation_summary_sha256": pending["operation_summary_sha256"], "owner_generation": 1, "decision": "approve"}
	for _, invalid := range []any{1.5, true, "1"} {
		reply["owner_generation"] = invalid
		if _, err := x.s.resolve(reply); errorCode(err) != "INVALID_PARAMS" {
			t.Fatal("invalid generation", invalid, err)
		}
	}
	reply["owner_generation"] = 2
	if _, err := x.s.resolve(reply); errorCode(err) != "STALE_MISSION_GENERATION" {
		t.Fatal("stale generation", err)
	}
	reply["owner_generation"] = float64(1)
	if _, err := x.s.resolve(reply); errorCode(err) != "NATIVE_AUTH_REQUIRED" {
		t.Fatal("missing native confirmation", err)
	}
	reply["human_confirmed_native_dialog"] = true
	if _, err := x.s.resolve(reply); err != nil {
		t.Fatal(err)
	}
	if _, err := x.s.resolve(reply); err == nil {
		t.Fatal("duplicate reply")
	}
	if !<-done {
		t.Fatal("approval refused")
	}
	row, e := x.s.one("SELECT COUNT(*) AS n FROM approvals WHERE mission_id='m' AND dispatch_state='reply_dispatched'")
	if e != nil || num(row["n"]) != 2 {
		t.Fatal(row, e)
	}
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	if _, _, err := x.s.runModel(ctx, x.mid, x.nid, 1, x.model, x.dir, "do not send", false, nil); errorCode(err) != "LIVE_MODELS_DISABLED" {
		t.Fatal(err)
	}
	if _, err := os.Stat(x.dir); err != nil {
		t.Fatal(err)
	}
}
