package engine

import (
	"context"
	"encoding/json"
	"time"

	"nice.studio/mygo/internal/consent"
	"nice.studio/mygo/internal/storedb"
)

func (s *Server) candidateRPC(ctx context.Context, method string, p Obj) (Obj, error) {
	mid, cid := str(p["mission_id"]), str(p["candidate_id"])
	if method == "get_workflow_candidate_diff" {
		c, e := s.candidateRow(mid, cid)
		if e != nil {
			return nil, e
		}
		limit := num(p["limit_chars"])
		if limit <= 0 {
			limit = 60000
		}
		result, e := s.operation(ctx, s.repo, "candidate.page", Obj{"base": c["target_base_commit_sha"], "head": c["candidate_head_sha"], "offset": num(p["offset_chars"]), "limit": limit})
		if e != nil {
			return nil, e
		}
		for _, key := range []string{"candidate_id", "target_base_commit_sha", "candidate_head_sha"} {
			result[key] = c[key]
		}
		for _, key := range []string{"files_changed", "protected_paths_touched"} {
			var a []string
			_ = json.Unmarshal([]byte(str(c[key+"_json"])), &a)
			result[key] = a
		}
		return result, nil
	}
	if !s.actionMu.TryLock() {
		return nil, fail("CANDIDATE_BUSY", "另一个候选操作还没有结束。")
	}
	defer s.actionMu.Unlock()
	m, e := s.one("SELECT * FROM missions WHERE mission_id=?", mid)
	if e != nil {
		return nil, e
	}
	gen := num(m["owner_generation"])
	if gen <= 0 || num(p["owner_generation"]) != gen {
		return nil, fail("STALE_MISSION_GENERATION", "任务归属已变化。")
	}
	if m["status"] == "running" || s.active(mid) {
		return nil, fail("MISSION_ALREADY_RUNNING", "任务仍在运行。")
	}
	if method == "configure_workflow_gates" {
		return s.configure(ctx, mid, gen, p)
	}
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		return nil, e
	}
	if c["status"] != "active" && c["status"] != "ready_to_merge" {
		return nil, fail("MERGE_NOT_READY", "候选已经结束。")
	}
	if method == "confirm_workflow_candidate_merge" {
		receipt, e := s.merge(ctx, mid, cid, p)
		if e != nil {
			return nil, e
		}
		s.flowIdle("")
		s.notify(mid)
		d, e := s.detail(mid)
		if e != nil {
			return nil, e
		}
		d["merge_authorization"] = receipt
		return d, nil
	}
	if p["expected_candidate_head_sha"] != c["candidate_head_sha"] {
		return nil, fail("STALE_CANDIDATE", "当前候选已变化。")
	}
	if s.mock == false && method == "run_workflow_candidate_review" && !allowedModel(Obj{"provider": p["reviewer_provider"], "native_model": p["reviewer_model"]}) {
		return nil, fail("LIVE_MODEL_REQUIRED", "请选择可用模型。")
	}
	switch method {
	case "rebase_workflow_candidate":
		e = s.rebase(ctx, c)
	case "run_workflow_candidate_gates":
		if e = s.runGates(ctx, c); e == nil {
			e = s.resumeGated(mid, cid, gen)
		}
	case "run_workflow_candidate_review":
		if e = s.checkGates(mid, cid); e != nil {
			return nil, e
		}
		diff, e := s.candidateDiff(ctx, mid, cid)
		if e != nil {
			return nil, e
		}
		dir, remove, e := s.nodeDir(ctx, mid, "", 1, false, str(c["candidate_head_sha"]))
		if e != nil {
			return nil, e
		}
		defer remove()
		model := Obj{"provider": p["reviewer_provider"], "native_model": p["reviewer_model"], "reasoning_level": p["reasoning_level"], "candidate_id": cid}
		started := time.Now()
		text, usage, callErr := s.runModel(ctx, mid, "", gen, model, dir, flowReviewPrompt(c, diff), true, func(string) {})
		if err := s.flowTelemetry(mid, "", cid, gen, 1, model, usage, started, callErr); err != nil {
			return nil, err
		}
		if callErr != nil {
			return nil, callErr
		}
		verdict, err := flowReview(text, c)
		if err != nil {
			return nil, err
		}
		if err = s.recordReview(ctx, mid, "manual_review", cid, 1, model, verdict, text); err != nil {
			return nil, err
		}
	case "authorize_workflow_candidate_protected_paths":
		if e = s.verifyCandidate(ctx, c); e != nil {
			return nil, e
		}
		busy, e := s.one("SELECT 1 FROM workflow_merge_authorizations WHERE mission_id=? AND status IN ('executing_git','ref_landed')", mid)
		if e != nil {
			return nil, e
		}
		target, e := s.git(ctx, s.repo, "rev-parse", "refs/heads/"+s.branch)
		if e != nil || target != c["target_base_commit_sha"] {
			return nil, fail("HASH_MISMATCH", "目标分支已移动。")
		}
		result, e := consent.Decide("consent.protected", []byte(jsonText(Obj{"Approve": p["approved"], "Native": p["human_confirmed_native_dialog"], "Pending": str(c["protected_paths_touched_json"]) != "[]" && str(c["protected_auth_sha256"]) == "", "Head": c["candidate_head_sha"], "Base": target, "ExpectedHead": p["expected_candidate_head_sha"], "ExpectedBase": p["expected_target_base_sha"], "Busy": busy != nil})))
		decision := decode(jsonText(result))
		if e != nil || str(decision["route"]) == "" {
			code := str(decision["code"])
			if code == "" {
				code = "NATIVE_AUTH_REQUIRED"
			}
			return nil, fail(code, "受保护路径确认已失效。")
		}
		if decision["route"] == "approve" {
			c["protected_auth_sha256"] = protectedBinding(c)
			if e = s.exec("UPDATE workflow_candidates SET protected_auth_sha256=?,updated_at=? WHERE candidate_id=? AND candidate_head_sha=? AND status='active'", c["protected_auth_sha256"], now(), cid, c["candidate_head_sha"]); e != nil {
				return nil, e
			}
			if e = s.runGates(ctx, c); e != nil {
				return nil, e
			}
			if e = s.resumeGated(mid, cid, gen); e != nil {
				return nil, e
			}
		} else {
			if e = s.exec("UPDATE workflow_candidates SET status='rejected',updated_at=? WHERE candidate_id=?", now(), cid); e != nil {
				return nil, e
			}
			if e = s.exec("UPDATE workflow_node_runs SET status='awaiting_human',error_code='PROTECTED_PATH_DENIED' WHERE candidate_id=? AND status='awaiting_approval'", cid); e != nil {
				return nil, e
			}
		}
		d, e := s.detail(mid)
		if e == nil {
			d["protected_path_decision"] = Obj{"approved": p["approved"], "candidate_id": cid}
		}
		return d, e
	default:
		return nil, fail("UNKNOWN_METHOD", "未知候选操作。")
	}
	s.notify(mid)
	if e != nil {
		return nil, e
	}
	return s.detail(mid)
}

