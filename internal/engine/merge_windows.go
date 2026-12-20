package engine

import (
	"context"
	"encoding/json"
	"strings"

	"nice.studio/mygo/internal/consent"
	"nice.studio/mygo/internal/storedb"
)

// A UI snapshot contains no authority of its own. Recreate it with current
// evidence under the merge lock before creating a single-use authorization.
func (s *Server) mergeSnapshot(mid, cid string) Obj {
	row, e := s.one(`SELECT r.*,m.owner_generation FROM workflow_candidate_reviews r
 JOIN review_receipts x ON x.receipt_id=r.receipt_id JOIN missions m ON m.mission_id=r.mission_id
 JOIN workflow_runs w ON w.mission_id=m.mission_id JOIN workflow_candidates c ON c.candidate_id=r.candidate_id
 WHERE r.mission_id=? AND r.candidate_id=? AND c.mission_id=m.mission_id AND c.status IN ('active','ready_to_merge')
 AND m.status='completed' AND w.status='completed' AND m.target_branch=r.target_branch
 AND r.status='valid' AND r.verdict='approved' AND r.full_diff_reviewed=1
 AND x.status='valid' AND x.verdict='REVIEW_PASS' AND x.full_diff_reviewed=1 AND x.diff_complete=1 AND x.diff_truncated=0
 AND c.candidate_head_sha=r.candidate_head_sha AND c.candidate_head_sha=x.candidate_head_sha
 AND c.target_base_commit_sha=r.target_base_commit_sha AND c.target_base_commit_sha=r.target_head_sha_at_review
 AND c.diff_sha256=r.diff_sha256 AND c.diff_sha256=x.diff_sha256 AND c.gate_commands_sha256=r.gate_commands_sha256
 AND NOT EXISTS (SELECT 1 FROM workflow_merge_authorizations a WHERE a.mission_id=m.mission_id AND a.status IN ('executing_git','ref_landed','merged'))
 ORDER BY r.created_at DESC LIMIT 1`, mid, cid)
	if e != nil || row == nil || s.branch != row["target_branch"] {
		return nil
	}
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return nil
	}
	gates, e := s.validGates(c)
	if e != nil || gateIDs(gates) != row["gate_receipt_ids_sha256"] {
		return nil
	}
	return Obj{"mission_id": mid, "candidate_id": cid, "owner_generation": row["owner_generation"], "receipt_id": row["receipt_id"], "binding_snapshot_sha256": row["binding_snapshot_sha256"],
		"target_base_commit_sha": row["target_base_commit_sha"], "candidate_ref": "refs/heads/" + str(c["branch_name"]), "reviewed_candidate_sha": row["candidate_head_sha"],
		"target_ref": "refs/heads/" + s.branch, "old_target_sha": row["target_head_sha_at_review"], "diff_sha256": row["diff_sha256"],
		"gate_receipt_ids_sha256": row["gate_receipt_ids_sha256"], "diff_truncated": false, "same_provider_review": strings.Contains(str(c["contributing_providers_json"]), jsonText(row["reviewer_provider"]))}
}

