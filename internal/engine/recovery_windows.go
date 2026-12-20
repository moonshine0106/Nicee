package engine

import (
	"context"
	"reflect"
	"slices"
	"strings"
	"syscall"

	"nice.studio/mygo/internal/consent"
	"nice.studio/mygo/internal/recovery"
	"nice.studio/mygo/internal/storedb"
	"nice.studio/mygo/internal/taskstate"
)

func flowAlive(pid int, created int64) bool {
	if pid <= 0 {
		return false
	}
	h, e := syscall.OpenProcess(0x1000, false, uint32(pid))
	if e != nil {
		return e != syscall.Errno(87)
	}
	defer syscall.CloseHandle(h)
	var c, exit, k, u syscall.Filetime
	if syscall.GetProcessTimes(h, &c, &exit, &k, &u) != nil {
		return true
	}
	return exit.LowDateTime == 0 && exit.HighDateTime == 0 && (created <= 0 || (int64(c.HighDateTime)<<32|int64(c.LowDateTime)) == created)
}
func (s *Server) flowOwned(m Obj) bool {
	return num(m["worker_pid"]) == s.workerPID && num(m["worker_create_time_ns"]) == int(s.workerTime) &&
		num(m["supervisor_pid"]) == s.supervisorPID && num(m["supervisor_create_time_ns"]) == int(s.supervisorTime)
}
func (s *Server) flowOwnerCheck(m Obj, force bool) error {
	if s.flowOwned(m) {
		return nil
	}
	if num(m["job_tree_cleaned"]) != 0 || m["worker_pid"] == nil && m["supervisor_pid"] == nil {
		return nil
	}
	for _, prefix := range []string{"supervisor", "worker"} {
		if flowAlive(num(m[prefix+"_pid"]), int64(num(m[prefix+"_create_time_ns"]))) {
			return fail("OWNER_TREE_STILL_ALIVE", "原任务进程尚未退出，请先关闭原窗口。")
		}
	}
	if !force || m["pause_reason"] != "OWNER_TREE_EXIT_UNPROVEN" {
		return fail("OWNER_TREE_EXIT_UNPROVEN", "无法证明原任务进程树已退出，请核对后再接管。")
	}
	return nil
}

// Transfer only after validating the exact operation. A rejected checkpoint
// must not advance ownership or make an old confirmation current again.
func (r *flowRun) claim(db *storedb.DB, m Obj) error {
	s := r.s
	if s.flowOwned(m) {
		return nil
	}
	supervisor, worker := int64(s.supervisorPID), int64(s.workerPID)
	result, e := (taskstate.Task{ID: r.mid, Now: now(), Generation: int64(r.gen)}).Advance(db, taskstate.Owner{
		WorkerPID: &worker, WorkerCreated: &s.workerTime, SupervisorPID: &supervisor, SupervisorCreated: &s.supervisorTime, ResetCleaned: true,
	})
	if e != nil {
		return e
	}
	if result.Code != "advanced" {
		return fail("STALE_MISSION_GENERATION", "任务已由其他实例接管。")
	}
	r.gen++
	return nil
}