func (s *Server) configure(ctx context.Context, mid string, gen int, p Obj) (Obj, error) {
	r, e := s.one("SELECT * FROM workflow_runs WHERE mission_id=?", mid)
	if e != nil {
		return nil, e
	}
	snap := decode(str(r["snapshot_json"]))
	if snap == nil || p["expected_gate_commands_sha256"] != r["gate_commands_sha256"] || r["status"] == "running" || str(snap["project_policy_id"]) != "" {
		return nil, fail("GATES_CHANGED", "任务已变化或已绑定项目授权。")
	}
	commands, hash, e := normalizeGates(p["gate_commands"])
	if e != nil {
		return nil, e
	}
	if len(commands) == 0 || p["gate_commands_confirmed_native_dialog"] != true && !(len(commands) == 1 && jsonText(obj(commands[0])["argv"]) == `["nice:check-web"]`) {
		return nil, fail("NATIVE_AUTH_REQUIRED", "需要先确认测试命令。")
	}
	snap["gate_commands"], snap["gate_commands_sha256"], snap["gate_source"] = commands, hash, "manual"
	frozen, raw := jsonText(snap), jsonText(commands)
	candidates, e := s.rows("SELECT candidate_id FROM workflow_candidates WHERE mission_id=? AND status IN ('active','ready_to_merge')", mid)
	if e != nil {
		return nil, e
	}
	e = s.tx(func(db *storedb.DB) error {
		for _, c := range candidates {
			if e := invalidateCandidate(db, c["candidate_id"]); e != nil {
				return e
			}
		}
		if _, e := db.Execute("UPDATE workflow_candidates SET gate_commands_json=?,gate_commands_sha256=?,status='active' WHERE mission_id=? AND status IN ('active','ready_to_merge')", raw, hash, mid); e != nil {
			return e
		}
		if _, e := db.Execute("UPDATE missions SET gate_commands_json=?,gate_commands_sha256=? WHERE mission_id=? AND owner_generation=?", raw, hash, mid, gen); e != nil {
			return e
		}
		return flowWriteOne(db, "UPDATE workflow_runs SET snapshot_json=?,snapshot_sha256=?,gate_commands_json=?,gate_commands_sha256=? WHERE mission_id=? AND gate_commands_sha256=? AND status<>'running'", frozen, digest(frozen), raw, hash, mid, r["gate_commands_sha256"])
	})
	if e != nil {
		return nil, e
	}
	return s.detail(mid)
}
