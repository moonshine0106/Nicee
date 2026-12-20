package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/missiondb"
)

func viewClip(text string, n int) string {
	if utf8.RuneCountInString(text) <= n {
		return text
	}
	return string([]rune(text)[:n])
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
func viewFlag(v any) bool { return v == true || num(v) != 0 }
func viewCount(v any, n int) int {
	if num(v) == 0 {
		return n
	}
	return num(v)
}
func viewText(v any, fallback string) string {
	if x := str(v); x != "" {
		return x
	}
	return fallback
}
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
	m, err := s.one("SELECT * FROM missions WHERE mission_id=? AND status!='planner_scope'", mid)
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
	m["gate_commands"] = viewArray(m["gate_commands_json"])
	delete(m, "stage_models_json")
	delete(m, "gate_commands_json")
	for _, k := range []string{"job_tree_cleaned", "high_risk_confirmed"} {
		m[k] = viewFlag(m[k])
	}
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
	rows, err := s.rows(`SELECT m.*,w.mission_id IS NOT NULL AS dag,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.parent_mission_id') END AS parent,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.wish_text') END AS wish,
    CASE WHEN json_valid(w.snapshot_json) THEN json_extract(w.snapshot_json,'$.iteration.source') END AS source
    FROM missions m LEFT JOIN workflow_runs w USING(mission_id)
    WHERE m.status!='planner_scope' AND m.repo_root=? COLLATE NOCASE AND m.repo_common_dir=? COLLATE NOCASE
    ORDER BY m.updated_at DESC,m.created_at DESC LIMIT ?`, s.repo, s.common, limit)
	if err != nil {
		return nil, err
	}
	for _, m := range rows {
		viewDecodeMission(m)
		snap := Obj{"parent_mission_id": m["parent"], "wish_text": m["wish"], "iteration": Obj{"source": decode(str(m["source"]))}}
		summary := s.viewSummary(m, snap, viewFlag(m["dag"]), len(s.pending(str(m["mission_id"]))) > 0)
		for _, key := range []string{"parent", "wish", "source", "dag"} {
			delete(m, key)
		}
		for k, v := range summary {
			m[k] = v
		}
	}
	return Obj{"missions": viewEmpty(rows)}, nil
}

func (s *Server) detail(mid string) (Obj, error) { return s.viewBundle(mid, 0, 200, false) }

func (s *Server) viewBundle(mid string, since, limit int, history bool) (Obj, error) {
	m, err := s.viewMission(mid)
	if err != nil {
		return nil, err
	}
	run, err := s.one("SELECT * FROM workflow_runs WHERE mission_id=?", mid)
	if err != nil {
		return nil, err
	}
	pending := s.pending(mid)
	var snap Obj
	if run != nil {
		snap = decode(str(run["snapshot_json"]))
		if err = s.viewRun(m, run, snap); err != nil {
			return nil, err
		}
	} else {
		pending = nil
	}
	result := Obj{"mission": m, "summary": s.viewSummary(m, snap, run != nil, len(pending) > 0), "workflow_run": run,
		"pending_approval": pending, "last_unanswered_approval": nil, "approvals": []Obj{}}
	if run == nil {
		result["legacy_steps"] = []Obj{}
		legacy, e := s.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mission_steps'")
		if e != nil {
			return nil, e
		}
		if legacy != nil {
			steps, e := s.rows("SELECT step_id,stage,round_no,provider,native_model,reasoning_level,status,started_at,ended_at FROM mission_steps WHERE mission_id=? ORDER BY rowid", mid)
			if e == nil {
				for _, step := range steps {
					for _, k := range []string{"provider", "native_model", "reasoning_level", "status"} {
						step[k] = viewClip(viewScrub(str(step[k])), 80)
					}
				}
				result["legacy_steps"] = viewEmpty(steps)
			}
		}
	}
	events, err := s.rows(`SELECT * FROM mission_events WHERE mission_id=? AND seq>? ORDER BY seq LIMIT ?`, mid, since, limit)
	if err != nil {
		return nil, err
	}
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
	notice, err := s.one(`SELECT CASE WHEN status='pending' THEN 'expired' ELSE status END AS status,substr(summary,1,200) AS summary
 FROM approvals WHERE mission_id=? AND mission_generation=? AND (status IN ('timeout','expired')
 OR (status='pending' AND deadline_at<?) OR (status='cancelled' AND decided_by='cancellation_guard'))
 ORDER BY created_at DESC,rowid DESC LIMIT 1`, mid, m["owner_generation"], now())
	if err != nil {
		return nil, err
	}
	result["last_unanswered_approval"] = notice
	if history {
		all, e := s.rows("SELECT * FROM approvals WHERE mission_id=? ORDER BY created_at DESC", mid)
		if e != nil {
			return nil, e
		}
		for _, a := range all {
			a["request_payload"] = decode(str(a["request_json"]))
			delete(a, "request_json")
		}
		result["approvals"] = viewEmpty(all)
	}
	if err = s.viewBilling(mid, result, viewTerminal(m["status"])); err != nil {
		return nil, err
	}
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
				output := obj(n["output_json"])
				preview := Obj{"summary": viewClip(str(output["summary"]), 240), "truncated": true}
				if limit > 0 && n["kind"] == "plan" {
					preview["acceptance_criteria"] = output["acceptance_criteria"]
				}
				n["output_json"] = preview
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
	m, err := s.viewMission(mid)
	if err != nil {
		return nil, err
	}
	if p["workspace_handle"] != s.handle {
		return nil, fail("WORKSPACE_MISMATCH", "工作区已切换。")
	}
	if num(m["owner_generation"]) != num(p["owner_generation"]) {
		return nil, fail("STALE_GENERATION", "任务已更新。")
	}
	rows, err := s.rows("SELECT seq,ts,step_id,payload_json FROM mission_events WHERE mission_id=? AND seq>? AND kind='stream_delta' ORDER BY seq LIMIT 33", mid, int64(seq))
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