func (s *Server) flowProbe(ctx context.Context, mid, nid string, attempt int, row Obj) Obj {
	dir := str(row["worktree_path"])
	info := Obj{"worktree_path": dir, "probe_state": "worktree_missing", "available_actions": []string{"retry_clean", "abort"}}
	if dir == "" {
		return info
	}
	info["probe_state"] = "worktree_probe_failed"
	if s.checkWorktree(ctx, mid, nid, attempt, dir) != nil {
		return info
	}
	head, e := s.git(ctx, dir, "rev-parse", "HEAD")
	if e != nil {
		return info
	}
	status, e := s.git(ctx, dir, "status", "--porcelain=v1", "--untracked-files=all")
	if e != nil {
		return info
	}
	probe := recovery.Worktree{Exists: true, Clean: status == "", Head: head, Start: str(row["worktree_start_commit_sha"]), CandidateID: str(row["candidate_id"])}.Classify()
	result := Obj{"probe_state": probe.State, "available_actions": probe.Actions}
	if probe.CandidateID != "" {
		result["candidate_id"] = probe.CandidateID
	}
	result["worktree_path"] = dir
	result["head_sha"] = head
	result["status_hash"] = digest(status)
	return result
}
func (s *Server) recoverFlow(ctx context.Context, method string, p Obj) (Obj, error) {
	mid, nid, action := str(p["mission_id"]), str(p["node_id"]), str(p["action"])
	r, m, e := s.loadFlow(mid)
	if e != nil {
		return nil, e
	}
	if flowInt(p["owner_generation"]) != r.gen {
		return nil, fail("STALE_MISSION_GENERATION", "任务已更新，请刷新。")
	}
	if viewTerminal(m["status"]) {
		return nil, fail("WORKFLOW_ALREADY_TERMINAL", "任务已结束。")
	}
	abort := method == "cancel_mission" || action == "abort"
	if !abort {
		if e = flowModelGuard(s.mock, r.snap); e != nil {
			return nil, e
		}
	}
	if m["status"] == "queued" && !abort {
		return nil, fail("QUEUE_ORDER", "请等待上一条任务完成。")
	}
	force := method == "recover_mission" && action == "force_takeover"
	if force && (p["human_confirmed_native_dialog"] != true || m["pause_reason"] != "OWNER_TREE_EXIT_UNPROVEN") {
		return nil, fail("NATIVE_AUTH_REQUIRED", "需在本机确认接管。")
	}
	if m["status"] != "queued" {
		if e = s.flowOwnerCheck(m, force); e != nil {
			if errorCode(e) == "OWNER_TREE_EXIT_UNPROVEN" {
				s.pauseFlow(mid, r.gen, "OWNER_TREE_EXIT_UNPROVEN")
			}
			return nil, e
		}
	}
	if method == "cancel_mission" || method == "recover_mission" && abort {
		return s.cancelFlow(r, nil)
	}
	if method == "recover_mission" {
		if action != "resume" && !force {
			return nil, fail("INVALID_RECOVERY_STATE", "无效恢复操作。")
		}
		if s.active(mid) {
			return nil, fail("MISSION_ALREADY_RUNNING", "本任务仍在运行。")
		}
		if e = s.verifyPolicy(mid); e != nil {
			return nil, e
		}
		if e = r.reconcile(ctx, m); e != nil {
			return nil, e
		}
		result, e := s.detail(mid)
		if e == nil {
			result["recovered"] = true
			result["owner_generation"] = r.gen
		}
		return result, e
	}
	row, e := s.one("SELECT * FROM workflow_node_runs WHERE mission_id=? AND node_id=? ORDER BY attempt_no DESC LIMIT 1", mid, nid)
	if e != nil {
		return nil, e
	}
	attempt := flowInt(p["attempt_no"])
	if row == nil || attempt < 1 || num(row["attempt_no"]) != attempt {
		return nil, fail("STALE_NODE_ATTEMPT", "节点尝试次数已经变化。")
	}
	var probe Obj
	route, comment := "", str(p["comment"])
	switch method {
	case "confirm_workflow_checkpoint":
		if row["status"] != "awaiting_human" {
			return nil, fail("NODE_NOT_AWAITING_HUMAN", "节点当前不在等待确认。")
		}
		if action == "abort" {
			return s.cancelFlow(r, &taskstate.Checkpoint{ID: nid, Attempt: int64(attempt)})
		}
		if action != "continue" && action != "rework" {
			return nil, fail("INVALID_CHECKPOINT_ACTION", "请选择继续、重做或终止。")
		}
		route = action
		if action == "continue" && flowWrite(r.graph.specs[nid]) && str(row["candidate_id"]) != "" {
			if e = s.checkGates(mid, str(row["candidate_id"])); e != nil {
				return nil, e
			}
		}
	case "resume_workflow_quota_node":
		if row["status"] != "awaiting_human" || row["error_code"] != "PROVIDER_QUOTA_EXHAUSTED" {
			return nil, fail("NODE_NOT_QUOTA_PAUSED", "节点并未因额度暂停。")
		}
		if x, ok := p["clear_cooldown"]; ok {
			if _, ok := x.(bool); !ok {
				return nil, fail("INVALID_PARAMS", "清除冷却的参数无效。")
			}
		}
		route = "quota"
		if p["clear_cooldown"] == true {
			route = "clear_quota"
		}
	case "recover_workflow_write_node":
		if row["status"] != "paused_unknown" || !flowWrite(r.graph.specs[nid]) || p["human_confirmed_native_dialog"] != true {
			return nil, fail("INVALID_RECOVERY_STATE", "写入节点需要本机确认。")
		}
		if action == "abort" {
			return s.cancelFlow(r, nil)
		}
		probe = s.flowProbe(ctx, mid, nid, attempt, row)
		if !slices.Contains(arr(probe["available_actions"]), any(action)) {
			return nil, fail("INVALID_RECOVERY_STATE", "工作树状态已变化，请重新检查。")
		}
		prior := decode(str(row["conflict_info_json"]))
		if action != "retry_clean" && (prior["probe_state"] != probe["probe_state"] || prior["head_sha"] != probe["head_sha"] || prior["status_hash"] != nil && prior["status_hash"] != probe["status_hash"]) {
			return nil, fail("INVALID_RECOVERY_STATE", "工作树状态已变化，请重新检查。")
		}
		route = action
		comment = jsonText(probe)
	case "resolve_workflow_conflict":
		if row["status"] != "paused_conflict" {
			return nil, fail("INVALID_RECOVERY_STATE", "节点没有待解决的冲突。")
		}
		if action == "abort_node" {
			return s.cancelFlow(r, nil)
		}
		if action != "pick_candidate" || !slices.Contains(viewArray(row["parent_candidate_ids_json"]), p["candidate_id"]) {
			return nil, fail("INVALID_CANDIDATE", "候选不属于本次冲突。")
		}
		route = "pick_candidate"
		comment = str(p["candidate_id"])
	}
	if e = r.resume(m, nid, attempt, route, comment, probe); e != nil {
		return nil, e
	}
	return s.detail(mid)
}

