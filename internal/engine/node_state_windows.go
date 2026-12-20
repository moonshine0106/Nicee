package engine

import (
	"slices"

	"nice.studio/mygo/internal/storedb"
)

// nodeAttempt writes one observed attempt within the caller's transaction.
// Ownership is checked by guardedTx (dispatch) or claim (recovery).
type nodeAttempt struct {
	db  *storedb.DB
	row Obj
}

// Each statement ends in a comparison against the observed id and status.
// The source list restricts the operation even if a caller passes a fresh but
// ineligible row. A concurrent change must still fail in SQLite.
func (a nodeAttempt) write(from []string, query string, args ...any) error {
	if !a.db.InTransaction() || !slices.Contains(from, str(a.row["status"])) {
		return fail("STALE_MISSION_GENERATION", "任务或节点状态已变更，请刷新。")
	}
	return flowWriteOne(a.db, query, append(args, a.row["id"], a.row["status"])...)
}

func (a nodeAttempt) schedule(next string) error {
	var err error
	switch next {
	case "blocked":
		err = a.write([]string{"pending", "ready"}, `UPDATE workflow_node_runs SET status='blocked',error_code='UPSTREAM_FAILED',ended_at=?
   WHERE id=? AND status=?`, now())
	case "running":
		err = a.write([]string{"pending", "ready"}, `UPDATE workflow_node_runs SET status='running',started_at=?,ended_at=NULL,error_code=NULL,error_message=NULL
   WHERE id=? AND status=?`, now())
	case "ready":
		err = a.write([]string{"pending"}, "UPDATE workflow_node_runs SET status='ready' WHERE id=? AND status=?")
	default:
		return fail("INVALID_RECOVERY_STATE", "无效的调度状态。")
	}
	// The batch evaluates downstream dependencies against this same snapshot.
	if err == nil {
		a.row["status"] = next
	}
	return err
}

func (a nodeAttempt) pauseQuota(info Obj) error {
	err := a.write([]string{"pending", "ready"}, `UPDATE workflow_node_runs SET status='awaiting_human',
 error_code='PROVIDER_QUOTA_EXHAUSTED',error_message='模型额度尚未恢复。',conflict_info_json=?,ended_at=?
 WHERE id=? AND status=?`, jsonText(info), now())
	if err == nil {
		a.row["status"] = "awaiting_human"
		a.row["error_code"] = "PROVIDER_QUOTA_EXHAUSTED"
	}
	return err
}

func (a nodeAttempt) resumeQuota(info Obj) error {
	return a.write([]string{"awaiting_human"}, `UPDATE workflow_node_runs SET status='ready',error_code=NULL,
 error_message=NULL,started_at=NULL,ended_at=NULL,conflict_info_json=?
 WHERE error_code='PROVIDER_QUOTA_EXHAUSTED' AND id=? AND status=?`, jsonText(info))
}

type nodeResult struct {
	status, verdict, text, reason, message string
	output, candidate, info                Obj
}

func (a nodeAttempt) finish(r nodeResult) error {
	switch r.status {
	case "completed", "ready", "awaiting_approval", "paused_conflict", "paused_unknown", "awaiting_human", "failed":
	default:
		return fail("INVALID_RECOVERY_STATE", "无效的节点结果。")
	}
	return a.write([]string{"running"}, `UPDATE workflow_node_runs SET status=?,review_verdict=NULLIF(?,''),
 output_text=?,output_json=?,error_code=NULLIF(?,''),error_message=NULLIF(?,''),
 candidate_id=coalesce(?,candidate_id),candidate_head_sha=coalesce(?,candidate_head_sha),
 conflict_info_json=?,ended_at=? WHERE id=? AND status=?`, r.status, r.verdict, viewClip(r.text, 450000), jsonText(r.output),
		r.reason, r.message, r.candidate["candidate_id"], r.candidate["candidate_head_sha"], jsonText(r.info), now())
}

func (a nodeAttempt) completeCheckpoint() error {
	return a.write([]string{"awaiting_human", "awaiting_approval"}, `UPDATE workflow_node_runs SET status='completed',
 error_code=NULL,error_message=NULL,ended_at=? WHERE id=? AND status=?`, now())
}

func (a nodeAttempt) resumeWriter(probe Obj, route string) error {
	if probe == nil {
		return fail("INVALID_RECOVERY_STATE", "缺少工作树检查记录。")
	}
	probe["confirmed_recovery"] = route
	return a.write([]string{"paused_unknown"}, `UPDATE workflow_node_runs SET status='ready',
 conflict_info_json=?,error_code=NULL,error_message=NULL WHERE id=? AND status=?`, jsonText(probe))
}

func (a nodeAttempt) reconcile(probe Obj) error {
	if probe == nil {
		return a.write([]string{"running"}, "UPDATE workflow_node_runs SET status='ready',started_at=NULL WHERE id=? AND status=?")
	}
	from := []string{"running", "paused_unknown"}
	if a.row["candidate_id"] != nil && probe["probe_state"] == "already_registered" {
		return a.write(from, "UPDATE workflow_node_runs SET status='ready',error_code=NULL,error_message=NULL WHERE id=? AND status=?")
	}
	return a.write(from, `UPDATE workflow_node_runs SET status='paused_unknown',error_code='WRITE_NODE_OUTCOME_UNKNOWN',
 conflict_info_json=?,ended_at=? WHERE id=? AND status=?`, jsonText(probe), now())
}

// A rejected candidate can belong to zero, one or several waiting nodes.
func denyCandidateNodes(db *storedb.DB, mid, cid string) error {
	_, err := db.Execute(`UPDATE workflow_node_runs SET status='awaiting_human',error_code='PROTECTED_PATH_DENIED'
 WHERE mission_id=? AND candidate_id=? AND status='awaiting_approval'`, mid, cid)
	return err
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
