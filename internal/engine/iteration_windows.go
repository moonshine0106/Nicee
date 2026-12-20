package engine

import (
	"context"
	"regexp"
	"strings"
	"unicode/utf8"
)

var iterationSHA = regexp.MustCompile(`^([a-f0-9]{40}|[a-f0-9]{64})$`)

func (s *Server) iterationCommit(ctx context.Context, sha string) error {
	if iterationSHA.MatchString(sha) {
		actual, err := s.git(ctx, s.repo, "rev-parse", "--verify", "--end-of-options", sha+"^{commit}")
		if err == nil && actual == sha {
			return nil
		}
	}
	return fail("ITERATION_SOURCE_COMMIT_MISSING", "选定版本的提交不可用，请重新选择。")
}
func (s *Server) versionChanges(ctx context.Context, p Obj) (Obj, error) {
	shas := []string{}
	branch := ""
	for _, name := range []string{"left", "right"} {
		ref := obj(p[name])
		mid := str(ref["mission_id"])
		if mid == "" || str(ref["candidate_id"]) == "" {
			return nil, fail("INVALID_ARGS", "请选择两个版本。")
		}
		m, err := s.viewMission(mid)
		if err != nil {
			return nil, err
		}
		row, err := s.one("SELECT candidate_head_sha FROM workflow_candidates WHERE mission_id=? AND candidate_id=?", mid, str(ref["candidate_id"]))
		if err != nil {
			return nil, err
		}
		if row == nil || row["candidate_head_sha"] != ref["candidate_head_sha"] {
			return nil, fail("STALE_VERSION", "版本已变化，请重新选择。")
		}
		if branch != "" && m["target_branch"] != branch {
			return nil, fail("BRANCH_MISMATCH", "只能比较同一目标分支上的版本。")
		}
		branch = str(m["target_branch"])
		sha := str(row["candidate_head_sha"])
		if err = s.iterationCommit(ctx, sha); err != nil {
			return nil, err
		}
		shas = append(shas, sha)
	}
	raw, err := s.git(ctx, s.repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status", "-z", shas[0], shas[1], "--")
	if err != nil {
		return nil, fail("DIFF_UNAVAILABLE", "无法读取两个版本之间的文件差异。")
	}
	fields := strings.Split(raw, "\x00")
	changes := []Obj{}
	size := 0
	for i := 0; i+1 < len(fields); i += 2 {
		size += len(fields[i+1])
		if size > 128000 || len(changes) >= 500 {
			return Obj{"changes": changes, "truncated": true}, nil
		}
		changes = append(changes, Obj{"status": fields[i], "path": strings.ToValidUTF8(fields[i+1], "�")})
	}
	return Obj{"changes": changes, "truncated": false}, nil
}

func (s *Server) iterationSource(ctx context.Context, mid, tip string, ref Obj) (Obj, error) {
	if len(ref) != 2 || str(ref["candidate_id"]) == "" || str(ref["candidate_head_sha"]) == "" {
		return nil, fail("INVALID_ARGS", "请选择有效的候选版本。")
	}
	c, err := s.one("SELECT * FROM workflow_candidates WHERE candidate_id=? AND mission_id=?", str(ref["candidate_id"]), mid)
	if err != nil {
		return nil, err
	}
	if c == nil {
		return nil, fail("ITERATION_SOURCE_NOT_FOUND", "任务中找不到选定版本。")
	}
	if c["candidate_head_sha"] != ref["candidate_head_sha"] {
		return nil, fail("ITERATION_SOURCE_STALE", "候选提交已经变化。")
	}
	if c["status"] != "active" && c["status"] != "ready_to_merge" && c["status"] != "superseded" {
		return nil, fail("ITERATION_SOURCE_UNAVAILABLE", "来源版本不可用。")
	}
	base, head := str(c["target_base_commit_sha"]), str(c["candidate_head_sha"])
	if head == tip {
		return nil, fail("ITERATION_SOURCE_UNAVAILABLE", "目标分支已包含此版本。")
	}
	for _, sha := range []string{base, head} {
		if err = s.iterationCommit(ctx, sha); err != nil {
			return nil, err
		}
	}
	for _, pair := range [][2]string{{base, tip}, {tip, head}} {
		if _, err = s.git(ctx, s.repo, "merge-base", "--is-ancestor", pair[0], pair[1]); err != nil {
			return nil, fail("ITERATION_SOURCE_BASE_CHANGED", "目标分支与候选版本已分叉，请先更新基线。")
		}
	}
	providers := viewArray(c["contributing_providers_json"])
	if len(providers) == 0 {
		return nil, fail("MISSING_CANDIDATE_PROVENANCE", "选定版本缺少贡献者信息。")
	}
	for _, v := range providers {
		if _, ok := v.(string); !ok || str(v) == "" {
			return nil, fail("MISSING_CANDIDATE_PROVENANCE", "选定版本的贡献者信息无效。")
		}
	}
	return Obj{"mission_id": mid, "candidate_id": c["candidate_id"], "candidate_head_sha": head, "node_id": c["node_id"],
		"version_no": c["version_no"], "target_base_commit_sha": base, "target_branch": s.branch,
		"current_target_commit_sha": tip, "contributing_providers": providers, "is_high_risk": viewFlag(c["is_high_risk"])}, nil
}

func (s *Server) previewIteration(ctx context.Context, p Obj) (Obj, error) {
	mid := str(p["mission_id"])
	request := strings.TrimSpace(str(p["request"]))
	choice := obj(p["iteration"])
	if request == "" || utf8.RuneCountInString(request) > 2000 {
		return nil, fail("INVALID_WISH", "修改要求应为 1 至 2000 字。")
	}
	if p["iteration"] != nil && choice == nil {
		return nil, fail("INVALID_ARGS", "续改设置无效。")
	}
	for key := range choice {
		if key != "route" && key != "source" && key != "token" && key != "policies" {
			return nil, fail("INVALID_ARGS", "续改设置无效。")
		}
	}
	m, err := s.viewMission(mid)
	if err != nil {
		return nil, err
	}
	run, err := s.one("SELECT * FROM workflow_runs WHERE mission_id=?", mid)
	if err != nil {
		return nil, err
	}
	if run == nil || m["target_branch"] != s.branch || num(m["owner_generation"]) != num(p["owner_generation"]) {
		return nil, fail("INVALID_PARENT_MISSION", "原任务或目标分支已变化。")
	}
	if err = s.verifyPolicy(mid); err != nil {
		return nil, err
	}
	snap := decode(str(run["snapshot_json"]))
	tip, err := s.git(ctx, s.repo, "rev-parse", "--verify", "--end-of-options", "refs/heads/"+s.branch+"^{commit}")
	if err != nil || !iterationSHA.MatchString(tip) {
		return nil, fail("ITERATION_SOURCE_TARGET_MISSING", "目标分支已不可用。")
	}
	var source Obj
	if choice["source"] != nil {
		if run["status"] != "completed" && run["status"] != "paused_for_human" {
			return nil, fail("ITERATION_SOURCE_NOT_READY", "来源任务尚未停下。")
		}
		source, err = s.iterationSource(ctx, mid, tip, obj(choice["source"]))
		if err != nil {
			return nil, err
		}
	} else if run["status"] != "completed" {
		return nil, fail("INVALID_PARENT_MISSION", "从目标分支继续需要先完成原任务。")
	}
	busy, err := s.one("SELECT 1 FROM workflow_merge_authorizations WHERE mission_id=? AND status IN ('executing_git','ref_landed') LIMIT 1", mid)
	if err != nil {
		return nil, err
	}
	if busy != nil {
		return nil, fail("ITERATION_MERGE_PENDING", "合并尚未结束。")
	}
	policies := obj(choice["policies"])
	if len(policies) > 128 || (choice["policies"] != nil && policies == nil) {
		return nil, fail("INVALID_ARGS", "历史要求设置无效。")
	}
	items, err := s.iterationHistory(m, snap, source, policies)
	if err != nil {
		return nil, err
	}
	additions := []Obj{}
	for _, line := range strings.FieldsFunc(request, func(c rune) bool { return c == '\n' || c == '；' }) {
		if line = strings.TrimSpace(line); line != "" {
			additions = append(additions, Obj{"requirement": viewClip(line, 480), "reason": "来自本次修改要求。"})
		}
	}
	graph := obj(snap["workflow"])
	original := viewArray(graph["nodes"])
	high := source["is_high_risk"] == true || snap["planning_risk_level"] == "high" || len(arr(snap["declared_protected_paths"])) > 0
	providers := map[string]bool{}
	write := false
	for _, raw := range original {
		n := obj(raw)
		providers[str(obj(n["model"])["provider"])] = true
		if n["execution_mode"] == "modify_code" {
			write = true
		}
	}
	options := []Obj{}
	add := func(route, label, description, mode string, calls int) {
		options = append(options, Obj{"id": route, "label": label, "description": description, "delivery_mode": mode, "calls": calls})
	}
	preferred := "original"
	if write {
		if !high {
			add("micro", "微调", "修改和验收后暂停，确认后再审阅。", "confirm", 2)
			add("fix", "修复", "修改、验收并审阅。", "confirm", 2)
			add("feature", "功能修改", "先规划，再修改、验收并审阅。", "confirm", 3)
		}
		add("deep", "深入修改", "增加方案审阅和代码终审。", "confirm", 4)
		if len(providers) > 1 && !high {
			add("competition", "双方案", "并行生成并审阅两个候选。", "competition", 6)
		}
		switch {
		case high || strings.Contains(request, "重构") || strings.Contains(request, "跨模块"):
			preferred = "deep"
		case strings.Contains(request, "修复") || strings.Contains(request, "修正"):
			preferred = "fix"
		default:
			preferred = "feature"
		}
	}
	if !high || !write {
		add("original", "原流程", "保留原有节点与验收。", viewText(graph["delivery_mode"], "confirm"), len(original))
	}
	reason := ""
	for _, option := range options {
		if option["id"] == preferred {
			reason = str(option["description"])
		}
	}
	proposal := Obj{"source": source, "target_branch": s.branch, "target_sha": tip, "requirements": items, "new_requirements": additions, "options": options, "recommended": preferred, "reason": reason}
	notes, err := s.notes()
	if err != nil {
		return nil, err
	}
	proposal["token"] = digest(jsonText([]any{mid, m["owner_generation"], run["snapshot_sha256"], run["gate_commands_sha256"], request, proposal, notes}))
	return proposal, nil
}
