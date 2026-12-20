package engine

import (
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"nice.studio/mygo/internal/gitexec"
	"nice.studio/mygo/internal/gitmerge"
)

func flowFixture(t *testing.T, repo, state string, instance int64) *Server {
	t.Helper()
	// Git stores loose objects read-only. On Windows the harness must clear
	// that bit before TempDir removes this fixture.
	t.Cleanup(func() {
		_ = filepath.WalkDir(filepath.Join(repo, ".git", "objects"), func(path string, d os.DirEntry, err error) error {
			if err == nil && d.Type().IsRegular() {
				return os.Chmod(path, 0600)
			}
			return err
		})
	})
	ctx, cancel := context.WithCancel(t.Context())
	s := &Server{stateDir: state, ctx: ctx, out: io.Discard, stats: map[string]int{}, workerPID: os.Getpid(), supervisorPID: os.Getpid(), supervisorTime: instance, workerTime: instance,
		mock: true, running: map[string]context.CancelFunc{}, prompts: map[string]*prompt{}}
	if _, e := s.bind(ctx, Obj{"repo_path": repo, "workspace_handle": "h"}); e != nil {
		cancel()
		t.Fatal(e)
	}
	t.Cleanup(func() {
		cancel()
		s.jobs.Wait()
		if s.db != nil {
			s.db.Close()
		}
	})
	return s
}

func awaitFlow(t *testing.T, s *Server, mid, status string) Obj {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for s.runningHere() && time.Now().Before(deadline) {
		time.Sleep(30 * time.Millisecond)
	}
	d, e := s.detail(mid)
	if e != nil {
		t.Fatal(e)
	}
	if obj(d["summary"])["status"] != status {
		t.Fatalf("want %s, got %s: %s", status, jsonText(d["summary"]), jsonText(obj(d["workflow_run"])["nodes"]))
	}
	return d
}
func TestFlowCheckpointReopenAndReview(t *testing.T) {
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	repo, state := t.TempDir(), t.TempDir()
	s := flowFixture(t, repo, state, 1)
	request := Obj{"goal": "根据附件更新现有文件", "allow_write": true, "pause_after_plan_approved": true,
		"gate_source": "manual", "gate_commands": [][]string{{"nice:check-demo"}}, "attachments": []any{Obj{"name": "study.txt", "mime": "text/plain", "data": base64.StdEncoding.EncodeToString([]byte("minutes=27"))}}}
	preview, e := s.flow(t.Context(), "preview_workflow_route", request)
	if e != nil {
		t.Fatal(e)
	}
	request["workflow"] = obj(preview["route"])["workflow"]
	request["workflow_source"] = "auto_route"
	d, e := s.flow(t.Context(), "start_mission", request)
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "paused_for_human")
	if obj(obj(d["workflow_run"])["inputs"])["reader"] != "node_plan" {
		t.Fatal("attachment reader not frozen")
	}
	p := Obj{"mission_id": mid, "node_id": "node_plan", "attempt_no": 1, "owner_generation": 2, "action": "continue"}
	if e = s.exec("UPDATE missions SET job_tree_cleaned=1 WHERE mission_id=?", mid); e != nil {
		t.Fatal(e)
	}
	if e = s.db.Close(); e != nil {
		t.Fatal(e)
	}
	s.db = nil
	s = flowFixture(t, repo, state, 2)
	if _, e = s.flow(t.Context(), "confirm_workflow_checkpoint", p); errorCode(e) != "STALE_MISSION_GENERATION" {
		t.Fatal(e)
	}
	p["owner_generation"] = 1
	if _, e = s.flow(t.Context(), "confirm_workflow_checkpoint", p); e != nil {
		t.Fatal(e)
	}
	d = awaitFlow(t, s, mid, "completed")
	if num(obj(d["summary"])["owner_generation"]) != 2 || num(obj(d["telemetry_summary"])["total_calls"]) != 3 {
		t.Fatal(jsonText(d["summary"]), jsonText(d["telemetry_summary"]))
	}
	cands := arr(obj(d["workflow_run"])["candidates"])
	if len(cands) != 1 || obj(cands[0])["status"] != "ready_to_merge" || len(obj(obj(cands[0])["pending_merge_confirmation"])) == 0 {
		t.Fatal("review evidence missing", jsonText(cands))
	}
	if _, e = os.Stat(filepath.Join(repo, "mock_node_implement.txt")); !os.IsNotExist(e) {
		t.Fatal("main checkout changed")
	}
	if _, e = s.flow(t.Context(), "confirm_workflow_checkpoint", p); e == nil {
		t.Fatal("replayed checkpoint")
	}
	saved, e := s.one("SELECT files_json FROM workflow_inputs WHERE mission_id=?", mid)
	if e != nil || !strings.Contains(str(saved["files_json"]), "minutes=27") {
		t.Fatal("missing attachment", e)
	}
	confirmation := obj(obj(cands[0])["pending_merge_confirmation"])
	confirmation["human_confirmed_native_dialog"] = true
	head := confirmation["reviewed_candidate_sha"]
	confirmation["reviewed_candidate_sha"] = strings.Repeat("0", 40)
	if _, e = s.dispatch(t.Context(), "confirm_workflow_candidate_merge", confirmation); e == nil {
		t.Fatal("accepted stale merge")
	}
	confirmation["reviewed_candidate_sha"] = head
	if _, e = s.dispatch(t.Context(), "confirm_workflow_candidate_merge", confirmation); e != nil {
		t.Fatal("merge failed", e)
	}
	if _, e = s.dispatch(t.Context(), "confirm_workflow_candidate_merge", confirmation); e == nil {
		t.Fatal("merge accepted twice")
	}
	if e = s.db.Close(); e != nil {
		t.Fatal(e)
	}
	s.db = nil
	s = flowFixture(t, repo, state, 3)
	d = awaitFlow(t, s, mid, "completed")
	if obj(arr(obj(d["workflow_run"])["candidates"])[0])["status"] != "merged" {
		t.Fatal("merged candidate missing after reopen")
	}
	if _, e = os.Stat(filepath.Join(repo, "mock_node_implement.txt")); e != nil {
		t.Fatal(e)
	}
}

