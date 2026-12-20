package engine

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/candidate"
	"nice.studio/mygo/internal/storedb"
)

func (s *Server) checkWorktree(ctx context.Context, mid, nid string, attempt int, dir string) error {
	n, e := s.one("SELECT * FROM workflow_node_runs WHERE mission_id=? AND node_id=? AND attempt_no=?", mid, nid, attempt)
	if e != nil {
		return e
	}
	if n == nil || dir == "" || str(n["worktree_path"]) != dir || !strings.EqualFold(filepath.Dir(dir), s.treeRoot()) || !localDir(dir) {
		return fail("WORKSPACE_UNSAFE", "找不到这个节点的隔离工作树。")
	}
	result, e := s.verifyWorktree(ctx, dir)
	if e != nil {
		return e
	}
	if !result.Isolated || result.Branch != n["candidate_branch"] || !strings.HasPrefix(result.Branch, "nice/") {
		return fail("WORKSPACE_UNSAFE", "候选工作树的归属或分支已变化。"+result.Reason)
	}
	return nil
}

func (s *Server) candidateRow(mid, cid string) (Obj, error) {
	return readCandidateRow(s, mid, cid)
}

func readCandidateRow(s viewQueries, mid, cid string) (Obj, error) {
	row, e := s.one("SELECT * FROM workflow_candidates WHERE mission_id=? AND candidate_id=?", mid, cid)
	if e != nil {
		return nil, e
	}
	if row == nil {
		return nil, fail("CANDIDATE_NOT_FOUND", "当前任务找不到这个版本。")
	}
	return row, nil
}

func (s *Server) verifyCandidate(ctx context.Context, c Obj) error {
	if e := s.checkWorktree(ctx, str(c["mission_id"]), str(c["node_id"]), num(c["attempt_no"]), str(c["worktree_path"])); e != nil {
		return e
	}
	dir := str(c["worktree_path"])
	// Read the checked-out commit and dirtiness from the same Git snapshot.
	status, e := s.git(ctx, dir, "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "--untracked-files=all")
	oid, rest, ok := strings.Cut(status, "\n")
	if e != nil || !ok || strings.TrimSuffix(oid, "\r") != "# branch.oid "+str(c["candidate_head_sha"]) {
		return fail("STALE_CANDIDATE", "候选提交已经变化。")
	}
	branch, extra, _ := strings.Cut(rest, "\n")
	if strings.TrimSuffix(branch, "\r") != "# branch.head "+str(c["branch_name"]) {
		return fail("STALE_CANDIDATE", "候选分支已经变化。")
	}
	for line := range strings.SplitSeq(extra, "\n") {
		if line != "" && !strings.HasPrefix(line, "# ") {
			return fail("DIRTY_CANDIDATE", "候选工作树还有未提交改动。")
		}
	}
	return nil
}
func (s *Server) candidateDiff(ctx context.Context, mid, cid string) (string, error) {
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return "", e
	}
	q := candidate.Range{Base: str(c["target_base_commit_sha"]), Head: str(c["candidate_head_sha"])}
	body, e := gitOperation(s, ctx, s.repo, "candidate.diff", q.Text)
	if e != nil {
		return "", e
	}
	if utf8.RuneCountInString(body) > 160000 {
		return "", fail("DIFF_TOO_LARGE", "完整差异超出审阅上限，请拆分任务。")
	}
	if digest(body) != c["diff_sha256"] || strings.TrimSpace(body) == "" {
		return "", fail("HASH_MISMATCH", "候选差异与记录不一致。")
	}
	return body, nil
}
func (s *Server) inspectChanges(ctx context.Context, dir, mid, base, head string) (candidate.Changes, []string, error) {
	q := candidate.Range{Base: base, Head: head}
	diff, err := gitOperation(s, ctx, dir, "candidate.diff", q.Inspect)
	if err != nil {
		return diff, nil, err
	}
	protected := []string{}
	for _, path := range diff.Files {
		if protectedFile(path) {
			protected = append(protected, path)
		}
	}
	return diff, protected, s.checkScope(mid, diff.Files)
}

