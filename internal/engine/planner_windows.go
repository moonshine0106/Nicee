package engine

import (
	"context"
	"fmt"
	"strings"
	"time"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/storedb"
)

func (s *Server) generateFlow(ctx context.Context, p Obj, models []Obj, fallback Obj) (Obj, error) {
	if s.mock {
		fallback["source"] = "on_demand_generated"
		return Obj{"ok": true, "decision": fallback, "calls_used": 0, "max_calls": 2}, nil
	}
	head, err := s.flowHead(ctx)
	if err != nil {
		return nil, err
	}
	mid, ts := id("planner_"), now()
	err = s.exec(`INSERT INTO missions(mission_id,title,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,created_at,updated_at)
 VALUES(?,'按需规划',?,?,?,?,?,'planner_scope','{}',?,?)`, mid, flowGoal(p), s.repo, s.common, s.branch, head, ts, ts)
	if err != nil {
		return nil, err
	}
	if err = s.register(mid, 1); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 55*time.Second)
	defer cancel()
	dir, cleanup, err := s.nodeDir(ctx, mid, "__planner__", 1, false, head)
	if err != nil {
		return nil, err
	}
	defer cleanup()
	prompt := fmt.Sprintf("只规划工作流，不改文件。依据任务目标生成一个合法无环图，仅返回 JSON，不增加外部命令。保持样例中的写入权限、交付方式与代码终审约束。每个节点选择给定模型，保留节点类型和字段格式，最多 12 个节点。\n可选模型 %s\n样例 %s\n用户目标 %s", jsonText(models), jsonText(fallback["workflow"]), flowGoal(p))
	calls := 0
	for calls < 2 && ctx.Err() == nil {
		calls++
		started := time.Now()
		text, usage, e := s.runModel(ctx, mid, "__planner__", 1, models[0], dir, prompt, true, func(string) {})
		if te := s.flowTelemetry(mid, "__planner__", "", 1, calls, models[0], usage, started, e); te != nil {
			return nil, te
		}
		if e != nil {
			err = e
			break
		}
		graph := flowObject(text)
		if wrapped := obj(graph["workflow"]); wrapped != nil {
			graph = wrapped
		}
		g, e := parseFlowGraph(graph, p["allow_write"] != false, false)
		if e == nil {
			if graph["delivery_mode"] != obj(fallback["workflow"])["delivery_mode"] || len(g.order) > 12 || p["allow_write"] != false && len(g.writers) == 0 {
				e = fail("WORKFLOW_POLICY_VIOLATION", "规划结果不符合交付要求。")
			}
			for _, n := range g.specs {
				valid := false
				for _, m := range models {
					if m["provider"] == obj(n["model"])["provider"] && m["native_model"] == obj(n["model"])["native_model"] {
						valid = true
					}
				}
				if !valid {
					e = fail("INVALID_NODE_MODEL", "规划包含未提供的模型。")
				}
			}
			if e == nil {
				e = g.enforceReview()
			}
		}
		if e == nil {
			fallback["template_id"] = "generated"
			fallback["source"] = "on_demand_generated"
			fallback["workflow"] = graph
			fallback["estimated_calls"] = len(g.order)
			fallback["estimated_node_count"] = len(g.order)
			fallback["planner_calls_used"] = calls
			return Obj{"ok": true, "decision": fallback, "calls_used": calls, "max_calls": 2}, nil
		}
		err = e
		prompt += "\n上次结果无效，请修正并仅返回完整 JSON。" + e.Error()
	}
	return Obj{"ok": false, "fallback_decision": fallback, "calls_used": calls, "max_calls": 2, "requires_human": true,
		"error_code": errorCode(err), "error_message": "未生成可安全执行的工作流，请检查模板后确认。"}, nil
}
func (g *flowGraph) reworkLimits(mode string, automatic bool) Obj {
	reviews, tests, total := 2, 2, 3
	switch mode {
	case "light":
		reviews, tests, total = 1, 1, 2
	case "strict":
		reviews, tests, total = 3, 2, 4
	}
	available := 0
	canTest := false
	for _, n := range g.specs {
		if flowWrite(n) && n["gate_policy"] != "defer" {
			canTest = true
		}
		if n["kind"] != "review" || n["auto_rework"] == false || (str(n["rework_target_node_id"]) == "" && !(automatic && n["review_target"] == "candidate_diff")) {
			continue
		}
		cap := reviews
		if n["max_rework_rounds"] != nil {
			cap = min(cap, num(n["max_rework_rounds"]))
		}
		available += cap
	}
	if !canTest || !automatic {
		tests = 0
	}
	return Obj{"review": min(reviews, available), "candidate": reviews, "test": tests, "total": min(total, tests+available)}
}

func (g *flowGraph) enforceReview() error {
	for _, w := range g.writers {
		covered := false
		for child := range g.descendants(w) {
			if g.specs[child]["review_target"] == "candidate_diff" || flowWrite(g.specs[child]) && g.specs[child]["candidate_source_policy"] != "base" {
				covered = true
				break
			}
		}
		if !covered {
			return fail("WORKFLOW_POLICY_VIOLATION", "最终写入节点需要下游代码审阅。")
		}
	}
	return nil
}

