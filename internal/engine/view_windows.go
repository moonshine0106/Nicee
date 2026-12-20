package engine

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/missiondb"
)

func viewClip(text string, n int) string {
	for i := range text {
		if n == 0 {
			return text[:i]
		}
		n--
	}
	return text
}
func clipNodeOutput(node, output Obj, limit int, keepCriteria bool) Obj {
	preview := Obj{"summary": viewClip(str(output["summary"]), limit), "truncated": true}
	if keepCriteria && node["kind"] == "plan" {
		preview["acceptance_criteria"] = output["acceptance_criteria"]
	}
	return preview
}
func viewArray(v any) []any {
	if text, ok := v.(string); ok {
		var result []any
		if json.Unmarshal([]byte(text), &result) == nil && result != nil {
			return result
		}
	}
	if a := arr(v); a != nil {
		return a
	}
	return []any{}
}
func viewFlag(v any) bool                    { return v == true || num(v) != 0 }
func viewCount(v any, n int) int             { return cmp.Or(num(v), n) }
func viewText(v any, fallback string) string { return cmp.Or(str(v), fallback) }
func viewEmpty(rows []Obj) []Obj {
	if rows == nil {
		return []Obj{}
	}
	return rows
}
func viewSame(a, b string) bool {
	return a != "" && b != "" && strings.EqualFold(filepath.Clean(a), filepath.Clean(b))
}
func (s *Server) viewMission(mid string) (Obj, error) {
	return s.readMission(s, mid)
}

func (s *Server) readMission(q viewQueries, mid string) (Obj, error) {
	m, err := q.one("SELECT * FROM missions WHERE mission_id=? AND status!='planner_scope'", mid)
	if err != nil {
		return nil, err
	}
	if m == nil || !viewSame(str(m["repo_root"]), s.repo) || !viewSame(str(m["repo_common_dir"]), s.common) {
		return nil, fail("MISSION_NOT_FOUND", "当前工作区中找不到此任务。")
	}
	viewDecodeMission(m)
	return m, nil
}
func viewDecodeMission(m Obj) {
	m["stage_models"] = decode(str(m["stage_models_json"]))
	delete(m, "stage_models_json")
	viewArrays(m, "gate_commands")
	viewBools(m, "job_tree_cleaned", "high_risk_confirmed")
}
func (s *Server) view(ctx context.Context, method string, p Obj) (Obj, error) {
	if h := str(p["workspace_handle"]); h != "" && h != s.handle {
		return nil, fail("WORKSPACE_MISMATCH", "工作区已切换，请重新打开项目。")
	}
	if root := str(p["repo_path"]); root != "" && !viewSame(root, s.repo) {
		return nil, fail("WORKSPACE_MISMATCH", "项目路径已变化。")
	}
	mid := str(p["mission_id"])
	switch method {
	case "list_missions":
		return s.viewList(min(200, max(1, viewCount(p["limit"], 50))))
	case "get_mission_detail", "get_mission":
		return s.viewBundle(mid, num(p["since_seq"]), min(1000, max(1, viewCount(p["events_limit"], 200))), method == "get_mission")
	case "get_workflow_node_output":
		return s.viewOutput(mid, p)
	case "get_model_speech":
		return s.viewSpeech(mid, p)
	case "project_bill":
		if _, err := s.viewMission(mid); err != nil {
			return nil, err
		}
		return missiondb.Bill(filepath.Dir(filepath.Dir(s.dbPath)), s.repo, s.common, digest(s.common), mid)
	case "version_file_changes":
		return s.versionChanges(ctx, p)
	case "preview_iteration":
		return s.previewIteration(ctx, p)
	case "legacy_history":
		return s.legacyHistory(ctx)
	case "project_notes":
		return s.projectNotes(p)
	case "get_project_policy", "sign_project_policy", "revoke_project_policy":
		return s.projectPolicy(ctx, method, p)
	}
	return nil, fail("UNKNOWN_METHOD", method)
}