func (s *Server) cancelFlow(r *flowRun, checkpoint *taskstate.Checkpoint) (Obj, error) {
	e := s.tx(func(db *storedb.DB) error {
		result, e := (taskstate.Task{ID: r.mid, Now: now(), Generation: int64(r.gen)}).Cancel(db, "ABORTED_BY_USER", checkpoint)
		if e != nil {
			return e
		}
		if result.Code != "cancelled" {
			return fail("STALE_MISSION_GENERATION", "任务已更新。")
		}
		_, e = db.Execute("UPDATE approvals SET status='cancelled',decided_by='cancellation_guard',dispatch_state='revoked',decided_at=? WHERE mission_id=? AND status='pending'", now(), r.mid)
		return e
	})
	if e != nil {
		return nil, e
	}
	s.stop(r.mid)
	s.flowEvent(r.mid, "", "workflow_run_cancelled", Obj{"status": "cancelled"})
	return s.notify(r.mid)
}

func (r *flowRun) checkpoint(db *storedb.DB, latest map[string]Obj, nid string, action string, m Obj) (consent.Decision, error) {
	row := latest[nid]
	nodes := make(map[string]consent.Node, len(r.graph.specs))
	for k, n := range r.graph.specs {
		nodes[k] = consent.Node{
			Kind: str(n["kind"]), Mode: str(n["execution_mode"]), Review: str(n["review_target"]),
			Rework: str(n["rework_target_node_id"]), Status: str(latest[k]["status"]), Children: r.graph.children[k],
		}
	}
	var origin string
	if cid := str(row["candidate_id"]); cid != "" {
		owners, e := db.Execute("SELECT node_id FROM workflow_candidates WHERE mission_id=? AND candidate_id=?", r.mid, cid)
		if e != nil {
			return consent.Decision{}, e
		}
		if len(owners.Rows) == 1 {
			origin = str(owners.Rows[0][0])
		}
	}
	attempt, _ := row["attempt_no"].(int64)
	decision := (consent.Checkpoint{
		Action: action, Node: nid, Nodes: nodes, Generation: int64(r.gen), ExpectedGeneration: int64(r.gen),
		Attempt: attempt, ExpectedAttempt: attempt, Workflow: str(m["status"]), Pause: str(m["pause_reason"]),
		Failure: str(row["error_code"]), Verdict: str(row["review_verdict"]), CandidateNode: origin,
	}).Route()
	if code := decision.Code; code != "" {
		return consent.Decision{}, fail(code, "当前节点不能执行此操作，请检查审阅结果和暂停原因。")
	}
	return decision, nil
}

