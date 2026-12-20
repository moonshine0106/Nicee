package engine

import (
	"context"
	"errors"
	"io"
	"time"

	"nice.studio/mygo/internal/orchestration"
	"nice.studio/mygo/internal/storedb"
)

func flowModelFailure(e error) error {
	switch {
	case errors.Is(e, context.DeadlineExceeded):
		return fail("MODEL_TIMEOUT", "模型调用超时。")
	case errors.Is(e, io.ErrUnexpectedEOF), errors.Is(e, io.EOF):
		return fail("MODEL_INTERRUPTED", "模型连接已中断。")
	}
	return e
}

// Only read-only turns can be repeated without probing the original tree.
// Persist the retry count so a restart cannot silently replenish it.
func (j *flowJob) retryRead(info Obj, reason string) bool {
	if flowWrite(j.spec) {
		return false
	}
	key, cause := "model_recovery_count", "interruption"
	switch reason {
	case "MODEL_INTERRUPTED", "MODEL_TIMEOUT", "INCOMPLETE_NODE_TURN":
	case "PROVIDER_RATE_LIMITED", "RATE_LIMITED":
		key, cause = "auto_rate_limit_retries", "rate_limit"
	default:
		return false
	}
	count := num(info[key])
	decision, e := orchestration.Decide("workflow.retry", []byte(jsonText(Obj{"cause": cause, "count": count, "delay": 2, "max_wait": 10, "limit": 1})))
	if e != nil {
		return false
	}
	switch decision.(map[string]string)["action"] {
	case "retry", "wait":
		info[key] = count + 1
		info["retry_at_ms"] = time.Now().Add(2 * time.Second).UnixMilli()
		return true
	}
	return false
}

// An older session can leave a provider cooldown in the project database.
// Never start a model or reserve a call while it is active.
func flowCooldown(db *storedb.DB, row Obj) (bool, error) {
	info := decode(str(row["conflict_info_json"]))
	if num(info["retry_at_ms"]) > int(time.Now().UnixMilli()) {
		return true, nil
	}
	if row["kind"] == "execute" && str(row["candidate_id"]) != "" || info["confirmed_recovery"] != nil {
		return false, nil
	}
	nowMS := time.Now().UnixMilli()
	q, e := flowRows(db, `SELECT id,account_id,limit_id,cooldown_until_epoch_s,CAST(cooldown_until_epoch_s*1000 AS INTEGER) AS deadline FROM
	 (SELECT *,row_number() OVER (PARTITION BY account_id,limit_id ORDER BY observed_at DESC,rowid DESC) AS rn
	 FROM provider_quota_snapshots WHERE provider=?) WHERE rn=1 AND cooldown_until_epoch_s*1000>? ORDER BY cooldown_until_epoch_s DESC LIMIT 1`, row["provider"], nowMS)
	if e != nil || len(q) == 0 {
		return false, e
	}
	snapshot := q[0]
	wait := float64(int64(num(snapshot["deadline"]))-nowMS) / 1000
	decision, e := orchestration.Decide("workflow.retry", []byte(jsonText(Obj{"cause": "cooldown", "delay": wait, "max_wait": 10, "count": num(info["auto_rate_limit_retries"]), "limit": 1})))
	if e != nil {
		return false, e
	}
	if decision.(map[string]string)["action"] == "wait" {
		return true, nil
	}
	if info == nil {
		info = Obj{}
	}
	info["provider"] = row["provider"]
	info["account_id"] = snapshot["account_id"]
	info["limit_id"] = snapshot["limit_id"]
	info["cooldown_until_epoch_s"] = snapshot["cooldown_until_epoch_s"]
	info["cooldown_snapshot_ids"] = []any{snapshot["id"]}
	info["resumable_via"] = "resume_quota_paused_node"
	e = flowWriteOne(db, `UPDATE workflow_node_runs SET status='awaiting_human',error_code='PROVIDER_QUOTA_EXHAUSTED',error_message='模型额度尚未恢复。',conflict_info_json=?,ended_at=? WHERE id=? AND status=?`, jsonText(info), now(), row["id"], row["status"])
	if e == nil {
		row["status"] = "awaiting_human"
		row["error_code"] = "PROVIDER_QUOTA_EXHAUSTED"
	}
	return false, e
}

func flowResumeQuota(db *storedb.DB, row Obj, clear bool) error {
	info := decode(str(row["conflict_info_json"]))
	if info == nil {
		info = Obj{}
	}
	if clear {
		for _, snapshot := range arr(info["cooldown_snapshot_ids"]) {
			if str(snapshot) == "" {
				continue
			}
			if _, e := db.Execute(`UPDATE provider_quota_snapshots SET cooldown_until_epoch_s=NULL WHERE id=? AND provider=? AND account_id IN ('',?) AND limit_id IN ('',?) AND observed_at<=?`, snapshot, row["provider"], str(info["account_id"]), str(info["limit_id"]), now()); e != nil {
				return e
			}
		}
	}
	info["manual_resume_count"] = num(info["manual_resume_count"]) + 1
	info["auto_rate_limit_retries"] = 0
	delete(info, "retry_at_ms")
	return flowWriteOne(db, `UPDATE workflow_node_runs SET status='ready',error_code=NULL,error_message=NULL,started_at=NULL,ended_at=NULL,conflict_info_json=? WHERE id=? AND status='awaiting_human' AND error_code='PROVIDER_QUOTA_EXHAUSTED'`, jsonText(info), row["id"])
}