func (s *Server) viewSummary(m, snap Obj, dag, pending bool) Obj {
	summary := Obj{"mission_handle": m["mission_id"], "workspace_handle": s.handle, "workflow_is_dag": dag,
		"current_stage": viewStage(num(m["current_stage"])), "plan_summary": nil}
	for _, k := range []string{"mission_id", "goal", "title", "status", "owner_generation", "pause_reason", "target_branch", "base_commit_sha", "canonical_plan_sha256", "created_at", "updated_at"} {
		summary[k] = m[k]
	}
	if summary["pause_reason"] == "" {
		summary["pause_reason"] = nil
	}
	if pending && dag && !viewTerminal(m["status"]) {
		summary["status"] = "awaiting_approval"
	}
	if parent := str(snap["parent_mission_id"]); parent != "" {
		summary["parent_mission_id"] = parent
		if goal := str(snap["wish_text"]); goal != "" {
			summary["goal"] = goal
		}
		if src := obj(obj(snap["iteration"])["source"]); src["candidate_id"] != nil {
			summary["source_version"] = src["version_no"]
			summary["source_node"] = src["node_id"]
			summary["source_sha"] = src["candidate_head_sha"]
		}
	}
	return summary
}
func viewTerminal(status any) bool {
	return status == "completed" || status == "failed" || status == "cancelled"
}
func viewStage(n int) string {
	return []string{"plan", "plan_review", "execute", "final_review"}[max(0, min(3, n-1))]
}
func (s *Server) viewList(limit int) (Obj, error) {
	var rows []Obj
	var seq uint64
	err := s.readView(func(q viewQueries) error {
		seq = s.viewSeq.Add(1)
		var err error
		rows, err = q.rows(`SELECT m.*,w.mission_id IS NOT NULL AS dag,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.parent_mission_id') END AS parent,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.wish_text') END AS wish,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.iteration.source') END AS source
    FROM missions m LEFT JOIN workflow_runs w USING(mission_id)
    WHERE m.status!='planner_scope' AND m.repo_root=? COLLATE NOCASE AND m.repo_common_dir=? COLLATE NOCASE
    ORDER BY m.updated_at DESC,m.created_at DESC LIMIT ?`, s.repo, s.common, limit)
		return err
	})
	if err != nil {
		return nil, err
	}
	for _, m := range rows {
		viewDecodeMission(m)
		snap := Obj{"parent_mission_id": m["parent"], "wish_text": m["wish"], "iteration": Obj{"source": decode(str(m["source"]))}}
		summary := s.viewSummary(m, snap, viewFlag(m["dag"]), len(s.pendingView(m)) > 0)
		for _, key := range []string{"parent", "wish", "source", "dag"} {
			delete(m, key)
		}
		maps.Copy(m, summary)
		m["view_seq"] = fmt.Sprint(seq)
	}
	return Obj{"missions": viewEmpty(rows)}, nil
}

func (s *Server) pendingView(m Obj) Obj {
	if viewTerminal(m["status"]) {
		return nil
	}
	pending := s.pending(str(m["mission_id"]))
	if pending == nil || num(pending["owner_generation"]) != num(m["owner_generation"]) {
		return nil
	}
	return pending
}

func (s *Server) detail(mid string) (Obj, error) { return s.viewBundle(mid, 0, 200, false) }

func (s *Server) viewBundle(mid string, since, limit int, history bool) (Obj, error) {
	var d detailSnapshot
	err := s.readView(func(q viewQueries) error {
		var e error
		d, e = s.readDetail(q, mid, since, limit, history)
		return e
	})
	if err != nil {
		return nil, err
	}
	// The snapshot is closed. Prompt lookup, decoding and rendering never hold dbMu.
	m, run := d.mission, d.run
	var snap, pending Obj
	if run != nil {
		pending = s.pendingView(m)
		snap = decode(str(run["snapshot_json"]))
		if err = d.viewRun(m, run, snap); err != nil {
			return nil, err
		}
	}
	summary := s.viewSummary(m, snap, run != nil, len(pending) > 0)
	summary["view_seq"] = d.seq
	result := Obj{"mission": m, "summary": summary, "workflow_run": run,
		"pending_approval": pending, "last_unanswered_approval": d.notice, "approvals": []Obj{}}
	if run == nil {
		for _, step := range d.steps {
			for _, k := range []string{"provider", "native_model", "reasoning_level", "status"} {
				step[k] = viewClip(viewScrub(str(step[k])), 80)
			}
		}
		result["legacy_steps"] = viewEmpty(d.steps)
	}
	events := d.events
	for _, ev := range events {
		data := decode(str(ev["payload_json"]))
		delete(ev, "payload_json")
		ev["seq"] = fmt.Sprint(ev["seq"])
		ev["created_at"] = ev["ts"]
		ev["event_kind"] = ev["kind"]
		ev["mission_handle"] = mid
		stage := viewCount(ev["stage"], num(m["current_stage"]))
		ev["stage_id"] = viewStage(stage)
		model := obj(obj(m["stage_models"])[strconv.Itoa(stage)])
		ev["provider"] = viewText(model["provider"], "system")
		ev["native_model"] = viewText(model["native_model"], "scheduler")
		ev["payload"] = data
		if (ev["kind"] == "workflow_node_progress" || ev["kind"] == "workflow_node_recovery") && data["node_id"] != nil {
			ev["model_activity"] = data
		}
	}
	result["events"] = viewEmpty(events)
	if history {
		for _, a := range d.approvals {
			a["request_payload"] = decode(str(a["request_json"]))
			delete(a, "request_json")
		}
		result["approvals"] = viewEmpty(d.approvals)
	}
	maps.Copy(result, d.billing)
	viewFit(result)
	return result, nil
}