func TestFlowQueueAndNoDuplicateDispatch(t *testing.T) {
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	models, e := s.flowModels(t.Context())
	if e != nil {
		t.Fatal(e)
	}
	graph := flowTemplate("readonly", models, false)
	obj(arr(graph["nodes"])[0])["pause_after_complete"] = true
	first, e := s.flowCreate(t.Context(), Obj{"workflow": graph, "allow_write": false, "goal": "分析"}, nil)
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(first["summary"])["mission_id"])
	awaitFlow(t, s, mid, "paused_for_human")
	next, e := s.flowCreate(t.Context(), Obj{"goal": "继续分析", "allow_write": false}, nil)
	if e != nil {
		t.Fatal(e)
	}
	other := str(obj(next["summary"])["mission_id"])
	if obj(next["summary"])["status"] != "queued" {
		t.Fatal("not queued")
	}
	if _, e = s.flow(t.Context(), "advance_queue", Obj{"mission_id": other}); e == nil {
		t.Fatal("premature advance")
	}
	if _, e = s.flow(t.Context(), "confirm_workflow_checkpoint", Obj{"mission_id": mid, "node_id": "node_answer", "attempt_no": 1, "owner_generation": 1, "action": "continue"}); e != nil {
		t.Fatal(e)
	}
	awaitFlow(t, s, mid, "completed")
	end := awaitFlow(t, s, other, "completed")
	if num(obj(end["telemetry_summary"])["total_calls"]) != 1 {
		t.Fatal("duplicate dispatch")
	}
}

