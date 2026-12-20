package engine

import (
	"context"
	"os"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/modelpolicy"
	"nice.studio/mygo/internal/providers"
)

type flowGraph struct {
	order             []string
	specs             map[string]Obj
	parents, children map[string][]string
	writers           []string
}

var flowID = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)

func flowWrite(n Obj) bool { return n["kind"] == "execute" && n["execution_mode"] == "modify_code" }
func flowContains(hay string, words ...string) bool {
	for _, w := range words {
		if strings.Contains(hay, w) {
			return true
		}
	}
	return false
}

func (g *flowGraph) descendants(n string) map[string]bool {
	reached := map[string]bool{}
	todo := []string{n}
	for len(todo) > 0 {
		k := todo[0]
		todo = todo[1:]
		for _, kid := range g.children[k] {
			if !reached[kid] {
				reached[kid] = true
				todo = append(todo, kid)
			}
		}
	}
	return reached
}

// Validate both incoming graphs and snapshots reopened from earlier releases.
func parseFlowGraph(graph Obj, write, mock bool) (*flowGraph, error) {
	bad := func(reason string) (*flowGraph, error) { return nil, fail("INVALID_WORKFLOW_GRAPH", reason) }
	nodes, edges := arr(graph["nodes"]), arr(graph["edges"])
	if num(graph["format_version"]) != 2 || len(nodes) < 1 || len(nodes) > 32 || len(edges) > 96 {
		return bad("工作流格式或节点数量无效。")
	}
	if !slices.Contains([]string{"", "candidate", "confirm", "competition"}, str(graph["delivery_mode"])) {
		return bad("需要人工确认交付。")
	}
	if !slices.Contains([]string{"", "light", "standard", "strict"}, str(graph["review_mode"])) {
		return bad("无效审阅模式。")
	}
	g := &flowGraph{specs: map[string]Obj{}, parents: map[string][]string{}, children: map[string][]string{}}
	for _, v := range nodes {
		n := obj(v)
		k := str(n["node_id"])
		m := obj(n["model"])
		if !flowID.MatchString(k) || g.specs[k] != nil || strings.TrimSpace(str(n["title"])) == "" || utf8.RuneCountInString(str(n["instructions"])) > 2000 {
			return bad("节点标识、标题或指令无效。")
		}
		if !modelpolicy.WorkflowID(str(m["native_model"])) || str(m["provider"]) == "" || (!mock && !allowedModel(m)) {
			return nil, fail("LIVE_MODEL_REQUIRED", "节点使用了未启用的模型。")
		}
		if x, ok := n["pause_after_complete"]; ok {
			if _, ok := x.(bool); !ok {
				return bad("暂停设置无效。")
			}
		}
		switch n["kind"] {
		case "plan", "summarize":
		case "execute":
			if flowWrite(n) {
				if !write {
					return nil, fail("WORKFLOW_POLICY_VIOLATION", "只读任务不能包含写入节点。")
				}
				if !slices.Contains([]string{"", "auto", "base", "explicit"}, str(n["candidate_source_policy"])) ||
					!slices.Contains([]string{"", "run", "defer"}, str(n["gate_policy"])) {
					return bad("候选来源或验收配置无效。")
				}
				g.writers = append(g.writers, k)
			} else if n["execution_mode"] != "answer" {
				return bad("执行方式无效。")
			}
		case "review":
			if !slices.Contains([]string{"auto", "plan", "candidate_diff", "review_feedback"}, str(n["review_target"])) || num(n["max_rework_rounds"]) > 5 || num(n["max_rework_rounds"]) < 0 {
				return bad("审阅范围或重做次数无效。")
			}
		default:
			return bad("节点类型无效。")
		}
		if n["kind"] != "execute" && n["execution_mode"] != nil || n["kind"] != "review" && n["review_target"] != nil {
			return bad("节点类型与操作不一致。")
		}
		g.order = append(g.order, k)
		g.specs[k] = n
		g.children[k] = []string{}
		g.parents[k] = []string{}
	}
	ids := map[string]bool{}
	for _, v := range edges {
		e := obj(v)
		eid, a, b := str(e["edge_id"]), str(e["source_node_id"]), str(e["target_node_id"])
		if a == b || g.specs[a] == nil || g.specs[b] == nil || !flowID.MatchString(eid) || ids[eid] || slices.Contains(g.parents[b], a) {
			return bad("工作流连线重复或指向无效节点。")
		}
		ids[eid] = true
		g.parents[b] = append(g.parents[b], a)
		g.children[a] = append(g.children[a], b)
	}
	for k, n := range g.specs {
		if g.descendants(k)[k] {
			return bad("节点依赖形成了环。")
		}
		if t := str(n["rework_target_node_id"]); t != "" && (!g.descendants(t)[k] || n["kind"] != "review") {
			return bad("重做目标必须在上游。")
		}
		selected := arr(n["selected_source_node_ids"])
		if (n["candidate_source_policy"] == "explicit") != (len(selected) > 0) {
			return bad("请明确指定上游候选。")
		}
		for _, v := range selected {
			if !g.descendants(str(v))[k] {
				return bad("候选来源必须在上游。")
			}
		}
		if n["review_target"] == "candidate_diff" && !slices.ContainsFunc(g.writers, func(w string) bool { return g.descendants(w)[k] }) {
			return bad("代码审阅缺少上游写入节点。")
		}
	}
	if graph["delivery_mode"] == "competition" {
		if len(g.order) != 6 || len(edges) != 5 || len(g.writers) != 2 || g.specs["node_plan"]["kind"] != "plan" || g.specs["node_plan_review"]["review_target"] != "plan" || !slices.Equal(g.parents["node_plan_review"], []string{"node_plan"}) {
			return bad("双方案需要共用规划和审阅。")
		}
		for _, v := range []string{"variant_a", "variant_b"} {
			if !flowWrite(g.specs[v]) || !slices.Equal(g.parents[v], []string{"node_plan_review"}) || !slices.Equal(g.parents[v+"_review"], []string{v}) || g.specs[v+"_review"]["review_target"] != "candidate_diff" {
				return bad("双方案需要分别实现和终审。")
			}
		}
	}
	return g, nil
}

