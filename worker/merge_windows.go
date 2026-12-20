package worker

import (
	"fmt"
	"strings"
	"time"
)

var mergeSnapshotKeys = [...]string{
	"receipt_id",
	"binding_snapshot_sha256",
	"target_base_commit_sha",
	"candidate_ref",
	"reviewed_candidate_sha",
	"target_ref",
	"old_target_sha",
	"diff_sha256",
	"gate_receipt_ids_sha256",
}

func (c *Client) mergeAction(method string, args []any) object {
	req := asObject(argAt(args, 0))
	payload, err := c.missionParams(req["mission_handle"])
	if err != nil {
		return fail(err)
	}
	if id := req["mission_id"]; id != nil && id != payload["mission_id"] {
		return fail(invalid("任务标识与当前任务不一致。"))
	}
	if c.live.modelsDisabled && (method == "runWorkflowCandidateReview" ||
		(method == "resolveWorkflowConflict" && req["action"] == "pick_candidate")) {
		return fail(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
	}
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err != nil {
		return fail(err)
	}
	if !c.registerLiveDetail(detail) {
		return fail(&bridgeError{"WORKSPACE_MISMATCH", "任务不属于当前工作区。"})
	}
	run := asObject(detail["workflow_run"])
	candidates, _ := run["candidates"].([]any)
	candidateID := asString(req["candidate_id"])
	var candidate object
	for _, item := range candidates {
		entry := asObject(item)
		if candidateID != "" && entry["candidate_id"] == candidateID &&
			entry["mission_id"] == payload["mission_id"] {
			candidate = entry
			break
		}
	}
	if candidate == nil && (method != "resolveWorkflowConflict" || req["action"] != "abort_node") {
		return fail(&bridgeError{"CANDIDATE_NOT_FOUND", "当前任务里找不到这个候选版本，请刷新。"})
	}
	payload["candidate_id"] = candidateID
	payload["owner_generation"] = asObject(detail["summary"])["owner_generation"]
	payload["expected_candidate_head_sha"] = candidate["candidate_head_sha"]
	var rpc string
	timeout := 75 * time.Second
	switch method {
	case "confirmWorkflowCandidateMerge":
		return c.confirmCandidateMerge(req, detail, candidate, payload)
	case "rebaseWorkflowCandidate":
		rpc = "rebase_workflow_candidate"
	case "runWorkflowCandidateGates":
		rpc = "run_workflow_candidate_gates"
		timeout = 5 * time.Minute
	case "runWorkflowCandidateReview":
		provider, model := asString(req["reviewer_provider"]), asString(req["reviewer_model"])
		if !isLiveModel(object{"provider": provider, "native_model": model}) {
			return fail(&bridgeError{"LIVE_MODEL_REQUIRED", "请选择当前已启用的审阅模型。"})
		}
		reasoning := asString(req["reasoning_level"])
		if reasoning == "" {
			reasoning = "high"
		}
		rpc = "run_workflow_candidate_review"
		payload["reviewer_provider"], payload["reviewer_model"], payload["reasoning_level"] = provider, model, reasoning
		// The worker budgets two read-only review turns plus process cleanup.
		timeout = 32 * time.Minute
	case "resolveWorkflowConflict":
		if req["action"] != "pick_candidate" && req["action"] != "abort_node" {
			return fail(invalid("冲突处理方式无效。"))
		}
		if asString(req["node_id"]) == "" {
			return fail(invalid("请选择发生冲突的节点。"))
		}
		rpc = "resolve_workflow_conflict"
		forwardKeys(req, payload, "node_id", "action")
	default:
		return fail(liveUnavailable("当前版本不支持这个操作。"))
	}
	result, err := c.request(rpc, payload, timeout)
	return envelope(result, err, "mission")
}

func mergeConfirmationPayload(req, candidate, payload object) (object, error) {
	snapshot := asObject(candidate["pending_merge_confirmation"])
	if candidate["ready_to_merge"] != true || snapshot == nil || snapshot["diff_truncated"] == true {
		return nil, &bridgeError{"MERGE_NOT_READY", "请先完成该版本的测试与完整审阅，再刷新合并状态。"}
	}
	stale := &bridgeError{"STALE_MERGE_CONFIRMATION", "版本、任务状态或审阅证据已变更，请刷新后重新确认。"}
	if payload["owner_generation"] == nil || snapshot["reviewed_candidate_sha"] != candidate["candidate_head_sha"] {
		return nil, stale
	}
	confirmed := object{}
	for _, key := range []string{"mission_id", "candidate_id", "owner_generation"} {
		if snapshot[key] != payload[key] || req[key] != snapshot[key] {
			return nil, stale
		}
		confirmed[key] = snapshot[key]
	}
	for _, key := range mergeSnapshotKeys {
		value := asString(snapshot[key])
		if value == "" || req[key] != value {
			return nil, stale
		}
		confirmed[key] = value
	}
	return confirmed, nil
}

func shortCommit(sha string) string {
	return sha[:min(len(sha), 12)]
}

func (c *Client) confirmCandidateMerge(req, detail, candidate, payload object) object {
	confirmed, err := mergeConfirmationPayload(req, candidate, payload)
	if err != nil {
		return fail(err)
	}
	if c.live.confirm == nil {
		return fail(&bridgeError{"NATIVE_AUTH_REQUIRED", "请在桌面程序中确认合并。"})
	}
	target := strings.TrimPrefix(asString(confirmed["target_ref"]), "refs/heads/")
	source := strings.TrimPrefix(asString(confirmed["candidate_ref"]), "refs/heads/")
	summary := fmt.Sprintf("项目 %s\n将候选分支 %s 合并到 %s？\n目标提交 %s，候选提交 %s",
		asString(asObject(detail["mission"])["repo_root"]), source, target,
		shortCommit(asString(confirmed["old_target_sha"])), shortCommit(asString(confirmed["reviewed_candidate_sha"])))
	if asObject(candidate["pending_merge_confirmation"])["same_provider_review"] == true {
		summary += "\n写入和审阅来自同一个供应商。"
	}
	if !c.live.confirm("确认合并", summary) {
		return object{"ok": true, "merged": false, "cancelled": true}
	}
	// Only the native confirmation can mint this flag. Go validates the
	// same snapshot again under the repository lock before landing the refs.
	confirmed["human_confirmed_native_dialog"] = true
	result, err := c.request("confirm_workflow_candidate_merge", confirmed, 75*time.Second)
	out := envelope(result, err, "mission")
	if err == nil {
		out["merged"] = asObject(result["merge_authorization"])["status"] == "merged"
	}
	return out
}