// Preserve the active prompt and node state. Large outputs are still available
// through get_workflow_node_output, and model text through get_model_speech.
func viewFit(bundle Obj) {
	const maxFrame = (1 << 20) - 65536
	if len(jsonText(bundle)) <= maxFrame {
		return
	}
	if len(arr(bundle["approvals"])) > 0 {
		bundle["approvals"] = []Obj{}
		bundle["approvals_truncated"] = true
	}
	nodes := arr(obj(bundle["workflow_run"])["nodes"])
	for _, limit := range []int{2000, 512, 0} {
		for _, raw := range nodes {
			n := obj(raw)
			if text := str(n["output_text"]); utf8.RuneCountInString(text) > limit {
				n["output_text"] = viewClip(text, limit)
				n["output_truncated"] = true
			}
			if limit <= 512 {
				n["output_json"] = clipNodeOutput(n, obj(n["output_json"]), 240, limit > 0)
			}
		}
		if len(jsonText(bundle)) <= maxFrame {
			return
		}
	}
	events := arr(bundle["events"])
	if len(events) > 30 {
		events = events[len(events)-30:]
		bundle["events"] = events
	}
	if len(jsonText(bundle)) > maxFrame {
		for _, raw := range events {
			obj(raw)["payload"] = Obj{}
			obj(raw)["summary"] = viewClip(str(obj(raw)["summary"]), 256)
		}
	}
}

func (s *Server) viewSpeech(mid string, p Obj) (Obj, error) {
	cursor := viewText(p["cursor"], "0")
	seq, err := strconv.ParseUint(cursor, 10, 63)
	if err != nil || len(cursor) > 19 {
		return nil, fail("INVALID_PARAMS", "对话游标无效。")
	}
	if p["workspace_handle"] != s.handle {
		return nil, fail("WORKSPACE_MISMATCH", "工作区已切换。")
	}
	var rows []Obj
	err = s.readView(func(q viewQueries) error {
		m, e := s.readMission(q, mid)
		if e != nil {
			return e
		}
		if num(p["owner_generation"]) <= 0 || num(m["owner_generation"]) != num(p["owner_generation"]) {
			return fail("STALE_GENERATION", "任务已更新。")
		}
		rows, e = q.rows("SELECT seq,ts,step_id,payload_json FROM mission_events WHERE mission_id=? AND seq>? AND kind='stream_delta' ORDER BY seq LIMIT 33", mid, int64(seq))
		return e
	})
	if err != nil {
		return nil, err
	}
	chunks := []Obj{}
	for _, row := range rows[:min(32, len(rows))] {
		cursor = fmt.Sprint(row["seq"])
		data := decode(str(row["payload_json"]))
		if text, ok := data["text"].(string); ok && text != "" {
			chunks = append(chunks, Obj{"seq": cursor, "ts": row["ts"], "text": text, "node_id": viewText(row["step_id"], str(data["node_id"])), "attempt_no": data["attempt_no"], "native_model": data["native_model"]})
		}
	}
	return Obj{"chunks": chunks, "cursor": cursor, "has_more": len(rows) > 32}, nil
}
func (s *Server) viewOutput(mid string, p Obj) (Obj, error) {
	if _, err := s.viewMission(mid); err != nil {
		return nil, err
	}
	offset, limit := num(p["offset"]), viewCount(p["limit"], 120000)
	if offset < 0 || limit < 1 || limit > 180000 || str(p["node_id"]) == "" {
		return nil, fail("INVALID_PARAMS", "输出范围或节点编号无效。")
	}
	row, err := s.one("SELECT mission_id,node_id,attempt_no,status,review_verdict,output_text FROM workflow_node_runs WHERE mission_id=? AND node_id=? AND attempt_no=?", mid, str(p["node_id"]), viewCount(p["attempt_no"], 1))
	if err != nil {
		return nil, err
	}
	if row == nil {
		return nil, fail("WORKFLOW_NODE_NOT_FOUND", "找不到此节点。")
	}
	text := []rune(str(row["output_text"]))
	start := min(len(text), offset)
	end := min(len(text), start+limit)
	row["output_text"] = string(text[start:end])
	row["offset"] = start
	row["limit"] = limit
	row["total_chars"] = len(text)
	row["has_more"] = end < len(text)
	row["next_offset"] = nil
	if end < len(text) {
		row["next_offset"] = end
	}
	return row, nil
}
