package engine

import (
	"context"
	"fmt"
	"os"
	"sync/atomic"
	"time"

	"nice.studio/mygo/internal/orchestration"

	"nice.studio/mygo/internal/storedb"
)

func (s *Server) flow(ctx context.Context, method string, p Obj) (Obj, error) {
	s.count("workflow." + method)
	switch method {
	case "preview_workflow_route", "generate_workflow_dag":
		if goal := flowGoal(p); goal == "" || len([]rune(goal)) > 16000 {
			return nil, fail("INVALID_PARAMS", "请填写任务目标。")
		}
		models, e := s.flowModels(ctx)
		if e != nil {
			return nil, e
		}
		route := flowRoute(p, models)
		if method == "preview_workflow_route" {
			return Obj{"route": route, "auto_route_enabled": true}, nil
		}
		return s.generateFlow(ctx, p, models, route)
	case "start_mission":
		return s.flowCreate(ctx, p, nil)
	case "continue_wish":
		return s.flowContinue(ctx, p)
	case "add_requirement":
		return s.flowRequirement(p)
	case "advance_queue":
		mid := str(p["mission_id"])
		if mid == "" {
			return nil, fail("MISSION_NOT_FOUND", "未指定排队任务。")
		}
		if e := s.advanceFlow(ctx, mid); e != nil {
			return nil, e
		}
		return s.detail(mid)
	case "confirm_workflow_checkpoint", "recover_mission", "cancel_mission", "resume_workflow_quota_node", "recover_workflow_write_node", "resolve_workflow_conflict":
		return s.recoverFlow(ctx, method, p)
	default:
		return nil, fail("UNKNOWN_METHOD", "未知工作流操作。")
	}
}

func (s *Server) flowEvent(mid, nid, kind string, data Obj) error {
	if nid != "" {
		data["node_id"] = nid
	}
	summary := str(data["title"])
	if summary == "" {
		summary = str(data["message"])
	}
	return s.exec("INSERT INTO mission_events(mission_id,step_id,kind,summary,payload_json,ts) VALUES(?,?,?,?,?,?)", mid, nid, kind, viewClip(summary, 500), jsonText(data), now())
}

// Coalesce all parallel node deltas on the existing scheduler wake-up. A hint
// carries no model text. Pages remain the only source of speech for the feed.
func (r *flowRun) flushSpeech() {
	if !r.speechDirty.Swap(false) {
		return
	}
	row, err := r.s.one("SELECT seq FROM mission_events WHERE mission_id=? AND kind='stream_delta' ORDER BY seq DESC LIMIT 1", r.mid)
	if err != nil {
		r.speechDirty.Store(true)
		return
	}
	if row != nil {
		r.s.emit("speech_available", Obj{"workspace_handle": r.s.handle, "mission_handle": r.mid, "owner_generation": r.gen, "cursor": fmt.Sprint(row["seq"])})
	}
}

type flowRun struct {
	speechDirty atomic.Bool
	s           *Server
	mid         string
	gen, limit  int
	snap        Obj
	graph       *flowGraph
}

const flowBindingSQL = `SELECT m.*,w.snapshot_json,w.snapshot_sha256,w.max_concurrency,w.status AS workflow_status
 FROM missions m JOIN workflow_runs w USING(mission_id) WHERE m.mission_id=? AND m.repo_root=? COLLATE NOCASE AND m.repo_common_dir=? COLLATE NOCASE`