func (r *flowRun) resume(m Obj, nid string, attempt int, route, comment string, probe Obj) error {
	s, mid := r.s, r.mid
	if err := s.verifyPolicy(mid); err != nil {
		return err
	}
	if m["target_branch"] != s.branch {
		return fail("WORKSPACE_MISMATCH", "任务分支已变化。")
	}
	e := s.tx(func(db *storedb.DB) error {
		// A probe or gate may have waited on Git. Reuse the parsed graph only if its
		// complete source and binding still match inside the write transaction.
		rows, e := flowRows(db, flowBindingSQL, mid, s.repo, s.common)
		if e != nil {
			return e
		}
		if len(rows) != 1 || num(rows[0]["owner_generation"]) != r.gen {
			return fail("STALE_MISSION_GENERATION", "任务已更新。")
		}
		for _, key := range []string{"snapshot_json", "snapshot_sha256", "goal", "target_branch", "base_commit_sha", "max_concurrency"} {
			if !reflect.DeepEqual(rows[0][key], m[key]) {
				return fail("WORKFLOW_SNAPSHOT_CHANGED", "工作流快照已变化。")
			}
		}
		m = rows[0]
		if e = s.flowOwnerCheck(m, false); e != nil {
			return e
		}
		latest, e := flowLatest(db, mid)
		if e != nil {
			return e
		}
		row := latest[nid]
		if row == nil || num(row["attempt_no"]) != attempt {
			return fail("STALE_NODE_ATTEMPT", "节点已变化。")
		}
		target := nid
		state := "awaiting_human"
		switch route {
		case "continue", "rework":
			decision, e := r.checkpoint(db, latest, nid, route, m)
			if e != nil {
				return e
			}
			route = decision.Route
			if t := decision.Target; t != "" {
				target = t
			}
			if route == "complete" && (strings.HasPrefix(str(row["error_code"]), "POLICY_") || row["error_code"] == "PROJECT_POLICY_INACTIVE") {
				route = "retry_model"
			}
		case "quota", "clear_quota":
			if row["error_code"] != "PROVIDER_QUOTA_EXHAUSTED" {
				return fail("NODE_NOT_QUOTA_PAUSED", "额度暂停状态已改变。")
			}
		case "retry_clean", "adopt_committed_candidate", "commit_and_continue":
			state = "paused_unknown"
		case "pick_candidate":
			state = "paused_conflict"
		case "gated":
			if row["status"] == "awaiting_approval" {
				state = "awaiting_approval"
			}
			route = "complete"
		default:
			return fail("INVALID_RECOVERY_STATE", "无效恢复操作。")
		}
		if row["status"] != state {
			return fail("INVALID_RECOVERY_STATE", "节点已离开暂停状态。")
		}
		if e = r.claim(db, m); e != nil {
			return e
		}
		switch route {
		case "rework", "retry_write", "retry_model", "retry_review", "retry_clean", "pick_candidate":
			if route == "pick_candidate" {
				e = flowInsertNode(db, mid, r.graph.specs[nid], attempt+1, Obj{"picked_candidate_id": comment, "dispatch_kind": "manual"})
			} else {
				e = r.rework(db, latest, target, "manual", str(row["output_text"])+"\n"+comment)
			}
		case "complete":
			e = (nodeAttempt{db, row}).completeCheckpoint()
		case "quota", "clear_quota":
			e = flowResumeQuota(db, row, route == "clear_quota")
		case "adopt_committed_candidate", "commit_and_continue":
			e = (nodeAttempt{db, row}).resumeWriter(probe, route)
		default:
			return fail("INVALID_RECOVERY_STATE", "无效恢复操作。")
		}
		if e != nil {
			return e
		}
		return flowStatus(db, mid, r.gen, "running", "")
	})
	if e != nil {
		return e
	}
	s.flowEvent(mid, nid, "workflow_checkpoint_resolved", Obj{"action": route, "attempt_no": attempt, "comment": viewClip(comment, 1000)})
	return s.launchFlow(mid, r.gen)
}

// Probe Git outside the write transaction. Apply the observation only to the
// same interrupted attempt, then transfer ownership with the generation fence.
func (r *flowRun) reconcile(ctx context.Context, m Obj) error {
	s := r.s
	if m["target_branch"] != s.branch {
		return fail("WORKSPACE_MISMATCH", "分支已变化。")
	}
	rows, e := s.rows(flowLatestSQL, r.mid, r.mid)
	if e != nil {
		return e
	}
	probes := map[string]Obj{}
	for _, row := range rows {
		nid := str(row["node_id"])
		if (row["status"] == "running" || row["status"] == "paused_unknown") && flowWrite(r.graph.specs[nid]) {
			probes[nid] = s.flowProbe(ctx, r.mid, nid, num(row["attempt_no"]), row)
		}
	}
	e = s.tx(func(db *storedb.DB) error {
		if e := r.claim(db, m); e != nil {
			return e
		}
		for _, row := range rows {
			nid := str(row["node_id"])
			probe := probes[nid]
			if probe == nil && row["status"] != "running" {
				continue
			}
			e = (nodeAttempt{db, row}).reconcile(probe)
			if e != nil {
				return e
			}
		}
		return flowStatus(db, r.mid, r.gen, "running", "")
	})
	if e != nil {
		return e
	}
	return s.launchFlow(r.mid, r.gen)
}
