package engine

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"nice.studio/mygo/internal/storedb"
)

func viewFixture(t *testing.T) *Server {
	t.Helper()
	root := t.TempDir()
	s := &Server{repo: root, common: filepath.Join(root, ".git"), branch: "main", handle: "w_view", stateDir: filepath.Join(root, "state"), out: io.Discard, stats: map[string]int{}, ctx: context.Background(), mock: true}
	s.dbPath = filepath.Join(s.stateDir, digest(s.common)[:24], "nice.db")
	db, err := openProject(s.dbPath)
	if err != nil {
		t.Fatal(err)
	}
	s.db = db
	t.Cleanup(func() { db.Close() })
	ts := now()
	if err = s.exec(`INSERT INTO missions(mission_id,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,created_at,updated_at)
 VALUES('msn_abcdef123456','goal',?,?,'main','abc','completed','{}',?,?)`, s.repo, s.common, ts, ts); err != nil {
		t.Fatal(err)
	}
	snap := jsonText(Obj{"workflow": Obj{"delivery_mode": "confirm", "nodes": []any{}}, "inputs": Obj{"reader": "n"}, "gate_source": "manual", "parent_mission_id": "parent", "wish_text": "继续"})
	if err = s.exec("INSERT INTO workflow_runs(mission_id,snapshot_json,snapshot_sha256,status,created_at,updated_at) VALUES('msn_abcdef123456',?,?,'completed',?,?)", snap, digest(snap), ts, ts); err != nil {
		t.Fatal(err)
	}
	return s
}
func TestViewReadLifecycle(t *testing.T) {
	s := viewFixture(t)
	ctx := context.Background()
	mid := "msn_abcdef123456"
	for _, query := range []string{
		`INSERT INTO workflow_node_runs(id,mission_id,node_id,kind,title,status,provider,native_model,reasoning_level,output_text,output_json)
 VALUES('x','msn_abcdef123456','n','plan','计划','completed','mock','offline','high','中文😀xyz','{"attachment_summary":"附件"}')`,
		`INSERT INTO mission_events(mission_id,step_id,kind,payload_json,ts) VALUES('msn_abcdef123456','n','stream_delta','{"text":"hello"}','')`,
		`INSERT INTO workflow_candidates(candidate_id,mission_id,node_id,branch_name,worktree_path,target_base_commit_sha,worktree_start_commit_sha,candidate_head_sha,diff_sha256,status,created_at,updated_at)
 VALUES('c','msn_abcdef123456','n','nice/a','tree','abc','abc','def','diff','merged','','')`,
		`INSERT INTO node_telemetry(id,mission_id,owner_generation,scope_kind,usage_observation,provider,total_tokens,created_at)
 VALUES('a','msn_abcdef123456',1,'node','observed','mock',77,''),('b','msn_abcdef123456',1,'node','unknown','mock',NULL,'')`,
	} {
		if err := s.exec(query); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.exec("INSERT INTO workflow_web_checks VALUES('c','def',?,?)", digest("[]"), jsonText(Obj{"status": "passed", "screenshot": true, "image": "private"})); err != nil {
		t.Fatal(err)
	}
	list, err := s.view(ctx, "list_missions", Obj{})
	if err != nil {
		t.Fatal(err)
	}
	summary := obj(arr(list["missions"])[0])
	if summary["parent_mission_id"] != "parent" || summary["goal"] != "继续" || summary["mission_handle"] != mid {
		t.Fatal(summary)
	}
	d, err := s.detail(mid)
	if err != nil {
		t.Fatal(err)
	}
	if summary["view_seq"] != "1" || obj(d["summary"])["view_seq"] != "2" {
		t.Fatal("list and detail must share the session read order")
	}
	wf := obj(d["workflow_run"])
	web := obj(obj(arr(wf["candidates"])[0])["web"])
	if web["status"] != "passed" || web["image"] != nil || web["screenshot"] != true || obj(wf["inputs"])["summary"] != "附件" {
		t.Fatal(wf)
	}
	if obj(d["telemetry_summary"])["observation"] != "partial" {
		t.Fatal(d["telemetry_summary"])
	}
	part, err := s.view(ctx, "get_workflow_node_output", Obj{"mission_id": mid, "node_id": "n", "offset": 1, "limit": 2})
	if err != nil || part["output_text"] != "文😀" || part["next_offset"] != 3 {
		t.Fatal(part, err)
	}
	speech, err := s.view(ctx, "get_model_speech", Obj{"mission_id": mid, "workspace_handle": s.handle, "owner_generation": 1})
	if err != nil || speech["cursor"] != "1" || obj(arr(speech["chunks"])[0])["text"] != "hello" {
		t.Fatal(speech, err)
	}
	bill, err := s.view(ctx, "project_bill", Obj{"mission_id": mid})
	if err != nil || num(obj(bill["current"])["calls"]) != 2 || num(obj(bill["project"])["measured_tokens"]) != 77 {
		t.Fatal(bill, err)
	}
}
func TestViewQueuedAndBounded(t *testing.T) {
	s := viewFixture(t)
	if err := s.exec("UPDATE workflow_runs SET status='queued', snapshot_json=json_set(snapshot_json,'$.after','missing')"); err != nil {
		t.Fatal(err)
	}
	result, err := s.detail("msn_abcdef123456")
	if err != nil {
		t.Fatal(err)
	}
	workflow := obj(result["workflow_run"])
	if obj(decode(jsonText(workflow))["dependency"])["status"] != "missing" {
		t.Fatal(workflow)
	}
	node := Obj{"output_text": strings.Repeat("大", 390000), "output_char_count": 390000}
	workflow["nodes"] = []Obj{node}
	result["pending_approval"] = Obj{"approval_id": "approval"}
	viewFit(result)
	if len(jsonText(result)) >= 1<<20 || node["output_truncated"] != true || obj(result["pending_approval"])["approval_id"] != "approval" {
		t.Fatal("frame budget lost approval")
	}
}
func TestViewPolicyAndNotes(t *testing.T) {
	s := viewFixture(t)
	if _, err := s.projectNotes(Obj{"notes": Obj{"launch": "token=hidden"}}); err != nil {
		t.Fatal(err)
	}
	notes, err := s.notes()
	if err != nil || strings.Contains(str(notes["launch"]), "hidden") {
		t.Fatal(notes, err)
	}
	terms := Obj{"target_branch": "main", "allowed_write_globs": []string{"src/**"}, "gate_commands": []any{[]string{"nice:check-web"}}, "expires_at": "2099-01-01T00:00:00Z"}
	row, err := s.policyTerms(terms)
	if err != nil {
		t.Fatal(err)
	}
	if err = s.savePolicy(row); err != nil {
		t.Fatal(err)
	}
	active, err := s.activePolicy()
	if err != nil || active["policy_id"] != row["policy_id"] {
		t.Fatal(active, err)
	}
	snap := Obj{"project_policy_id": row["policy_id"], "project_policy_version_sha256": row["policy_version_sha256"]}
	if err = s.exec("UPDATE workflow_runs SET snapshot_json=?,snapshot_sha256=?,gate_commands_json=?,gate_commands_sha256=?", jsonText(snap), digest(jsonText(snap)), row["frozen_gate_commands_json"], row["frozen_gate_commands_sha256"]); err != nil {
		t.Fatal(err)
	}
	if err = s.verifyPolicy("msn_abcdef123456"); err != nil {
		t.Fatal(err)
	}
	if err := s.checkScope("msn_abcdef123456", []string{"src/main.go"}); err != nil {
		t.Fatal("verified policy lost write scope", err)
	}
	if err := s.checkScope("msn_abcdef123456", []string{"outside.txt"}); errorCode(err) != "POLICY_PATH_OUT_OF_SCOPE" {
		t.Fatal("unexpected scope", err)
	}
	out, err := s.projectPolicy(context.Background(), "revoke_project_policy", Obj{"policy_id": row["policy_id"]})
	if err != nil || out["revoked"] != true || s.verifyPolicy("msn_abcdef123456") == nil {
		t.Fatal(out, err)
	}
	terms["allowed_write_globs"] = []string{"../assets/**"}
	if _, err = s.policyTerms(terms); err == nil {
		t.Fatal("unsafe glob accepted")
	}
}
func TestViewDetachedHistory(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "nice.db")
	db, err := storedb.Open(file, 1000)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Execute("CREATE TABLE missions(mission_id,title,status,created_at,updated_at,repo_root,repo_common_dir)"); err != nil {
		t.Fatal(err)
	}
	if _, err = db.Execute("INSERT INTO missions VALUES('msn_123456789abc','token=secret','completed',?,?,'repo','common')", now(), now()); err != nil {
		t.Fatal(err)
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	result, err := readHistory(file, "repo", "common")
	if err != nil || len(arr(result["missions"])) != 1 || strings.Contains(jsonText(result), "secret") {
		t.Fatal(result, err)
	}
	if err = os.WriteFile(file+"-wal", nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = readHistory(file, "repo", "common"); err != historyActive {
		t.Fatal("live database was opened", err)
	}
}
