package engine

import (
	"context"
	"errors"
	"slices"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

// Find the nearest upstream writers. A downstream writer supersedes its own
// parents. Independent branches must be combined explicitly before review.
func (j *flowJob) upstream() (base string, candidates []Obj, err error) {
	r := j.run
	g := r.graph
	base = str(obj(obj(r.snap["iteration"])["source"])["candidate_head_sha"])
	info := decode(str(j.row["conflict_info_json"]))
	var ids []string
	if cid := str(info["picked_candidate_id"]); cid != "" {
		ids = []string{cid}
	} else if j.spec["candidate_source_policy"] != "base" {
		origins := g.parents[j.nid]
		if j.spec["candidate_source_policy"] == "explicit" {
			origins = nil
			for _, v := range arr(j.spec["selected_source_node_ids"]) {
				origins = append(origins, str(v))
			}
		}
		seen := map[string]bool{}
		var visit func(string)
		visit = func(k string) {
			if seen[k] {
				return
			}
			seen[k] = true
			if flowWrite(g.specs[k]) {
				if cid := str(j.latest[k]["candidate_id"]); cid != "" && !slices.Contains(ids, cid) {
					ids = append(ids, cid)
				}
				return
			}
			for _, parent := range g.parents[k] {
				visit(parent)
			}
		}
		for _, p := range origins {
			visit(p)
		}
	}
	for _, cid := range ids {
		row, e := r.s.one("SELECT * FROM workflow_candidates WHERE mission_id=? AND candidate_id=?", r.mid, cid)
		if e != nil {
			return "", nil, e
		}
		if row == nil || !commitID.MatchString(str(row["candidate_head_sha"])) || row["target_base_commit_sha"] != r.snap["base_commit_sha"] {
			return "", nil, fail("STALE_VERSION", "上游候选基线已变化。")
		}
		candidates = append(candidates, row)
	}
	if len(candidates) > 0 {
		base = str(candidates[0]["candidate_head_sha"])
	}
	return
}

func (j *flowJob) execute(ctx context.Context) error {
	r := j.run
	s := r.s
	s.count("workflow.node")
	s.flowEvent(r.mid, j.nid, "workflow_node_started", Obj{"attempt_no": j.attempt, "title": j.spec["title"], "kind": j.spec["kind"]})
	write := flowWrite(j.spec)
	review := j.spec["review_target"] == "candidate_diff"
	base, candidates, e := j.upstream()
	if e != nil {
		return j.finish(ctx, "", nil, "", nil, e, false)
	}
	var candidate Obj
	var diff string
	if review {
		if len(candidates) != 1 {
			return j.finish(ctx, "", nil, "", nil, fail("AMBIGUOUS_CANDIDATE", "终审必须对应唯一的上游候选。"), false)
		}
		candidate = candidates[0]
		cid := str(candidate["candidate_id"])
		if e = s.checkGates(r.mid, cid); e != nil {
			return j.finish(ctx, "", nil, "", candidate, e, false)
		}
		diff, e = s.candidateDiff(ctx, r.mid, cid)
		if e != nil {
			return j.finish(ctx, "", nil, "", candidate, e, false)
		}
		if len(diff) == 0 || len(diff) > 480000 {
			return j.finish(ctx, "", nil, "", candidate, fail("REVIEW_UNVERIFIED", "无法完整提供候选差异，请人工检查。"), false)
		}
	}
	if info := decode(str(j.row["conflict_info_json"])); write && info["confirmed_recovery"] != nil && str(j.row["candidate_id"]) == "" {
		probe := s.flowProbe(ctx, r.mid, j.nid, j.attempt, j.row)
		if probe["probe_state"] != info["probe_state"] || probe["status_hash"] != info["status_hash"] || probe["head_sha"] != info["head_sha"] || !slices.Contains(arr(probe["available_actions"]), info["confirmed_recovery"]) {
			return j.finish(ctx, "", nil, "", nil, fail("INVALID_RECOVERY_STATE", "确认后工作树已变化。"), true)
		}
		c, err := s.commitNode(ctx, r.mid, j.nid, j.attempt, str(j.row["worktree_path"]))
		return j.finish(ctx, str(j.row["output_text"]), decode(str(j.row["output_json"])), "", c, err, c == nil)
	}
	if write && str(j.row["candidate_id"]) != "" {
		cid := str(j.row["candidate_id"])
		c, e := s.one("SELECT * FROM workflow_candidates WHERE mission_id=? AND candidate_id=? AND node_id=? AND attempt_no=?", r.mid, cid, j.nid, j.attempt)
		if e == nil && (c == nil || c["candidate_head_sha"] != j.row["candidate_head_sha"]) {
			e = fail("STALE_VERSION", "待恢复候选已变化。")
		}
		if e == nil {
			e = s.checkGates(r.mid, cid)
		}
		return j.finish(ctx, str(j.row["output_text"]), decode(str(j.row["output_json"])), "", c, e, false)
	}
	prompt, sources, e := j.prompt(candidate, diff)
	if e != nil {
		return j.finish(ctx, "", nil, "", candidate, e, false)
	}
	parents := []string{}
	for _, c := range candidates {
		parents = append(parents, str(c["candidate_id"]))
	}
	e = s.tx(func(db *storedb.DB) error {
		if err := r.guard(db); err != nil {
			return err
		}
		return flowWriteOne(db, "UPDATE workflow_node_runs SET input_sources_json=?,parent_candidate_ids_json=? WHERE id=? AND status='running'", jsonText(sources), jsonText(parents), j.row["id"])
	})
	if e != nil {
		return e
	}
	if ctx.Err() != nil {
		return j.finish(ctx, "", nil, "", nil, ctx.Err(), false)
	}
	dir, cleanup, e := s.nodeDir(ctx, r.mid, j.nid, j.attempt, write, base)
	if e != nil {
		return j.finish(ctx, "", nil, "", candidate, e, false)
	}
	defer cleanup()
	if write && len(candidates) > 1 {
		for _, c := range candidates[1:] {
			if _, e = s.git(ctx, dir, "merge", "--no-edit", "--no-gpg-sign", "--no-verify", str(c["candidate_head_sha"])); e != nil {
				return j.finish(ctx, "", nil, "", nil, fail("CANDIDATE_MERGE_CONFLICT", "上游候选无法自动整合，请选择保留的版本。"), true)
			}
		}
	}
	text, e := j.turn(ctx, dir, prompt, candidate)
	if ctx.Err() != nil {
		e = ctx.Err()
	}
	if e != nil {
		return j.finish(ctx, text, nil, "", candidate, e, write)
	}
	body := flowObject(text)
	if body == nil {
		body = Obj{"summary": flowTrim(text, 1800)}
	}
	if obj(r.snap["inputs"])["reader"] == j.nid && strings.Contains(text, "ATTACHMENT_UNREADABLE") {
		return j.finish(ctx, text, body, "", candidate, fail("ATTACHMENT_UNREADABLE", "模型未读取到附件，已停止后续执行。"), write)
	}
	verdict := ""
	switch {
	case write:
		if e = s.verifyPolicy(r.mid); e == nil {
			e = s.tx(r.guard)
		}
		if e == nil {
			candidate, e = s.commitNode(ctx, r.mid, j.nid, j.attempt, dir)
		}
		if candidate == nil && e == nil {
			e = fail("WRITE_NODE_OUTCOME_UNKNOWN", "未能确认写入结果。")
		}
	case review:
		verdict, e = flowReview(text, candidate)
		if e == nil {
			e = s.tx(r.guard)
		}
		if e == nil {
			e = s.recordReview(ctx, r.mid, j.nid, str(candidate["candidate_id"]), j.attempt, obj(j.spec["model"]), verdict, jsonText(body))
		}
	case j.spec["kind"] == "review":
		verdict = strings.ToLower(str(body["verdict"]))
		if verdict == "needs_revision" {
			verdict = "changes_requested"
		}
		if verdict != "approved" && verdict != "changes_requested" || verdict == "approved" && (body["approved"] == false || len(arr(body["blocking_issues"])) > 0) {
			e = fail("REVIEW_UNVERIFIED", "方案审阅缺少明确结论，已暂停。")
		}
	}
	return j.finish(ctx, text, body, verdict, candidate, e, write && candidate == nil)
}

func (j *flowJob) finish(ctx context.Context, text string, output Obj, verdict string, c Obj, problem error, uncertain bool) error {
	r := j.run
	s := r.s
	status, reason, message := "completed", "", ""
	if output == nil {
		output = Obj{}
	}
	info := decode(str(j.row["conflict_info_json"]))
	if info == nil {
		info = Obj{}
	}
	switch {
	case ctx.Err() != nil || errors.Is(problem, context.Canceled):
		status = "ready"
		if flowWrite(j.spec) {
			status = "paused_unknown"
			reason = "WRITE_NODE_OUTCOME_UNKNOWN"
			message = "写入中断，请检查工作树后继续。"
		}
	case problem != nil:
		reason = errorCode(problem)
		message = flowTrim(problem.Error(), 2000)
		switch {
		case reason == "PROTECTED_PATH_APPROVAL_REQUIRED":
			status = "awaiting_approval"
		case reason == "CANDIDATE_MERGE_CONFLICT":
			status = "paused_conflict"
		case uncertain:
			status = "paused_unknown"
			info["cause"] = reason
			reason = "WRITE_NODE_OUTCOME_UNKNOWN"
		case j.retryRead(info, reason):
			status = "ready"
		case flowContains(reason, "QUOTA", "RATE_LIMIT"):
			status = "awaiting_human"
			reason = "PROVIDER_QUOTA_EXHAUSTED"
			info["resumable_via"] = "resume_quota_paused_node"
		case flowContains(reason, "REVIEW", "GATE", "POLICY", "TIMEOUT", "INTERRUPTED", "WEB_ACCEPTANCE", "INCOMPLETE_NODE_TURN"):
			status = "awaiting_human"
		default:
			status = "failed"
		}
	case verdict == "changes_requested":
		status = "awaiting_human"
		reason = "REVIEW_CHANGES_REQUESTED"
		message = "审阅提出了修改要求。"
	case j.spec["pause_after_complete"] == true:
		status = "awaiting_human"
		reason = "CHECKPOINT_AWAITING_HUMAN"
		message = "节点已完成，等待确认。"
		if j.spec["kind"] == "plan" || j.spec["review_target"] == "plan" {
			reason = "PLAN_CHECKPOINT_AWAITING_HUMAN"
		}
	}
	if status == "paused_unknown" {
		row, _ := s.one("SELECT worktree_path,worktree_start_commit_sha FROM workflow_node_runs WHERE id=?", j.row["id"])
		if ctx.Err() == nil {
			info = s.flowProbe(ctx, r.mid, j.nid, j.attempt, row)
		} else {
			info["probe_state"] = "interrupted"
			info["worktree_path"] = row["worktree_path"]
			info["available_actions"] = []string{"retry_clean", "abort"}
		}
	}
	if status == "paused_conflict" {
		info["parent_candidate_ids"] = viewArray(j.row["parent_candidate_ids_json"])
	}
	retry := false
	e := s.tx(func(db *storedb.DB) error {
		if e := r.guard(db); e != nil {
			return e
		}
		e := flowWriteOne(db, `UPDATE workflow_node_runs SET status=?,review_verdict=NULLIF(?,''),output_text=?,output_json=?,error_code=NULLIF(?,''),error_message=NULLIF(?,''),candidate_id=coalesce(?,candidate_id),candidate_head_sha=coalesce(?,candidate_head_sha),conflict_info_json=?,ended_at=? WHERE id=? AND status='running'`, status, verdict, flowTrim(text, 450000), jsonText(output), reason, message, c["candidate_id"], c["candidate_head_sha"], jsonText(info), now(), j.row["id"])
		if e != nil {
			return e
		}
		if ctx.Err() != nil {
			return nil
		}
		target := str(j.spec["rework_target_node_id"])
		if target == "" && j.spec["review_target"] == "candidate_diff" && r.snap["auto_rework"] == true {
			target = str(c["node_id"])
		}
		kind := "review"
		feedback := text
		if reason == "QUALITY_GATE_CODE_FAILURE" && flowWrite(j.spec) && r.snap["auto_rework"] == true && c != nil {
			target = j.nid
			kind = "test"
			feedback = message
		} else if reason != "REVIEW_CHANGES_REQUESTED" || j.spec["auto_rework"] == false || target == "" {
			return nil
		}
		caps := obj(r.snap["rework_limits"])
		if caps == nil {
			caps = r.graph.reworkLimits(str(obj(r.snap["workflow"])["review_mode"]), r.snap["auto_rework"] == true)
		}
		limit := num(caps[kind])
		if j.spec["review_target"] == "candidate_diff" && caps["candidate"] != nil {
			limit = min(limit, num(caps["candidate"]))
		}
		if j.spec["max_rework_rounds"] != nil {
			limit = min(limit, num(j.spec["max_rework_rounds"]))
		}
		count, e := db.Execute(`SELECT count(*),sum(json_extract(conflict_info_json,'$.dispatch_kind')=?) FROM workflow_node_runs WHERE mission_id=? AND json_extract(conflict_info_json,'$.dispatch_kind') IN ('test','review')`, kind, r.mid)
		if e != nil {
			return e
		}
		if num(count.Rows[0][0]) >= num(caps["total"]) || num(count.Rows[0][1]) >= limit {
			return nil
		}
		latest, e := flowLatest(db, r.mid)
		if e != nil {
			return e
		}
		for id := range r.graph.descendants(target) {
			if id != j.nid && latest[id]["status"] != "pending" {
				return nil
			}
		}
		if e = r.rework(db, latest, target, kind, feedback); e != nil {
			return e
		}
		retry = true
		return nil
	})
	if e != nil {
		return e
	}
	if retry {
		status = "retry"
	}
	s.flowEvent(r.mid, j.nid, "workflow_node_"+status, Obj{"kind": j.spec["kind"], "title": j.spec["title"], "attempt_no": j.attempt, "error_code": reason, "message": message, "verdict": verdict})
	return nil
}

func (s *Server) resumeGated(mid, cid string, gen int) error {
	if e := s.checkGates(mid, cid); e != nil {
		return e
	}
	row, e := s.one(`SELECT n.node_id,n.attempt_no FROM workflow_node_runs n JOIN workflow_candidates c USING(mission_id,candidate_id,node_id,attempt_no) WHERE n.mission_id=? AND n.candidate_id=? AND n.status IN ('awaiting_human','awaiting_approval')
 AND n.error_code IN ('PROTECTED_PATH_APPROVAL_REQUIRED','QUALITY_GATE_CODE_FAILURE','QUALITY_GATE_INFRA_FAILURE','GATES_NOT_CONFIGURED','WEB_ACCEPTANCE_FAILED','WEB_ACCEPTANCE_REQUIRED')`, mid, cid)
	if e != nil || row == nil {
		return e
	}
	return s.resumeFlow(mid, gen, str(row["node_id"]), num(row["attempt_no"]), "gated", "")
}