func (s *Server) loadFlow(mid string) (*flowRun, Obj, error) {
	row, e := s.one(flowBindingSQL, mid, s.repo, s.common)
	if e != nil {
		return nil, nil, e
	}
	if row == nil {
		return nil, nil, fail("WORKFLOW_RUN_NOT_FOUND", "未找到当前项目的工作流。")
	}
	raw := str(row["snapshot_json"])
	snap := decode(raw)
	if snap == nil || digest(raw) != row["snapshot_sha256"] || snap["goal"] != row["goal"] || snap["target_branch"] != row["target_branch"] || snap["base_commit_sha"] != row["base_commit_sha"] {
		return nil, nil, fail("WORKFLOW_SNAPSHOT_CHANGED", "工作流快照已变化。")
	}
	if mock := snap["mock_mode"] == true; mock != s.mock {
		return nil, nil, fail("LIVE_WORKFLOW_REQUIRED", "不能混用演示任务和真实任务。")
	}
	g, e := parseFlowGraph(obj(snap["workflow"]), snap["allow_write"] != false, s.mock)
	if e != nil {
		return nil, nil, e
	}
	return &flowRun{s: s, mid: mid, gen: num(row["owner_generation"]), limit: max(1, min(4, num(row["max_concurrency"]))), snap: snap, graph: g}, row, nil
}
func flowStatus(db *storedb.DB, mid string, gen int, status, reason string) error {
	at := now()
	if err := flowWriteOne(db, `UPDATE missions SET status=?,pause_reason=?,updated_at=? WHERE mission_id=? AND owner_generation=? AND status NOT IN ('completed','failed','cancelled')`, status, reason, at, mid, gen); err != nil {
		return err
	}
	return flowWriteOne(db, `UPDATE workflow_runs SET status=?,updated_at=? WHERE mission_id=? AND status NOT IN ('completed','failed','cancelled')`, status, at, mid)
}
func (s *Server) pauseFlow(mid string, gen int, reason string) {
	if s.tx(func(db *storedb.DB) error { return flowStatus(db, mid, gen, "paused_for_human", reason) }) == nil {
		s.flowEvent(mid, "", "workflow_run_paused_for_human", Obj{"pause_reason": reason})
		s.notify(mid)
	}
}
func (s *Server) launchFlow(mid string, gen int) error {
	if s.active(mid) {
		return nil
	}
	if err := s.register(mid, gen); err != nil {
		s.pauseFlow(mid, gen, "MANIFEST_UNAVAILABLE")
		return err
	}
	e := s.start(mid, func(ctx context.Context) {
		r, m, err := s.loadFlow(mid)
		if err == nil && (r.gen != gen || m["status"] != "running" || m["worker_pid"] != int64(s.workerPID) || num(m["worker_create_time_ns"]) != int(s.workerTime)) {
			return
		}
		if err == nil {
			err = r.run(ctx)
		}
		if err != nil && errorCode(err) != "STALE_MISSION_GENERATION" {
			reason := errorCode(err)
			if ctx.Err() != nil {
				reason = "WORKER_SHUTDOWN_PAUSED"
			}
			s.pauseFlow(mid, gen, reason)
		}
	})
	if errorCode(e) == "MISSION_ALREADY_RUNNING" {
		return nil
	}
	if e != nil {
		s.pauseFlow(mid, gen, "WORKER_SHUTDOWN_PAUSED")
	}
	return e
}