func TestFlowInterruptedWriterAndSixIterations(t *testing.T) {
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	ctx := t.Context()
	repo, state := t.TempDir(), t.TempDir()
	s := flowFixture(t, repo, state, 1)
	d, e := s.flow(ctx, "start_mission", Obj{"goal": "整理演示文件", "pause_after_plan_approved": true, "allow_write": true})
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	awaitFlow(t, s, mid, "paused_for_human")
	// A crash after claiming the writer and before recording its worktree
	// leaves the outcome unknown. A new worker must wait for confirmation.
	for _, sql := range []string{
		"UPDATE workflow_node_runs SET status='completed',error_code=NULL WHERE node_id='node_plan'",
		"UPDATE workflow_node_runs SET status='running' WHERE node_id='node_implement'",
		"UPDATE workflow_runs SET status='running'",
		"UPDATE missions SET status='running',pause_reason='',job_tree_cleaned=1",
	} {
		if e = s.exec(sql); e != nil {
			t.Fatal(e)
		}
	}
	if e = s.db.Close(); e != nil {
		t.Fatal(e)
	}
	s.db = nil
	s = flowFixture(t, repo, state, 2)
	if _, e = s.flow(ctx, "recover_mission", Obj{"mission_id": mid, "owner_generation": 1, "action": "resume"}); e != nil {
		t.Fatal(e)
	}
	d = awaitFlow(t, s, mid, "paused_for_human")
	writer, e := s.one("SELECT status,error_code FROM workflow_node_runs WHERE mission_id=? AND node_id='node_implement'", mid)
	if e != nil || writer["status"] != "paused_unknown" || writer["error_code"] != "WRITE_NODE_OUTCOME_UNKNOWN" || num(obj(d["telemetry_summary"])["total_calls"]) != 1 {
		t.Fatal("unsafe interrupted write", e, writer)
	}
	action := Obj{"mission_id": mid, "owner_generation": 2, "node_id": "node_implement", "attempt_no": 1, "action": "retry_clean"}
	if _, e = s.flow(ctx, "recover_workflow_write_node", action); e == nil {
		t.Fatal("unconfirmed retry")
	}
	action["human_confirmed_native_dialog"] = true
	if _, e = s.flow(ctx, "recover_workflow_write_node", action); e != nil {
		t.Fatal(e)
	}
	previous := ""
	for i := 0; i <= 6; i++ {
		d = awaitFlow(t, s, mid, "completed")
		c, e := s.one("SELECT * FROM workflow_candidates WHERE mission_id=?", mid)
		if e != nil || c["status"] != "ready_to_merge" || (i == 0 && num(c["attempt_no"]) != 2) || (i > 0 && c["worktree_start_commit_sha"] != previous) {
			t.Fatalf("iteration %d: missing or wrong parent: %v %v", i, c, e)
		}
		bill, e := s.view(ctx, "project_bill", Obj{"mission_id": mid})
		if e != nil || num(obj(bill["current"])["calls"]) != map[bool]int{true: 3, false: 2}[i == 0] || num(obj(bill["project"])["calls"]) != 3+i*2 {
			t.Fatalf("iteration %d: wrong bill: %v %v", i, bill, e)
		}
		if i == 6 {
			break
		}
		previous = str(c["candidate_head_sha"])
		choice := Obj{"route": "fix", "source": Obj{"candidate_id": c["candidate_id"], "candidate_head_sha": previous}, "policies": Obj{}}
		p := Obj{"mission_id": mid, "owner_generation": obj(d["summary"])["owner_generation"], "request": fmt.Sprintf("修复第 %d 轮的演示文件", i+1), "iteration": choice}
		preview, e := s.previewIteration(ctx, p)
		if e != nil {
			t.Fatal(e)
		}
		if i == 0 {
			choice["token"] = "stale"
			if _, e = s.flow(ctx, "continue_wish", p); errorCode(e) != "ITERATION_CHANGED" {
				t.Fatal("stale iteration accepted", e)
			}
		}
		choice["token"] = preview["token"]
		d, e = s.flow(ctx, "continue_wish", p)
		if e != nil {
			t.Fatal(i, e)
		}
		mid = str(obj(d["summary"])["mission_id"])
	}
	if _, e = os.Stat(filepath.Join(repo, "mock_node_implement.txt")); !os.IsNotExist(e) {
		t.Fatal("iteration leaked into main checkout")
	}
}

func TestFlowQuotaResumeAndBoundedRetry(t *testing.T) {
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	for _, provider := range []string{"codex", "antigravity"} {
		if e := s.exec("INSERT INTO provider_quota_snapshots(id,provider,account_id,limit_id,cooldown_until_epoch_s,observed_at) VALUES(?,?,'demo','hour',?,?)", provider, provider, time.Now().Add(time.Hour).Unix(), now()); e != nil {
			t.Fatal(e)
		}
	}
	p := Obj{"goal": "只读分析", "allow_write": false, "mock_scenario": "rate_limited_once"}
	d, e := s.flow(t.Context(), "start_mission", p)
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "paused_for_human")
	if num(obj(d["telemetry_summary"])["total_calls"]) != 0 {
		t.Fatal("quota pause charged a call")
	}
	args := Obj{"mission_id": mid, "owner_generation": 1, "node_id": "node_answer", "attempt_no": 2, "clear_cooldown": true}
	if _, e = s.flow(t.Context(), "resume_workflow_quota_node", args); errorCode(e) != "STALE_NODE_ATTEMPT" {
		t.Fatal("accepted stale attempt", e)
	}
	args["attempt_no"] = 1
	if _, e = s.flow(t.Context(), "resume_workflow_quota_node", args); e != nil {
		t.Fatal(e)
	}
	d = awaitFlow(t, s, mid, "completed")
	bill := obj(d["telemetry_summary"])
	if num(bill["total_calls"]) != 2 || num(bill["rate_limited_calls"]) != 1 || num(obj(d["budget_summary"])["settled_calls"]) != 2 {
		t.Fatal(bill, d["budget_summary"])
	}
	left, e := s.rows("SELECT provider FROM provider_quota_snapshots WHERE cooldown_until_epoch_s IS NOT NULL")
	if e != nil || len(left) != 1 || left[0]["provider"] != "antigravity" {
		t.Fatal("unrelated cooldown changed", left, e)
	}
}