func protectedFile(file string) bool {
	value := "/" + strings.ToLower(filepath.ToSlash(file))
	for _, key := range []string{"/.git/", "/.github/", "/.ssh/", "/.env", "/.aws/", "/.nice/", "/.codex/", "/credentials", "/secrets/", "/id_rsa", "/.npmrc", "/.gitconfig", "/.gitmodules", "/.gitattributes", "/dockerfile", "/.vscode/"} {
		if strings.Contains(value, key) {
			return true
		}
	}
	switch strings.ToLower(filepath.Ext(file)) {
	case ".key", ".pem", ".p12", ".pfx", ".jks":
		return true
	}
	return false
}

func (s *Server) checkScope(mid string, files []string) error {
	// An empty diff has no paths to authorize. Keep the policy validity check,
	// then let commit and rebase handle the absence of deliverable changes.
	policy, e := s.verifiedPolicy(mid)
	if e != nil || len(files) == 0 || policy == nil {
		return e
	}
	if !approval.CheckDiff(str(policy["allowed_write_globs_json"]), []string{}, files).Valid {
		return fail("POLICY_PATH_OUT_OF_SCOPE", "候选包含授权范围外的文件，请重新核对。")
	}
	return nil
}
func (s *Server) commitNode(ctx context.Context, mid, nid string, attempt int, dir string) (Obj, error) {
	s.gitMu.Lock()
	c, e := s.commitChanges(ctx, mid, nid, attempt, dir)
	s.gitMu.Unlock()
	if e != nil {
		return c, e
	}
	if str(c["protected_paths_touched_json"]) != "[]" {
		return c, fail("PROTECTED_PATH_APPROVAL_REQUIRED", "候选涉及受保护路径，请确认差异后再运行验收。")
	}
	return c, s.runGates(ctx, c)
}
func (s *Server) commitChanges(ctx context.Context, mid, nid string, attempt int, dir string) (Obj, error) {
	if e := s.checkWorktree(ctx, mid, nid, attempt, dir); e != nil {
		return nil, e
	}
	n, e := s.one("SELECT n.*,w.gate_commands_json,w.gate_commands_sha256 FROM workflow_node_runs n JOIN workflow_runs w USING(mission_id) WHERE n.mission_id=? AND node_id=? ORDER BY attempt_no DESC LIMIT 1", mid, nid)
	if e != nil {
		return nil, e
	}
	if num(n["attempt_no"]) != attempt {
		return nil, fail("STALE_NODE_ATTEMPT", "节点已重试。")
	}
	if str(n["candidate_id"]) != "" {
		return s.candidateRow(mid, str(n["candidate_id"]))
	}
	start, base, branch := str(n["worktree_start_commit_sha"]), str(n["target_base_commit_sha"]), str(n["candidate_branch"])
	head, e := s.git(ctx, dir, "rev-parse", "HEAD")
	if e != nil {
		return nil, e
	}
	changes, e := s.git(ctx, dir, "status", "--porcelain=v1", "--untracked-files=all")
	if e != nil {
		return nil, e
	}
	if head == start {
		if changes == "" {
			return nil, fail("NO_FILE_CHANGES", "执行节点没有产生文件修改。")
		}
		q := candidate.Commit{Branch: branch, Start: start, Message: "Nice " + mid + " " + nid, Name: "Nice Studio", Email: "nice@local.invalid"}
		head, e = gitOperation(s, ctx, dir, "candidate.commit", q.Write)
		if e != nil {
			return nil, e
		}
	} else {
		if changes != "" {
			return nil, fail("AMBIGUOUS_WORKTREE", "提交后仍有改动，已保留现场。")
		}
		if _, e = s.git(ctx, dir, "merge-base", "--is-ancestor", start, head); e != nil {
			return nil, fail("STALE_CANDIDATE", "不能接管其他分支的提交。")
		}
	}
	diff, protected, e := s.inspectChanges(ctx, dir, mid, base, head)
	if e != nil {
		return nil, e
	}
	if len(diff.Files) == 0 {
		return nil, fail("NO_FILE_CHANGES", "没有可交付的文件变动。")
	}
	cid := id("wfc_")
	stamp := now()
	e = s.tx(func(db *storedb.DB) error {
		_, e := db.Execute("INSERT INTO workflow_candidates(candidate_id,mission_id,node_id,attempt_no,branch_name,worktree_path,target_base_commit_sha,worktree_start_commit_sha,candidate_head_sha,diff_sha256,has_code_changes,files_changed_json,protected_paths_touched_json,is_high_risk,contributing_providers_json,gate_commands_json,gate_commands_sha256,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?)", cid, mid, nid, attempt, branch, dir, base, start, head, diff.SHA256, jsonText(diff.Files), jsonText(protected), len(protected) > 0, jsonText([]any{n["provider"]}), n["gate_commands_json"], n["gate_commands_sha256"], stamp, stamp)
		if e != nil {
			return e
		}
		return execOne(db, "STALE_NODE_ATTEMPT", "任务归属或候选已改变。",
			"UPDATE workflow_node_runs SET candidate_id=?,candidate_head_sha=? WHERE mission_id=? AND node_id=? AND attempt_no=? AND candidate_id IS NULL AND EXISTS(SELECT 1 FROM missions WHERE mission_id=? AND worker_pid=? AND worker_create_time_ns=? AND status NOT IN ('failed','cancelled'))", cid, head, mid, nid, attempt, mid, s.workerPID, s.workerTime)
	})
	if e != nil {
		return nil, e
	}
	return s.candidateRow(mid, cid)
}