// The retiring job was removed from Server.running before this callback.
// A checkpoint which raced that removal is visible in SQLite even if its
// initial launch coalesced with the retiring job.
func (s *Server) flowIdle(mid string) {
	if mid != "" {
		row, e := s.one("SELECT owner_generation FROM missions WHERE mission_id=? AND status='running' AND worker_pid=? AND worker_create_time_ns=?", mid, s.workerPID, s.workerTime)
		if e != nil {
			return
		}
		if row != nil {
			_ = s.launchFlow(mid, num(row["owner_generation"]))
			return
		}
	}
	_ = s.advanceFlow(s.ctx, "")
}
func (s *Server) advanceFlow(ctx context.Context, explicit string) error {
	first, err := s.one(`SELECT m.mission_id,m.target_branch,m.owner_generation,w.snapshot_json,w.snapshot_sha256 FROM missions m JOIN workflow_runs w USING(mission_id)
 WHERE m.repo_common_dir=? AND w.status='queued' ORDER BY w.rowid LIMIT 1`, s.common)
	if err != nil {
		return err
	}
	mid := str(first["mission_id"])
	if explicit != "" && explicit != mid {
		return fail("QUEUE_ORDER", "请先处理队首任务。")
	}
	if first == nil {
		return nil
	}
	head, e := s.flowHead(ctx)
	if e != nil {
		return e
	}
	snap := decode(str(first["snapshot_json"]))
	if first["target_branch"] != s.branch || snap == nil || digest(str(first["snapshot_json"])) != first["snapshot_sha256"] {
		return fail("WORKFLOW_SNAPSHOT_CHANGED", "排队任务的分支或快照已改变。")
	}
	gen := num(first["owner_generation"]) + 1
	err = s.tx(func(db *storedb.DB) error {
		runs, e := flowQueue(db, s.common)
		if e != nil {
			return e
		}
		runs.ID, runs.Proceed = mid, explicit != ""
		ok, e := runs.Claimable()
		if e != nil {
			return e
		}
		if !ok {
			return fail("QUEUE_BLOCKED", "请先处理上一条任务。")
		}
		snap["base_commit_sha"] = head
		data := jsonText(snap)
		ts := now()
		if e = flowWriteOne(db, `UPDATE missions SET base_commit_sha=?,status='running',pause_reason='',updated_at=?,owner_generation=?,worker_pid=?,worker_create_time_ns=?,supervisor_pid=?,supervisor_create_time_ns=?,job_tree_cleaned=0
 WHERE mission_id=? AND status='queued' AND owner_generation=? AND repo_root=? COLLATE NOCASE`, head, ts, gen, s.workerPID, s.workerTime, s.supervisorPID, s.supervisorTime, mid, gen-1, s.repo); e != nil {
			return e
		}
		return flowWriteOne(db, "UPDATE workflow_runs SET status='running',snapshot_json=?,snapshot_sha256=?,updated_at=? WHERE mission_id=? AND status='queued' AND snapshot_sha256=?", data, digest(data), ts, mid, first["snapshot_sha256"])
	})
	if err != nil {
		return err
	}
	s.flowEvent(mid, "", "workflow_queue_started", Obj{"base_commit_sha": head, "after": snap["after"]})
	return s.launchFlow(mid, gen)
}

const flowLatestSQL = `SELECT n.* FROM workflow_node_runs n JOIN
 (SELECT node_id,MAX(attempt_no) AS a FROM workflow_node_runs WHERE mission_id=? GROUP BY node_id) latest
 ON latest.node_id=n.node_id AND latest.a=n.attempt_no WHERE n.mission_id=? ORDER BY n.rowid`

func flowLatest(db *storedb.DB, mid string) (map[string]Obj, error) {
	rows, err := flowRows(db, flowLatestSQL, mid, mid)
	if err != nil {
		return nil, err
	}
	byID := map[string]Obj{}
	for _, row := range rows {
		byID[str(row["node_id"])] = row
	}
	return byID, nil
}
func (r *flowRun) guard(db *storedb.DB) error {
	rows, e := db.Execute(`SELECT 1 FROM missions WHERE mission_id=? AND owner_generation=? AND status='running' AND pause_reason!='OWNER_TREE_EXIT_UNPROVEN' AND worker_pid=? AND worker_create_time_ns=?`, r.mid, r.gen, r.s.workerPID, r.s.workerTime)
	if e != nil {
		return e
	}
	if len(rows.Rows) != 1 {
		return fail("STALE_MISSION_GENERATION", "任务已暂停、终止或被接管。")
	}
	return nil
}

// guardedTx only applies to an owned, running workflow, never to recovery.
func (r *flowRun) guardedTx(fn func(*storedb.DB) error) error {
	return r.s.tx(func(db *storedb.DB) error {
		if err := r.guard(db); err != nil {
			return err
		}
		return fn(db)
	})
}

type flowJob struct {
	run       *flowRun
	nid       string
	attempt   int
	spec, row Obj
	latest    map[string]Obj
}