func TestFlowReworkAndFrozenInputs(t *testing.T) {
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	models, e := s.flowModels(t.Context())
	if e != nil {
		t.Fatal(e)
	}
	graph := flowTemplate("deep", models, false)
	delete(obj(arr(graph["nodes"])[1]), "auto_rework") // Omitted by 0.9.5 when enabled.
	p := Obj{"workflow": graph, "workflow_source": "auto_route", "goal": "整理演示文件", "mock_scenario": "plan_rework_once", "review_mode": "light",
		"attachments": []any{Obj{"name": "test.txt", "mime": "text/plain", "data": base64.StdEncoding.EncodeToString([]byte("minutes=27\npassword=hidden"))}}}
	d, e := s.flow(t.Context(), "start_mission", p)
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "completed")
	if num(obj(d["telemetry_summary"])["total_calls"]) != 6 {
		t.Fatal("unexpected rework count", d["telemetry_summary"])
	}
	r, _, e := s.loadFlow(mid)
	if e != nil {
		t.Fatal(e)
	}
	if num(obj(r.snap["rework_limits"])["review"]) != 1 {
		t.Fatal("light review cap")
	}
	j := flowJob{run: r, nid: "node_plan", spec: r.graph.specs["node_plan"]}
	text, _, e := j.prompt(nil, "")
	if e != nil || strings.Contains(text, "hidden") || !strings.Contains(text, "minutes=27") {
		t.Fatal("unsafe attachment prompt", e)
	}
	if e = s.exec("UPDATE workflow_inputs SET files_json=replace(files_json,'minutes=27','minutes=87') WHERE mission_id=?", mid); e != nil {
		t.Fatal(e)
	}
	if _, _, e = j.prompt(nil, ""); errorCode(e) != "ATTACHMENT_UNREADABLE" {
		t.Fatal("modified attachment accepted", e)
	}
}

func TestFlowReviewGuards(t *testing.T) {
	c := Obj{"target_base_commit_sha": "base", "candidate_head_sha": "head"}
	good := `{"approved":true,"verdict":"approved","reviewed_head_sha":"head","reviewed_base_sha":"base","full_diff_reviewed":true,"blocking_issues":[]}`
	if v, e := flowReview(good, c); v != "approved" || e != nil {
		t.Fatal(v, e)
	}
	for _, bad := range []string{good + " extra", strings.Replace(good, "head\"", "old\"", 1), strings.Replace(good, "[]", "[1]", 1), strings.Replace(good, "{", `{"approved":false,`, 1), strings.Replace(good, "true", "false", 1)} {
		if _, e := flowReview(bad, c); e == nil {
			t.Fatal("unsafe review accepted", bad)
		}
	}
}
func TestFlowInvalidGraph(t *testing.T) {
	g := flowTemplate("standard", []Obj{{"provider": "demo", "native_model": "demo"}}, false)
	if _, e := parseFlowGraph(g, false, true); e == nil {
		t.Fatal("readonly accepted writer")
	}
	g["edges"] = append(arr(g["edges"]), Obj{"edge_id": "loop", "source_node_id": "node_final_review", "target_node_id": "node_plan"})
	if _, e := parseFlowGraph(g, true, true); e == nil {
		t.Fatal("cycle accepted")
	}
}