func gateIDs(rows []Obj) string {
	ids := []string{}
	for _, r := range rows {
		ids = append(ids, str(r["gate_evidence_id"]))
	}
	return digest(jsonText(ids))
}
func (s *Server) validGates(c Obj) ([]Obj, error) {
	return readValidGates(s, c)
}

func readValidGates(s viewQueries, c Obj) ([]Obj, error) {
	commands, ok := approval.ParseGates(str(c["gate_commands_json"]), str(c["gate_commands_sha256"]))
	if !ok || len(commands) == 0 {
		return nil, fail("GATES_NOT_CONFIGURED", "尚未设置可验证的测试命令。")
	}
	rows, e := s.rows("SELECT * FROM workflow_candidate_gates WHERE candidate_id=? AND mission_id=? AND status='valid' ORDER BY gate_index", c["candidate_id"], c["mission_id"])
	if e != nil {
		return nil, e
	}
	if len(rows) != len(commands) {
		return nil, fail("L2_GATE_EVIDENCE_INVALID", "请重新运行完整验收。")
	}
	for i, r := range rows {
		if r["candidate_head_sha"] != c["candidate_head_sha"] || r["gate_commands_sha256"] != c["gate_commands_sha256"] || num(r["passed"]) != 1 || num(r["worktree_clean_after"]) != 1 || num(r["exit_code"]) != 0 || num(r["gate_index"]) != i || r["argv_sha256"] != commands[i].SHA || r["argv_json"] != commands[i].JSON {
			return nil, fail("L2_GATE_EVIDENCE_INVALID", "测试记录不匹配或未通过。")
		}
	}
	if !protectedAuthorized(c) {
		return nil, fail("PROTECTED_PATH_APPROVAL_REQUIRED", "请核对受保护路径。")
	}
	if needsBrowser(commands, c) {
		web, e := s.one("SELECT * FROM workflow_web_checks WHERE candidate_id=?", c["candidate_id"])
		if e != nil || web["head_sha"] != c["candidate_head_sha"] || web["gates_sha"] != gateIDs(rows) || decode(str(web["report_json"]))["status"] != "passed" {
			return nil, fail("WEB_CHECK_REQUIRED", "网页交互尚未通过验收。")
		}
	}
	return rows, nil
}