func flowGoal(p Obj) string {
	goal := strings.TrimSpace(str(p["goal"]))
	if goal == "" {
		goal = strings.TrimSpace(str(p["prompt"]))
	}
	return goal
}
func (s *Server) flowModels(ctx context.Context) ([]Obj, error) {
	if s.mock {
		return []Obj{{"provider": "codex", "native_model": "gpt-6.2-sol", "reasoning_level": "high"}, {"provider": "antigravity", "native_model": "gemini-4-neon", "reasoning_level": "high"}}, nil
	}
	if os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0" {
		return nil, fail("LIVE_MODELS_DISABLED", "真实模型调用已关闭。")
	}
	discovery, err := providers.Discover(ctx)
	if err != nil {
		return nil, err
	}
	var models []Obj
	seen := map[string]bool{}
	for _, v := range arr(discovery["models_catalog"]) {
		m := obj(v)
		provider := str(m["provider"])
		if m["available"] != true || !allowedModel(m) || !modelpolicy.WorkflowID(str(m["native_model"])) || seen[provider] {
			continue
		}
		seen[provider] = true
		level := "high"
		if levels := arr(m["supported_reasoning_levels"]); len(levels) > 0 && !slices.Contains(levels, any("high")) {
			level = str(levels[0])
		}
		models = append(models, Obj{"provider": provider, "native_model": m["native_model"], "reasoning_level": level})
	}
	if len(models) == 0 {
		return nil, fail("LIVE_MODEL_REQUIRED", "没有可用的已启用模型。")
	}
	return models, nil
}