func (s *Server) merge(ctx context.Context, mid, cid string, p Obj) (Obj, error) {
	s.gitMu.Lock()
	defer s.gitMu.Unlock()
	live := s.mergeSnapshot(mid, cid)
	if live == nil || num(p["owner_generation"]) != num(live["owner_generation"]) {
		return nil, fail("STALE_MERGE_CONFIRMATION", "当前任务或验收证据已变化。")
	}
	expected, fields := Obj{}, Obj{}
	for _, k := range []string{"receipt_id", "binding_snapshot_sha256", "target_base_commit_sha", "candidate_ref", "reviewed_candidate_sha", "target_ref", "old_target_sha", "diff_sha256", "gate_receipt_ids_sha256"} {
		expected[k], fields[k] = p[k], live[k]
	}
	out, e := consent.Decide("consent.merge", []byte(jsonText(Obj{"Manual": true, "Native": p["human_confirmed_native_dialog"] == true, "Expected": expected, "Live": fields})))
	if e != nil || decode(jsonText(out))["route"] != "merge" {
		return nil, fail("STALE_MERGE_CONFIRMATION", "合并快照或原生确认无效。")
	}
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return nil, e
	}
	if e = s.verifyCandidate(ctx, c); e != nil {
		return nil, e
	}
	if _, e = s.candidateDiff(ctx, mid, cid); e != nil {
		return nil, e
	}
	if e = s.verifyPolicy(mid); e != nil {
		return nil, e
	}
	branch, e := s.git(ctx, s.repo, "symbolic-ref", "--short", "HEAD")
	if e != nil || branch != s.branch {
		return nil, fail("TARGET_BRANCH_MOVED", "项目分支已变化。")
	}
	current, e := s.git(ctx, s.repo, "rev-parse", "HEAD")
	if e != nil || current != live["old_target_sha"] {
		return nil, fail("TARGET_BRANCH_MOVED", "请变基后重新验收。")
	}
	dirty, e := s.git(ctx, s.repo, "status", "--porcelain=v1", "--untracked-files=all")
	if e != nil || dirty != "" {
		return nil, fail("DIRTY_WORKTREE", "主工作区有未提交改动，请先处理。")
	}
	aid := id("wma_")
	req := Obj{"target_branch": s.branch, "candidate_branch": c["branch_name"], "expected_target_sha": current, "expected_head_sha": c["candidate_head_sha"], "approval_id": aid, "receipt_id": live["receipt_id"], "author_name": "Nice Studio", "author_email": "nice@local.invalid", "managed": true}
	prep, e := s.operation(ctx, s.repo, "merge.precompute", req)
	if e != nil {
		return nil, e
	}
	oid := str(prep["oid"])
	req["merge_commit_sha"] = oid
	if !commitID.MatchString(oid) {
		return nil, fail("MERGE_FAILED", "不能创建合并提交。")
	}
	if jsonText(live) != jsonText(s.mergeSnapshot(mid, cid)) {
		return nil, fail("STALE_MERGE_CONFIRMATION", "审阅或验收已失效。")
	}
	e = s.tx(func(db *storedb.DB) error {
		stamp := now()
		r, e := db.Execute(`INSERT INTO workflow_merge_authorizations(approval_id,mission_id,candidate_id,owner_generation,receipt_id,binding_snapshot_sha256,target_base_commit_sha,candidate_ref,reviewed_candidate_sha,target_ref,old_target_sha,diff_sha256,gate_receipt_ids_sha256,expected_merge_commit_oid,status,created_at,updated_at)
  SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,'executing_git',?,? WHERE EXISTS(SELECT 1 FROM missions WHERE mission_id=? AND owner_generation=? AND status='completed') AND NOT EXISTS(SELECT 1 FROM workflow_merge_authorizations WHERE mission_id=? AND status IN ('executing_git','ref_landed','merged'))`, aid, mid, cid, live["owner_generation"], live["receipt_id"], live["binding_snapshot_sha256"], current, live["candidate_ref"], live["reviewed_candidate_sha"], live["target_ref"], current, live["diff_sha256"], live["gate_receipt_ids_sha256"], oid, stamp, stamp, mid, live["owner_generation"], mid)
		if e != nil {
			return e
		}
		if r.RowCount != 1 {
			return fail("MERGE_NOT_READY", "合并授权已使用或不再有效。")
		}
		return nil
	})
	if e != nil {
		return nil, e
	}
	s.count("consent.merge")
	if _, e = s.operation(ctx, s.repo, "merge.update", req); e != nil {
		if errorCode(e) == "GIT_PRECONDITION" {
			_ = s.exec("UPDATE workflow_merge_authorizations SET status='revoked',cas_failed_explicitly=1,revoked_reason='CAS_FAILED',updated_at=? WHERE approval_id=?", now(), aid)
		}
		return nil, e
	}
	if e = s.exec("UPDATE workflow_merge_authorizations SET status='ref_landed',merged_commit_sha=?,updated_at=? WHERE approval_id=? AND status='executing_git'", oid, now(), aid); e != nil {
		return nil, e
	}
	synced, e := s.operation(ctx, s.repo, "merge.sync", req)
	status := str(synced["status"])
	if e != nil || status == "" {
		status = "needs_human_sync"
	}
	if e = s.finishMerge(mid, cid, aid, oid, status); e != nil {
		return nil, e
	}
	return s.one("SELECT * FROM workflow_merge_authorizations WHERE approval_id=?", aid)
}
func (s *Server) finishMerge(mid, cid, aid, oid, status string) error {
	return s.tx(func(db *storedb.DB) error {
		stamp := now()
		r, e := db.Execute("UPDATE workflow_merge_authorizations SET status='merged',worktree_sync_status=?,merged_commit_sha=?,updated_at=? WHERE approval_id=? AND expected_merge_commit_oid=? AND status IN ('executing_git','ref_landed')", status, oid, stamp, aid, oid)
		if e != nil {
			return e
		}
		if r.RowCount != 1 {
			return fail("MERGE_STATE_CHANGED", "目标分支可能已经更新，请刷新状态。")
		}
		_, e = db.Execute("UPDATE workflow_candidates SET status=CASE WHEN candidate_id=? THEN 'merged' ELSE 'superseded' END,updated_at=? WHERE mission_id=? AND status IN ('active','ready_to_merge')", cid, stamp, mid)
		return e
	})
}