// Only the current binding authorizes a live candidate. Old receipts remain historical.
func protectedAuthorized(c Obj) bool {
	return c["protected_paths_touched_json"] == "[]" || c["protected_auth_sha256"] == protectedBinding(c)
}
func protectedBinding(c Obj) string {
	return digest(jsonText([]any{c["mission_id"], c["candidate_id"], c["candidate_head_sha"], c["target_base_commit_sha"], c["protected_paths_touched_json"]}))
}
func (s *Server) checkGates(mid, cid string) error {
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return e
	}
	_, e = s.validGates(c)
	return e
}

func (s *Server) recordReview(ctx context.Context, mid, nid, cid string, attempt int, model Obj, verdict, raw string) error {
	s.gitMu.Lock()
	defer s.gitMu.Unlock()
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return e
	}
	if c["status"] != "active" && c["status"] != "ready_to_merge" || verdict != "approved" && verdict != "changes_requested" {
		return fail("REVIEW_UNVERIFIED", "审阅不适用于该候选。")
	}
	if e = s.verifyCandidate(ctx, c); e != nil {
		return e
	}
	if _, e = s.candidateDiff(ctx, mid, cid); e != nil {
		return e
	}
	gates, e := s.validGates(c)
	if e != nil {
		return e
	}
	target, e := s.git(ctx, s.repo, "rev-parse", "refs/heads/"+s.branch)
	if e != nil {
		return e
	}
	if target != c["target_base_commit_sha"] {
		return fail("TARGET_BRANCH_MOVED", "目标分支已移动，请先变基并重新验收。")
	}
	receipt := id("rcpt_")
	stamp := now()
	gateHash := gateIDs(gates)
	binding := digest(jsonText([]any{mid, cid, c["candidate_head_sha"], target, c["diff_sha256"], gateHash, model}))
	task := fmt.Sprintf("wf_%s_%s_%d", mid, nid, attempt)
	label := "REVIEW_PASS"
	if verdict != "approved" {
		label = "CHANGES_REQUESTED"
	}
	ids := []any{}
	for _, gate := range gates {
		ids = append(ids, gate["gate_evidence_id"])
	}
	return s.tx(func(db *storedb.DB) error {
		_, e := db.Execute("UPDATE workflow_candidate_reviews SET status='invalid',invalidation_reason='REREVIEW',updated_at=? WHERE candidate_id=? AND status='valid'", stamp, cid)
		if e != nil {
			return e
		}
		_, e = db.Execute("INSERT INTO review_receipts(receipt_id,task_id,review_run_id,handoff_id,base_commit_sha,candidate_head_sha,target_base_commit_sha,diff_sha256,diff_complete,diff_truncated,full_diff_reviewed,reviewer_profile,verdict,verdict_raw,gate_ids_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,1,0,1,?,?,?,?,'valid',?,?)", receipt, task, id("run_"), id("handoff_"), c["worktree_start_commit_sha"], c["candidate_head_sha"], target, c["diff_sha256"], model["native_model"], label, raw, jsonText(ids), stamp, stamp)
		if e != nil {
			return e
		}
		_, e = db.Execute("INSERT INTO workflow_candidate_reviews(evidence_id,mission_id,candidate_id,receipt_id,task_id,binding_snapshot_sha256,target_base_commit_sha,candidate_head_sha,target_branch,target_head_sha_at_review,diff_sha256,gate_commands_sha256,gate_receipt_ids_sha256,reviewer_provider,reviewer_model,reviewer_spec_json,verdict,full_diff_reviewed,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'valid',?,?)", id("wre_"), mid, cid, receipt, task, binding, target, c["candidate_head_sha"], s.branch, target, c["diff_sha256"], c["gate_commands_sha256"], gateHash, model["provider"], model["native_model"], jsonText(model), verdict, stamp, stamp)
		if e != nil {
			return e
		}
		next := "active"
		if verdict == "approved" {
			next = "ready_to_merge"
		}
		_, e = db.Execute("UPDATE workflow_candidates SET status=?,updated_at=? WHERE candidate_id=? AND status IN ('active','ready_to_merge')", next, stamp, cid)
		return e
	})
}