func (r *flowRun) batch(active map[string]bool) (jobs []*flowJob, status string, err error) {
	g := r.graph
	err = r.guardedTx(func(db *storedb.DB) error {
		latest, e := flowLatest(db, r.mid)
		if e != nil {
			return e
		}
		if len(latest) != len(g.order) {
			return fail("WORKFLOW_INCOMPLETE_NODES_REMAINING", "节点记录缺失。")
		}
		if e = r.changes(db, latest, active); e != nil {
			return e
		}
		reader := str(obj(r.snap["inputs"])["reader"])
		nodes := make([]orchestration.Node, 0, len(g.order))
		changed := false
		waiting := false
		for _, k := range g.order {
			row := latest[k]
			if row == nil {
				return fail("WORKFLOW_INCOMPLETE_NODES_REMAINING", "节点记录缺失。")
			}
			state := str(row["status"])
			if !active[k] && (state == "pending" || state == "ready") {
				eligible, blocked := true, false
				parents := g.parents[k]
				for _, pid := range parents {
					ps := latest[pid]["status"]
					if ps != "completed" || active[pid] {
						eligible = false
					}
					if ps == "failed" || ps == "blocked" {
						blocked = true
					}
				}
				if reader != "" && len(parents) == 0 && k != reader && !g.descendants(k)[reader] && latest[reader]["status"] != "completed" {
					eligible = false
				}
				if eligible && !blocked {
					wait, e := flowCooldown(db, row)
					if e != nil {
						return e
					}
					if wait {
						waiting = true
					}
					eligible = !wait && row["status"] == state
				}
				attempt := nodeAttempt{db, row}
				if blocked {
					if e = attempt.schedule("blocked"); e != nil {
						return e
					}
					changed = true
				} else if eligible && len(jobs)+len(active) < r.limit {
					if e = attempt.schedule("running"); e != nil {
						return e
					}
					jobs = append(jobs, &flowJob{r, k, num(row["attempt_no"]), g.specs[k], row, latest})
				} else if eligible && state == "pending" {
					if e = attempt.schedule("ready"); e != nil {
						return e
					}
				}
			}
			nodes = append(nodes, orchestration.Node{ID: k, Status: str(row["status"]), Attempt: flowInt(row["attempt_no"]), Error: str(row["error_code"])})
		}
		if len(jobs) > 0 || len(active) > 0 || changed {
			return nil
		}
		if waiting {
			status = "waiting"
			return nil
		}
		result, e := (orchestration.Snapshot{Nodes: nodes}).Finish()
		if e != nil {
			return e
		}
		status = result.Status
		reason := result.Reason
		if status == "verify_delivery" {
			status = "completed"
			for _, node := range nodes {
				if node.Status != "completed" {
					status = "paused_for_human"
					reason = "WORKFLOW_INCOMPLETE_NODES_REMAINING"
					break
				}
			}
		}
		return flowStatus(db, r.mid, r.gen, status, reason)
	})
	return
}

func (r *flowRun) run(root context.Context) error {
	ctx, cancel := context.WithCancel(root)
	type result struct {
		nid string
		err error
	}
	done := make(chan result, r.limit)
	active := map[string]bool{}
	defer r.flushSpeech()
	defer func() {
		cancel()
		for len(active) > 0 {
			x := <-done
			delete(active, x.nid)
		}
	}()
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		r.flushSpeech()
		jobs, status, err := r.batch(active)
		if err != nil {
			return err
		}
		if status != "" && status != "waiting" {
			r.s.flowEvent(r.mid, "", "workflow_run_"+status, Obj{"status": status})
			r.s.notify(r.mid)
			return nil
		}
		for _, job := range jobs {
			active[job.nid] = true
			go func() { done <- result{job.nid, job.execute(ctx)} }()
		}
		if len(jobs) > 0 {
			r.s.notify(r.mid)
		}
		if len(active) == 0 && status != "waiting" {
			continue
		}
		select {
		case x := <-done:
			delete(active, x.nid)
			if x.err != nil {
				return x.err
			}
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(400 * time.Millisecond):
			// A checkpoint or quota resume can become ready while a sibling runs.
		}
	}
}

func flowModelGuard(mock bool, snap Obj) error {
	if !mock && os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0" {
		return fail("LIVE_MODELS_DISABLED", "真实模型调用已关闭。")
	}
	if (snap["mock_mode"] == true) != mock {
		return fail("LIVE_WORKFLOW_REQUIRED", "工作流运行模式已变化。")
	}
	return nil
}
