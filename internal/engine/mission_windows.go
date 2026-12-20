package engine

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"os"
	"slices"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/queue"
	"nice.studio/mygo/internal/storedb"
)

func flowInt(x any) int {
	switch x.(type) {
	case int, int64, float64, json.Number:
		return num(x)
	}
	return 0
}
func flowTrim(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	r := []rune(text)
	return string(r[:min(limit, len(r))])
}
func flowInputs(raw any, g *flowGraph) ([]Obj, Obj, error) {
	docs := arr(raw)
	invalid := fail("INVALID_ATTACHMENT", "附件须为有效的 UTF-8 文本、PNG 或 JPEG，最多 4 个，共 480 KB、32000 字。")
	if raw != nil && docs == nil || len(docs) > 4 {
		return nil, nil, invalid
	}
	if len(docs) == 0 {
		return nil, nil, nil
	}
	files, manifest := []Obj{}, []Obj{}
	total, chars := 0, 0
	visual := false
	for _, v := range docs {
		d := obj(v)
		name, mime, data := str(d["name"]), str(d["mime"]), str(d["data"])
		if name == "" || strings.ContainsAny(name, "/\\\r\n\x00") || utf8.RuneCountInString(name) > 180 || len(data) > 640000 || strings.ContainsAny(data, "\r\n") {
			return nil, nil, invalid
		}
		b, err := base64.StdEncoding.Strict().DecodeString(data)
		total += len(b)
		if err != nil || len(b) == 0 || total > 480000 {
			return nil, nil, invalid
		}
		switch mime {
		case "text/plain":
			data = strings.TrimPrefix(string(b), "\ufeff")
			chars += utf8.RuneCountInString(data)
			if !utf8.ValidString(data) || strings.ContainsRune(data, 0) || strings.TrimSpace(data) == "" || chars > 32000 {
				return nil, nil, invalid
			}
			data = viewScrub(data)
		case "image/jpeg", "image/png":
			if (mime == "image/jpeg" && !bytes.HasPrefix(b, []byte{0xff, 0xd8, 0xff})) || (mime == "image/png" && !bytes.HasPrefix(b, []byte("\x89PNG\r\n\x1a\n"))) {
				return nil, nil, invalid
			}
			visual = true
		default:
			return nil, nil, invalid
		}
		hash := digest(string(b))
		files = append(files, Obj{"name": name, "mime": mime, "sha256": hash, "data": data})
		meta := Obj{"name": name, "mime": mime, "sha256": hash}
		if mime == "text/plain" {
			meta["content_sha256"] = digest(data)
		}
		manifest = append(manifest, meta)
	}
	reader := ""
	score := -1
	for _, k := range g.order {
		n := g.specs[k]
		provider := obj(n["model"])["provider"]
		if n["kind"] != "plan" && n["kind"] != "execute" || visual && provider != "codex" && provider != "antigravity" {
			continue
		}
		down := g.descendants(k)
		down[k] = true
		if len(down) > score && !slices.ContainsFunc(g.writers, func(w string) bool { return !down[w] }) {
			reader = k
			score = len(down)
		}
	}
	if reader == "" {
		return nil, nil, fail("ATTACHMENT_UNREADABLE", "请配置能读取附件的共同上游节点。图片需要支持看图的模型。")
	}
	return files, Obj{"reader": reader, "visual": visual, "files": manifest}, nil
}