func (s *Server) flowContinue(ctx context.Context, p Obj) (Obj, error) {
	mid := str(p["mission_id"])
	choice := obj(p["iteration"])
	parent, m, e := s.loadFlow(mid)
	if e != nil {
		return nil, e
	}
	if flowInt(p["owner_generation"]) != parent.gen {
		return nil, fail("STALE_MISSION_GENERATION", "原任务已更新。")
	}
	proposal, e := s.previewIteration(ctx, p)
	if e != nil {
		return nil, e
	}
	if p["iteration"] != nil && choice["token"] != proposal["token"] {
		return nil, fail("ITERATION_CHANGED", "续作来源或要求已更新，请重新预览。")
	}
	route := str(choice["route"])
	if route == "auto" || route == "" {
		route = str(proposal["recommended"])
	}
	valid := false
	for _, o := range arr(proposal["options"]) {
		if obj(o)["id"] == route {
			valid = true
		}
	}
	if !valid {
		return nil, fail("ITERATION_ROUTE_UNAVAILABLE", "此版本不支持所选续作路线。")
	}
	graph := obj(parent.snap["workflow"])
	proposal["route"] = route
	proposal["template"] = graph
	if route != "original" {
		models := []Obj{}
		seen := map[string]bool{}
		for _, k := range parent.graph.order {
			model := obj(parent.graph.specs[k]["model"])
			provider := str(model["provider"])
			if !seen[provider] {
				seen[provider] = true
				models = append(models, model)
			}
		}
		graph = flowTemplate(route, models, false)
	}
	if !approval.ValidGates(str(m["gate_commands_json"]), str(m["gate_commands_sha256"])) {
		return nil, fail("GATE_COMMANDS_CHANGED", "冻结验收命令已改变。")
	}
	commands := viewArray(m["gate_commands_json"])
	request := strings.TrimSpace(str(p["request"]))
	launch := Obj{"parent_mission_id": mid, "wish_text": request, "goal": request, "workflow": graph, "workflow_source": "auto_route",
		"gate_commands": commands, "gate_mode": parent.snap["gate_mode"], "gate_source": parent.snap["gate_source"], "allow_write": parent.snap["allow_write"],
		"max_concurrency": parent.limit, "competition_confirmed": p["competition_confirmed"], "project_policy_id": parent.snap["project_policy_id"]}
	return s.flowCreate(ctx, launch, proposal)
}

func (s *Server) flowRequirement(p Obj) (Obj, error) {
	mid, target, text := str(p["mission_id"]), str(p["node_id"]), strings.TrimSpace(str(p["request"]))
	if text == "" || len([]rune(text)) > 2000 {
		return nil, fail("INVALID_ARGS", "追加要求应为 1 到 2000 字。")
	}
	r, _, e := s.loadFlow(mid)
	if e != nil {
		return nil, e
	}
	if r.gen != flowInt(p["owner_generation"]) {
		return nil, fail("STALE_MISSION_GENERATION", "任务已更新。")
	}
	if !flowWrite(r.graph.specs[target]) {
		return nil, fail("INVALID_CHANGE_TARGET", "只能向写入节点追加要求。")
	}
	e = s.tx(func(db *storedb.DB) error {
		if err := r.guard(db); err != nil {
			return err
		}
		current, e := flowLatest(db, mid)
		if e != nil {
			return e
		}
		n := current[target]
		attempt := num(n["attempt_no"])
		switch n["status"] {
		case "running", "completed":
			attempt++
		case "ready", "pending":
			if n["candidate_id"] != nil {
				attempt++
			}
		default:
			return fail("WORKFLOW_NOT_RUNNING", "该节点已暂停，请先处理暂停原因。")
		}
		count, e := db.Execute("SELECT coalesce(sum(length(request)),0) FROM workflow_requirements WHERE mission_id=?", mid)
		if e != nil {
			return e
		}
		if num(count.Rows[0][0])+len([]rune(text)) > 12000 {
			return fail("INVALID_ARGS", "追加要求过长。")
		}
		_, e = db.Execute("INSERT INTO workflow_requirements(mission_id,node_id,attempt_no,request) VALUES(?,?,?,?)", mid, target, attempt, text)
		return e
	})
	if e != nil {
		return nil, e
	}
	return s.detail(mid)
}

// Retire and replace a branch in one transaction. Running siblings retain
// their original attempt and are never silently assigned a new prompt.
func (r *flowRun) rework(db *storedb.DB, latest map[string]Obj, target, kind, feedback string) error {
	affected := r.graph.descendants(target)
	affected[target] = true
	for _, k := range r.graph.order {
		if !affected[k] {
			continue
		}
		row := latest[k]
		if row["status"] == "pending" && k != target {
			continue
		}
		if row["status"] == "running" {
			return fail("NODE_BUSY", "请等待正在运行的节点完成。")
		}
		info := Obj{}
		if k == target {
			info = Obj{"feedback": flowTrim(feedback, 6000), "dispatch_kind": kind}
			if row["candidate_id"] != nil && flowWrite(r.graph.specs[k]) {
				info["picked_candidate_id"] = row["candidate_id"]
			}
		}
		if e := flowInsertNode(db, r.mid, r.graph.specs[k], num(row["attempt_no"])+1, info); e != nil {
			return e
		}
	}
	return nil
}
func (r *flowRun) changes(db *storedb.DB, latest map[string]Obj, active map[string]bool) error {
	rows, e := flowRows(db, "SELECT node_id,max(attempt_no) AS attempt FROM workflow_requirements WHERE mission_id=? GROUP BY node_id ORDER BY MIN(seq)", r.mid)
	if e != nil {
		return e
	}
	for _, req := range rows {
		target := str(req["node_id"])
		row := latest[target]
		if row["status"] != "completed" || num(row["attempt_no"]) >= num(req["attempt"]) {
			continue
		}
		busy := active[target]
		for k := range r.graph.descendants(target) {
			if active[k] || latest[k]["status"] == "running" {
				busy = true
			}
		}
		if busy {
			continue
		}
		if e = r.rework(db, latest, target, "requirement", "请继续处理追加要求。"); e != nil {
			return e
		}
		next, e := flowLatest(db, r.mid)
		if e != nil {
			return e
		}
		for k, v := range next {
			latest[k] = v
		}
	}
	return nil
}