func flowTemplate(template string, models []Obj, pause bool) Obj {
	writer, reviewer := models[0], models[len(models)-1]
	nodes, edges := []any{}, []any{}
	delivery := "confirm"
	add := func(k, kind, title, parent string, model Obj, extra Obj) {
		n := Obj{"node_id": k, "kind": kind, "model": model, "title": title, "instructions": "", "position": Obj{"x": 40 + len(nodes)*270, "y": 100}}
		for key, value := range extra {
			n[key] = value
		}
		nodes = append(nodes, n)
		if parent != "" {
			edges = append(edges, Obj{"edge_id": "to_" + k, "source_node_id": parent, "target_node_id": k})
		}
	}
	parent := ""
	if template == "readonly" {
		delivery = "candidate"
		add("node_answer", "execute", "只读分析", "", writer, Obj{"execution_mode": "answer"})
	} else {
		if template != "micro" && template != "lean" && template != "fix" {
			parent = "node_plan"
			add(parent, "plan", "规划", "", writer, Obj{"pause_after_complete": pause})
		}
		if template == "deep" || template == "competition" {
			add("node_plan_review", "review", "方案审阅", parent, reviewer, Obj{"review_target": "plan", "rework_target_node_id": parent, "auto_rework": true, "max_rework_rounds": 2})
			parent = "node_plan_review"
		}
		branch := func(k, final, label string, w, r Obj) {
			add(k, "execute", "实现"+label, parent, w, Obj{"execution_mode": "modify_code", "gate_policy": "run", "pause_after_complete": template == "micro"})
			add(final, "review", "代码终审"+label, k, r, Obj{"review_target": "candidate_diff", "rework_target_node_id": k, "auto_rework": true, "max_rework_rounds": 2})
		}
		if template == "competition" {
			delivery = "competition"
			branch("variant_a", "variant_a_review", " A", writer, reviewer)
			branch("variant_b", "variant_b_review", " B", reviewer, writer)
		} else {
			branch("node_implement", "node_final_review", "", writer, reviewer)
		}
	}
	return Obj{"format_version": 2, "review_mode": "standard", "delivery_mode": delivery, "nodes": nodes, "edges": edges}
}
func flowRoute(p Obj, models []Obj) Obj {
	goal := strings.ToLower(flowGoal(p))
	write := p["allow_write"] != false
	pause := p["pause_after_plan_approved"] == true
	high := flowContains(goal, ".env", ".github/", "密钥", "凭据", "权限", "支付", "数据库迁移", "authentication", "password", "token", "安全策略") || len(arr(p["declared_protected_paths"])) > 0
	risk, route := "low", "standard"
	split := flowContains(goal, "跨模块", "迁移", "重构", "架构", "并行", "多模块")
	switch {
	case !write:
		route = "readonly"
	case !high && len(models) > 1 && flowContains(goal, "双方案", "两套方案", "两种方案"):
		route = "competition"
	case high || split:
		route = "deep"
	case !pause && flowContains(goal, "微调", "只改颜色", "只改文案"):
		route = "micro"
	case !pause && flowContains(goal, "修复", "修正", "修一下", "fix "):
		route = "lean"
	}
	if high {
		risk = "high"
	} else if split || route == "competition" {
		risk = "medium"
	}
	graph := flowTemplate(route, models, pause)
	count := len(arr(graph["nodes"]))
	warnings := []any{}
	if len(models) == 1 && write {
		warnings = append(warnings, Obj{"code": "SAME_PROVIDER_REVIEW", "severity": "warning", "message": "当前只有一个供应商，终审将使用独立会话，合并需要人工确认。"})
	}
	protected := arr(p["declared_protected_paths"])
	if protected == nil {
		protected = []any{}
	}
	return Obj{"template_id": route, "source": "template", "workflow": graph, "risk_level": risk, "is_high_risk": high,
		"matched_protected_paths": protected, "reasons": []string{"template_" + route}, "warnings": warnings, "requires_human_confirmation": high || route == "competition",
		"recommend_on_demand_generation": split, "deliverable": write, "allow_write": write, "codex_quota_pressure": "unknown",
		"independent_reviewer_available": len(models) > 1, "eligible_final_review_providers": []string{str(models[len(models)-1]["provider"])},
		"estimated_node_count": count, "estimated_calls": count, "planner_calls_used": 0}
}