func flowRows(db *storedb.DB, q string, args ...any) ([]Obj, error) {
	r, e := db.Execute(q, args...)
	if e != nil {
		return nil, e
	}
	out := make([]Obj, 0, len(r.Rows))
	for _, row := range r.Rows {
		x := Obj{}
		for i, k := range r.Columns {
			x[k] = row[i]
		}
		out = append(out, x)
	}
	return out, nil
}
func flowWriteOne(db *storedb.DB, q string, args ...any) error {
	r, e := db.Execute(q, args...)
	if e != nil {
		return e
	}
	if r.RowCount != 1 {
		return fail("STALE_MISSION_GENERATION", "任务或节点状态已变更，请刷新。")
	}
	return nil
}
func flowInsertNode(db *storedb.DB, mid string, n Obj, attempt int, info Obj) error {
	model := obj(n["model"])
	if info == nil {
		info = Obj{}
	}
	_, err := db.Execute(`INSERT INTO workflow_node_runs
 (id,mission_id,node_id,kind,title,attempt_no,status,provider,native_model,reasoning_level,conflict_info_json)
 VALUES (?,?,?,?,?,?,'pending',?,?,?,?)`, id("wnr_"), mid, n["node_id"], n["kind"], n["title"], attempt, model["provider"], model["native_model"], str(model["reasoning_level"]), jsonText(info))
	return err
}
func flowQueue(db *storedb.DB, common string) ([]Obj, error) {
	return flowRows(db, `SELECT w.rowid AS seq,w.mission_id,w.status,m.title,
 json_extract(w.snapshot_json,'$.after') AS after,
 json_extract(w.snapshot_json,'$.iteration.source.mission_id') AS source,
 json_extract(w.snapshot_json,'$.workflow.delivery_mode') AS delivery,
 EXISTS(SELECT 1 FROM workflow_candidates c WHERE c.mission_id=w.mission_id AND c.status='ready_to_merge') AS review_ready
 FROM workflow_runs w JOIN missions m USING(mission_id) WHERE m.repo_common_dir=? ORDER BY w.rowid`, common)
}