func TestFlowIndirectReviewRework(t *testing.T) {
	for _, mode := range []string{"auto", "manual", "parallel"} {
		t.Run(mode, func(t *testing.T) {
			t.Parallel()
			ctx := t.Context()
			s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
			models, err := s.flowModels(ctx)
			if err != nil {
				t.Fatal(err)
			}
			graph := flowTemplate("deep", models, false)
			nodes := arr(graph["nodes"])
			review := obj(nodes[3])
			review["rework_target_node_id"] = "node_plan"
			review["auto_rework"] = mode != "manual"
			if mode == "parallel" {
				// A nested side branch must survive both automatic and manual rework.
				side := Obj{"node_id": "side", "kind": "summarize", "model": models[0], "title": "独立汇总"}
				graph["nodes"] = append([]any{side}, nodes...)
				graph["edges"] = append(arr(graph["edges"]), Obj{"edge_id": "to_side", "source_node_id": "node_plan_review", "target_node_id": "side"})
			}
			d, err := s.flow(ctx, "start_mission", Obj{"goal": "整理演示文件", "workflow": graph, "allow_write": true, "max_concurrency": 1, "mock_scenario": "code_rework_once"})
			if err != nil {
				t.Fatal(err)
			}
			mid := str(obj(d["summary"])["mission_id"])
			if mode != "auto" {
				d = awaitFlow(t, s, mid, "paused_for_human")
				_, err = s.flow(ctx, "confirm_workflow_checkpoint", Obj{"mission_id": mid, "node_id": "node_final_review", "owner_generation": obj(d["summary"])["owner_generation"], "attempt_no": 1, "action": "rework"})
				if mode == "parallel" {
					if errorCode(err) != "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH" {
						t.Fatal("parallel work not protected", err)
					}
					rows, e := s.rows("SELECT node_id,status,attempt_no FROM workflow_node_runs WHERE mission_id=?", mid)
					if e != nil || len(rows) != 5 {
						t.Fatal("unexpected branch resets", rows, e)
					}
					for _, row := range rows {
						if row["node_id"] == "side" && row["status"] != "completed" {
							t.Fatal(row)
						}
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
			}
			awaitFlow(t, s, mid, "completed")
			rows, e := s.rows("SELECT node_id,status FROM workflow_node_runs WHERE mission_id=? AND attempt_no=2", mid)
			if e != nil || len(rows) != 4 {
				t.Fatal("expected a second attempt for all four nodes", rows, e)
			}
			for _, row := range rows {
				if row["status"] != "completed" {
					t.Fatal(row)
				}
			}
		})
	}
}

func TestCandidateStatusGuards(t *testing.T) {
	t.Parallel()
	ctx := t.Context()
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	d, err := s.flow(ctx, "start_mission", Obj{"goal": "整理演示文件", "allow_write": true})
	if err != nil {
		t.Fatal(err)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "completed")
	c, err := s.candidateRow(mid, str(firstFlowCandidate(d)["candidate_id"]))
	if err != nil {
		t.Fatal(err)
	}
	dir := str(c["worktree_path"])
	check := func(want string) {
		t.Helper()
		if got := s.verifyCandidate(ctx, c); errorCode(got) != want {
			t.Fatal(want, got)
		}
	}
	check("")
	head := c["candidate_head_sha"]
	c["candidate_head_sha"] = strings.Repeat("0", 40)
	check("STALE_CANDIDATE")
	c["candidate_head_sha"] = head
	const name = "# 模拟头.txt"
	if err = os.WriteFile(filepath.Join(dir, name), []byte("file"), 0600); err != nil {
		t.Fatal(err)
	}
	check("DIRTY_CANDIDATE")
	if _, err = s.git(ctx, dir, "add", "--", name); err != nil {
		t.Fatal(err)
	}
	check("DIRTY_CANDIDATE")
	if _, err = s.git(ctx, s.repo, "config", "--local", "nice.check", "changed"); err != nil {
		t.Fatal(err)
	}
	if _, err = s.git(ctx, s.repo, "rev-parse", "HEAD"); errorCode(err) != "GIT_CONFIG_CHANGED" {
		t.Fatal("changed config", err)
	}
	if _, err = s.runner(ctx, s.repo); errorCode(err) != "GIT_CONFIG_CHANGED" {
		t.Fatal("multi-step config", err)
	}
}

func TestGitConfigChangedDuringOperation(t *testing.T) {
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	run := func(g *gitexec.Runner) (*gitmerge.Result, error) {
		g.Frozen.Config = "stale"
		_, err := g.Run("status")
		return nil, fmt.Errorf("git status: %w", err)
	}
	_, first := gitOperation(s, t.Context(), s.repo, "test.git", run)
	_, second := s.mergeOperation(t.Context(), s.repo, "test.merge", run)
	for _, err := range []error{first, second} {
		if errorCode(err) != "GIT_CONFIG_CHANGED" {
			t.Errorf("got %s for %v", errorCode(err), err)
		}
	}
}