// On a lost acknowledgement never replay an update-ref. Only the exact
// predicted commit with the two confirmed parents can settle a pending write.
func (s *Server) reconcileMerge(ctx context.Context) error {
	rows, e := s.rows("SELECT * FROM workflow_merge_authorizations WHERE status IN ('executing_git','ref_landed') AND target_ref=?", "refs/heads/"+s.branch)
	if e != nil {
		return e
	}
	for _, a := range rows {
		target, e := s.git(ctx, s.repo, "rev-parse", "HEAD")
		if e != nil {
			return e
		}
		if target != a["expected_merge_commit_oid"] {
			continue
		}
		parents, e := s.git(ctx, s.repo, "show", "-s", "--format=%P", target)
		if e != nil {
			return e
		}
		if parents != str(a["old_target_sha"])+" "+str(a["reviewed_candidate_sha"]) {
			continue
		}
		state := "needs_human_sync"
		if dirty, e := s.git(ctx, s.repo, "status", "--porcelain"); e == nil && dirty == "" {
			state = "synced"
		}
		if e = s.finishMerge(str(a["mission_id"]), str(a["candidate_id"]), str(a["approval_id"]), target, state); e != nil {
			return e
		}
	}
	return nil
}
func (s *Server) rebase(ctx context.Context, c Obj) error {
	s.gitMu.Lock()
	defer s.gitMu.Unlock()
	if e := s.verifyCandidate(ctx, c); e != nil {
		return e
	}
	target, e := s.git(ctx, s.repo, "rev-parse", "refs/heads/"+s.branch)
	if e != nil {
		return e
	}
	if target == c["target_base_commit_sha"] {
		return nil
	}
	dir := str(c["worktree_path"])
	result, e := s.operation(ctx, dir, "merge.rebase", Obj{"expected_target_sha": target, "expected_head_sha": c["candidate_head_sha"], "author_name": "Nice Studio", "author_email": "nice@local.invalid"})
	if e != nil {
		return e
	}
	if result["rebased"] != true {
		return fail("REBASE_CONFLICT", "变基冲突，请核对候选工作树。")
	}
	head, e := s.git(ctx, dir, "rev-parse", "HEAD")
	if e != nil {
		return e
	}
	diff, e := s.operation(ctx, dir, "candidate.diff", Obj{"base": target, "head": head, "limit": 1})
	if e != nil {
		return e
	}
	var files []string
	if e = json.Unmarshal([]byte(jsonText(diff["changed_files"])), &files); e != nil {
		return e
	}
	protected := []string{}
	for _, f := range files {
		if protectedFile(f) {
			protected = append(protected, f)
		}
	}
	if e = s.checkScope(str(c["mission_id"]), files); e != nil {
		return e
	}
	return s.tx(func(db *storedb.DB) error {
		cid := c["candidate_id"]
		if e := invalidateCandidate(db, cid); e != nil {
			return e
		}
		_, e := db.Execute("UPDATE workflow_candidates SET status='active',target_base_commit_sha=?,candidate_head_sha=?,diff_sha256=?,files_changed_json=?,protected_paths_touched_json=?,protected_auth_sha256='',updated_at=? WHERE candidate_id=? AND candidate_head_sha=?", target, head, diff["diff_sha256"], jsonText(files), jsonText(protected), now(), cid, c["candidate_head_sha"])
		if e != nil {
			return e
		}
		_, e = db.Execute("UPDATE workflow_node_runs SET candidate_head_sha=?,target_base_commit_sha=? WHERE candidate_id=?", head, target, cid)
		return e
	})
}
func invalidateCandidate(db *storedb.DB, cid any) error {
	for _, q := range []string{"UPDATE workflow_candidate_gates SET status='invalid',invalidation_reason='REPLACED' WHERE candidate_id=? AND status='valid'", "UPDATE workflow_candidate_reviews SET status='invalid',invalidation_reason='REPLACED' WHERE candidate_id=? AND status='valid'", "DELETE FROM workflow_web_checks WHERE candidate_id=?"} {
		if _, e := db.Execute(q, cid); e != nil {
			return e
		}
	}
	return nil
}