func (s *Server) flowHead(ctx context.Context) (string, error) {
	branch, err := s.git(ctx, s.repo, "symbolic-ref", "--short", "HEAD")
	if err != nil || branch != s.branch {
		return "", fail("TARGET_BRANCH_CHANGED", "当前分支已经变化，请重新打开项目。")
	}
	return s.git(ctx, s.repo, "rev-parse", "--verify", "refs/heads/"+s.branch+"^{commit}")
}
func (s *Server) flowCreate(ctx context.Context, p, iteration Obj) (Obj, error) {
	goal := flowGoal(p)
	if goal == "" || utf8.RuneCountInString(goal) > 16000 {
		return nil, fail("INVALID_PARAMS", "请输入 1 到 16000 字的任务。")
	}
	if !s.mock && (p["mock_mode"] == true || os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0") {
		return nil, fail("LIVE_MODELS_DISABLED", "真实模型调用已关闭。")
	}
	if p["allow_write"] != nil {
		if _, ok := p["allow_write"].(bool); !ok {
			return nil, fail("INVALID_PARAMS", "写入选项无效。")
		}
	}
	limit := 2
	if x, ok := p["max_concurrency"]; ok {
		limit = flowInt(x)
	}
	if limit < 1 || limit > 4 {
		return nil, fail("INVALID_PARAMS", "并发数应为 1 到 4。")
	}
	graph := obj(p["workflow"])
	if graph == nil {
		if p["workflow"] != nil {
			return nil, fail("INVALID_WORKFLOW_GRAPH", "工作流必须是对象。")
		}
		models, e := s.flowModels(ctx)
		if e != nil {
			return nil, e
		}
		graph = obj(flowRoute(p, models)["workflow"])
		if stages := obj(p["stage_models"]); len(stages) > 0 {
			graph = flowTemplate("deep", models, p["pause_after_plan_approved"] == true)
			for i, x := range arr(graph["nodes"]) {
				if m := obj(stages[string(rune('1'+i))]); m != nil {
					obj(x)["model"] = m
				}
			}
		}
	}
	if p["review_mode"] != nil {
		graph["review_mode"] = p["review_mode"]
	}
	if graph["delivery_mode"] == nil {
		graph["delivery_mode"] = "candidate"
	}
	g, err := parseFlowGraph(graph, p["allow_write"] != false, s.mock)
	if err != nil {
		return nil, err
	}
	if graph["delivery_mode"] == "confirm" || graph["delivery_mode"] == "competition" || p["enforce_generated_policy"] == true {
		if err = g.enforceReview(); err != nil {
			return nil, err
		}
	}
	if graph["delivery_mode"] == "competition" && !s.mock && p["competition_confirmed"] != true {
		return nil, fail("NATIVE_AUTH_REQUIRED", "双方案需要确认。")
	}
	if p["pause_after_plan_approved"] == true && len(g.writers) > 0 {
		for _, w := range g.writers {
			found := false
			for k, n := range g.specs {
				if n["kind"] == "plan" && g.descendants(k)[w] {
					n["pause_after_complete"] = true
					found = true
				}
			}
			if !found {
				return nil, fail("PAUSE_AFTER_PLAN_NODE_MISSING", "写入前需要规划检查点。")
			}
		}
	}
	files, manifest, err := flowInputs(p["attachments"], g)
	if err != nil {
		return nil, err
	}
	gates, hash, err := normalizeGates(p["gate_commands"])
	if err != nil {
		return nil, err
	}
	source := str(p["gate_source"])
	if source == "" {
		source = "manual"
	}
	mode := str(p["gate_mode"])
	if mode == "" {
		mode = "local"
	}
	if mode != "local" && mode != "strict_offline" || source != "manual" && source != "auto" || source == "auto" && len(gates) > 0 {
		return nil, fail("INVALID_PARAMS", "无效的验收配置。")
	}
	if s.mock {
		if len(gates) > 0 && (len(gates) != 1 || jsonText(obj(gates[0])["argv"]) != `["nice:check-demo"]`) {
			return nil, fail("INVALID_GATE_COMMANDS", "离线演示仅支持内置验收。")
		}
		if len(g.writers) > 0 && len(gates) == 0 {
			source = "manual"
			gates, hash, err = normalizeGates([][]string{{"nice:check-demo"}})
			if err != nil {
				return nil, err
			}
		}
	} else {
		if len(g.writers) > 0 && source == "manual" && len(gates) == 0 {
			return nil, fail("LIVE_GATE_REQUIRED", "写入任务需要选择验收方式。")
		}
		if len(gates) > 0 && iteration == nil && p["gate_commands_confirmed_native_dialog"] != true && !(len(gates) == 1 && jsonText(obj(gates[0])["argv"]) == `["nice:check-web"]`) {
			return nil, fail("NATIVE_AUTH_REQUIRED", "自定义命令需要本机确认。")
		}
	}
	head, err := s.flowHead(ctx)
	if err != nil {
		return nil, err
	}
	if iteration != nil && iteration["target_sha"] != head {
		return nil, fail("ITERATION_CHANGED", "目标分支已更新。")
	}
	notes, e := s.notes()
	if e != nil {
		return nil, e
	}
	mid, ts := id("msn_"), now()
	title := strings.TrimSpace(str(p["title"]))
	if title == "" {
		title = flowTrim(goal, 72)
	}
	snap := Obj{"workflow": graph, "goal": goal, "target_branch": s.branch, "base_commit_sha": head, "project_notes": notes,
		"gate_commands": gates, "gate_commands_sha256": hash, "gate_source": source, "gate_mode": mode, "mock_mode": s.mock,
		"workflow_source": p["workflow_source"], "require_acceptance": true, "allow_write": p["allow_write"] != false,
		"auto_rework": p["workflow_source"] == "auto_route" || p["workflow_source"] == "generated", "auto_delivery": false,
		"change_targets": g.writers, "declared_protected_paths": p["declared_protected_paths"], "web_acceptance": true,
		"review_pool": []any{}}
	snap["rework_limits"] = g.reworkLimits(str(graph["review_mode"]), snap["auto_rework"] == true)
	if manifest != nil {
		snap["inputs"] = manifest
	}
	if s.mock {
		snap["mock_scenario"] = p["mock_scenario"]
	}
	parent, origin := "", ""
	if iteration != nil {
		parent = str(p["parent_mission_id"])
		origin = str(obj(iteration["source"])["mission_id"])
		snap["parent_mission_id"] = parent
		snap["wish_text"] = p["wish_text"]
		snap["iteration"] = iteration
	}
	if policyID := str(p["project_policy_id"]); policyID != "" {
		policy, err := s.activePolicy()
		if err != nil {
			return nil, err
		}
		if policy == nil || policy["policy_id"] != policyID || policy["target_branch"] != s.branch || policy["frozen_gate_commands_sha256"] != hash {
			return nil, fail("POLICY_CHANGED", "项目授权已发生变化，请重新确认。")
		}
		limit = min(limit, num(policy["max_concurrency"]))
		if limit < 1 {
			return nil, fail("POLICY_CHANGED", "授权并发数无效。")
		}
		snap["project_policy_id"] = policyID
		snap["project_policy_version_sha256"] = policy["policy_version_sha256"]
		snap["project_policy_max_calls"] = policy["max_calls_per_mission"]
		snap["project_policy_auto_merge_local"] = false
	}
	status := "running"
	err = s.tx(func(db *storedb.DB) error {
		runs, e := flowQueue(db, s.common)
		if e != nil {
			return e
		}
		out, e := queue.Handle("queue.tail", []byte(jsonText(Obj{"runs": runs, "parent": parent, "source": origin})))
		if e != nil {
			return e
		}
		tail := out.(map[string]string)
		if tail["code"] != "" {
			return fail(tail["code"], "之前的任务或候选版本仍在处理中。")
		}
		if tail["tail"] != "" {
			snap["after"] = tail["tail"]
			status = "queued"
			head = ""
			snap["base_commit_sha"] = ""
		}
		encoded := jsonText(snap)
		_, e = db.Execute(`INSERT INTO missions(mission_id,title,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,
 gate_commands_json,gate_commands_sha256,supervisor_pid,supervisor_create_time_ns,worker_pid,worker_create_time_ns,created_at,updated_at)
 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`, mid, title, goal, s.repo, s.common, s.branch, head, status, jsonText(flowStages(g)), jsonText(gates), hash, s.supervisorPID, s.supervisorTime, s.workerPID, s.workerTime, ts, ts)
		if e != nil {
			return e
		}
		_, e = db.Execute(`INSERT INTO workflow_runs(mission_id,snapshot_json,snapshot_sha256,max_concurrency,status,gate_commands_json,gate_commands_sha256,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)`, mid, encoded, digest(encoded), limit, status, jsonText(gates), hash, ts, ts)
		if e != nil {
			return e
		}
		for _, k := range g.order {
			if e = flowInsertNode(db, mid, g.specs[k], 1, nil); e != nil {
				return e
			}
		}
		if files != nil {
			_, e = db.Execute("INSERT INTO workflow_inputs(mission_id,files_json) VALUES(?,?)", mid, jsonText(files))
		}
		return e
	})
	if err != nil {
		return nil, err
	}
	if status == "running" {
		s.flowEvent(mid, "", "workflow_run_created", Obj{"node_count": len(g.order), "title": title})
		if err = s.launchFlow(mid, 1); err != nil {
			return nil, err
		}
	} else {
		s.flowEvent(mid, "", "workflow_queued", Obj{"after": snap["after"]})
	}
	return s.detail(mid)
}
func flowStages(g *flowGraph) Obj {
	stages := Obj{}
	for _, k := range g.order {
		n := g.specs[k]
		stage := "1"
		if n["kind"] == "review" {
			stage = "2"
			if n["review_target"] == "candidate_diff" {
				stage = "4"
			}
		} else if n["kind"] == "execute" {
			stage = "3"
		}
		stages[stage] = n["model"]
	}
	return stages
}
