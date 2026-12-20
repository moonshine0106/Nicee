package worker

import (
	"errors"
	"maps"
	"math"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

var missionIDPattern = regexp.MustCompile(`^msn_[a-z0-9]{12}$`)

var shortIDPattern = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)
var gitSHAPattern = regexp.MustCompile(`^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)

func safeJSONInt(v any) (float64, bool) {
	n, ok := v.(float64)
	return n, ok && n >= 0 && n <= 1<<53-1 && n == math.Trunc(n)
}

func (c *Client) requireSafeWorkspace() error {
	if c.workspace["git_isolation_ok"] != true {
		return &bridgeError{"WORKSPACE_UNSAFE", "此仓库未通过 Git 隔离检查，请查看工作区提醒。"}
	}
	return nil
}

func asObject(value any) object {
	out, _ := value.(map[string]any)
	return out
}

func asString(value any) string {
	out, _ := value.(string)
	return out
}

func invalid(message string) *bridgeError {
	return &bridgeError{"INVALID_ARGS", message}
}

func fail(err error) object {
	var reported *bridgeError
	if !errors.As(err, &reported) {
		reported = &bridgeError{"WORKER_ERROR", err.Error()}
	}
	return object{"ok": false, "error": reported}
}

func envelope(result object, err error, key string) object {
	if err != nil {
		return fail(err)
	}
	return object{"ok": true, key: result}
}

func forwardKeys(input, output object, keys ...string) {
	for _, key := range keys {
		if value, ok := input[key]; ok {
			output[key] = value
		}
	}
}

func argAt(args []any, index int) any {
	if index < len(args) {
		return args[index]
	}
	return nil
}

func (c *Client) requireWorkspace(handle any) error {
	if c.live.handle == "" || asString(handle) != c.live.handle {
		return &bridgeError{"UNKNOWN_HANDLE", "请重新选择项目文件夹。"}
	}
	return nil
}

func (c *Client) knowsMission(handle any) bool {
	c.workspaceMu.Lock()
	defer c.workspaceMu.Unlock()
	_, known := c.live.missions[asString(handle)]
	return known
}

func (c *Client) missionParams(handle any) (object, error) {
	if !c.knowsMission(handle) {
		return nil, &bridgeError{"UNKNOWN_HANDLE", "当前项目里找不到这条任务，请刷新任务列表。"}
	}
	return object{"mission_id": handle}, nil
}

func (c *Client) fetchMissionDetail(payload object) (object, error) {
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err == nil && (asObject(detail["summary"])["mission_id"] != payload["mission_id"] || !c.registerLiveDetail(detail)) {
		return nil, &bridgeError{"WORKSPACE_MISMATCH", "任务不属于当前工作区。"}
	}
	return detail, err
}

func findCandidate(detail object, mid any, id string) object {
	entries, _ := asObject(detail["workflow_run"])["candidates"].([]any)
	for _, item := range entries {
		c := asObject(item)
		if id != "" && c["candidate_id"] == id && c["mission_id"] == mid {
			return c
		}
	}
	return nil
}

func (c *Client) missionResult(detail object, err error) object {
	if err == nil && !c.registerLiveDetail(detail) {
		err = &bridgeError{"WORKSPACE_MISMATCH", "任务所属的工作区已变更，请刷新任务列表。"}
	}
	return envelope(detail, err, "mission")
}

// Call accepts the desktop API. The renderer supplies
// its positional arguments in params["args"]. Errors from expected actions use
// the original response shapes.
func (c *Client) Call(method string, params map[string]any) (any, error) {
	if c.live == nil {
		return nil, liveUnavailable("桌面会话未启动。")
	}
	c.live.binding.RLock()
	defer c.live.binding.RUnlock()
	args, _ := params["args"].([]any)
	arg := argAt(args, 0)
	req := asObject(arg)
	switch method {
	case "ping":
		return c.request("ping", object{}, requestLimit)
	case "listPresets":
		return c.listPresets()
	case "savePreset", "deletePreset":
		return c.changePreset(method, arg), nil
	case "selectWorkspaceDialog":
		return object{"cancelled": false, "error": liveUnavailable("请使用桌面的目录选择器。")}, nil
	case "discoverModels":
		result, err := c.discoverLive(arg, argAt(args, 1) == true)
		return envelope(result, err, "discovery"), nil
	case "previewWorkflowRoute", "generateWorkflowDag", "launchMission":
		return c.planOrLaunch(method, req), nil
	case "listMissions":
		if arg != nil {
			if err := c.requireWorkspace(arg); err != nil {
				return fail(err), nil
			}
		} else if c.workspace == nil {
			return object{"ok": true, "missions": []any{}}, nil
		}
		list, err := c.request("list_missions", object{"repo_path": c.repo}, requestLimit)
		if err != nil {
			return fail(err), nil
		}
		entries, _ := list["missions"].([]any)
		visible := make([]any, 0, len(entries))
		c.workspaceMu.Lock()
		for _, entry := range entries {
			summary := asObject(entry)
			if strings.EqualFold(asString(summary["repo_root"]), c.repo) && c.live.registerMission(summary) {
				visible = append(visible, entry)
			}
		}
		c.workspaceMu.Unlock()
		return object{"ok": true, "missions": visible}, nil
	case "getMissionDetail", "getModelSpeech":
		payload, err := c.missionParams(arg)
		if err != nil {
			return fail(err), nil
		}
		if method == "getMissionDetail" {
			detail, err := c.fetchMissionDetail(payload)
			return envelope(detail, err, "mission"), nil
		}
		generation, ok := safeJSONInt(argAt(args, 2))
		if !ok || generation == 0 {
			return fail(invalid("发言请求缺少有效的任务代次。")), nil
		}
		payload["cursor"] = argAt(args, 1)
		payload["workspace_handle"] = c.live.handle
		payload["owner_generation"] = generation
		page, err := c.request("get_model_speech", payload, requestLimit)
		return envelope(page, err, "page"), nil
	case "getWorkflowNodeOutput", "getWorkflowCandidateDiff", "confirmWorkflowCheckpoint":
		return c.callMissionAction(method, req), nil
	case "resolveApproval":
		return c.resolveLiveApproval(req), nil
	case "legacyHistory":
		return c.legacyHistory(arg), nil
	case "openWorkspace":
		if err := c.requireWorkspace(arg); err != nil {
			return fail(err), nil
		}
		path, err := existingDirectory(c.repo)
		if err != nil || !strings.EqualFold(path, c.repo) {
			return fail(&bridgeError{"OPEN_WORKSPACE_FAILED", "工作目录已移动，请重新选择。"}), nil
		}
		return object{"ok": true, "path": path}, nil
	case "webResult":
		return c.webResult(arg, argAt(args, 1), asString(argAt(args, 2)), argAt(args, 3)), nil
	case "configureWorkflowGates":
		return c.configureWorkflowGates(req), nil
	case "getProjectBill", "advanceQueue", "projectNotes", "getVersionFileChanges", "submitWish", "previewIteration":
		return c.iterationAction(method, args), nil
	case "confirmWorkflowCandidateMerge", "rebaseWorkflowCandidate", "resolveWorkflowConflict", "runWorkflowCandidateReview", "runWorkflowCandidateGates":
		return c.mergeAction(method, req), nil
	case "getProjectPolicy", "signProjectPolicy", "revokeProjectPolicy":
		return c.projectPolicyAction(method, arg), nil
	case "recoverMission", "recoverWorkflowWriteNode", "resumeWorkflowQuotaNode", "authorizeWorkflowCandidateProtectedPaths":
		return c.recoveryAction(method, req), nil
	default:
		return fail(liveUnavailable("这个操作尚未接入当前版本。")), nil
	}
}

func (c *Client) planOrLaunch(method string, req object) object {
	goal := strings.TrimSpace(asString(req["goal"]))
	if len(goal) > 64_000 || utf8.RuneCountInString(goal) > 16000 || goal == "" {
		return fail(invalid("愿望请输入 1 到 16000 个字符。"))
	}
	if err := c.requireWorkspace(req["workspace_handle"]); err != nil {
		return fail(err)
	}
	if req["stage_policies"] != nil {
		return fail(liveUnavailable("当前版本使用固定的模型和候选交付配置。"))
	}
	if err := c.requireSafeWorkspace(); method == "launchMission" && err != nil {
		return fail(err)
	}
	allowWrite := true
	if raw, set := req["allow_write"]; set {
		var valid bool
		allowWrite, valid = raw.(bool)
		if !valid {
			return fail(invalid("写入模式无效。"))
		}
	}
	payload := object{
		"repo_path": c.repo, "workspace_handle": c.live.handle, "goal": goal,
		"mock_mode": false, "gate_source": "manual", "gate_commands": []any{}, "allow_write": allowWrite,
	}
	if err := c.prepareGatePayload(req, payload, allowWrite, false); err != nil {
		return fail(err)
	}
	forwardKeys(req, payload, "pause_after_plan_approved")

	if method != "launchMission" {
		if err := c.requireLiveModel(); err != nil {
			return fail(err)
		}
		if method == "previewWorkflowRoute" {
			out, err := c.livePlan("preview_workflow_route", "route", payload, allowWrite)
			if err != nil {
				return fail(err)
			}
			out["ok"] = true
			return out
		}
		out, err := c.livePlan("generate_workflow_dag", "decision", payload, allowWrite)
		if err != nil {
			return fail(err)
		}
		return out
	}

	if err := prepareLiveAttachments(req, payload); err != nil {
		return fail(err)
	}
	graph := asObject(req["workflow"])
	if req["workflow"] != nil && graph == nil {
		return fail(invalid("工作流格式无效。"))
	}
	if graph != nil {
		if err := validateLiveGraph(graph, allowWrite); err != nil {
			return fail(err)
		}
		graph = maps.Clone(graph)
		forwardKeys(req, payload, "workflow_source", "declared_protected_paths")
	}
	if err := c.requireLiveModel(); err != nil {
		return fail(err)
	}
	if graph == nil {
		previewMethod, key, source := "preview_workflow_route", "route", "auto_route"
		if req["auto_route_mode"] == "on_demand" {
			previewMethod, key, source = "generate_workflow_dag", "decision", "generated"
		}
		out, err := c.livePlan(previewMethod, key, payload, allowWrite)
		if err != nil {
			return fail(err)
		}
		if previewMethod == "generate_workflow_dag" && out["ok"] != true {
			return out
		}
		decision := asObject(out[key])
		if decision["template_id"] == "competition" {
			return fail(&bridgeError{"COMPETITION_PREVIEW_REQUIRED", "请先查看双方案，再确认创建任务。"})
		}
		graph = asObject(decision["workflow"])
		payload["workflow_source"] = source
		payload["enforce_generated_policy"] = true
		if paths, ok := decision["matched_protected_paths"]; ok {
			payload["declared_protected_paths"] = paths
		}
	}
	if err := c.confirmLiveCompetition(graph, req["workflow"] != nil); err != nil {
		return fail(err)
	}
	if graph["delivery_mode"] == "competition" {
		payload["competition_confirmed"] = true
	}
	if err := c.prepareGatePayload(req, payload, allowWrite, true); err != nil {
		return fail(err)
	}
	if err := c.bindLaunchProjectPolicy(req, payload); err != nil {
		return fail(err)
	}
	setLiveDelivery(graph)
	payload["workflow"] = graph
	forwardKeys(req, payload, "max_concurrency", "review_mode")
	if req["enforce_generated_policy"] == true {
		payload["enforce_generated_policy"] = true
	}
	return c.missionResult(c.request("start_mission", payload, requestLimit))
}

func (c *Client) livePlan(method, key string, payload object, allowWrite bool) (object, error) {
	timeout := requestLimit
	if method == "generate_workflow_dag" {
		timeout = 70 * time.Second
	}
	out, err := c.request(method, payload, timeout)
	if err != nil {
		return nil, err
	}
	if method == "generate_workflow_dag" && out["ok"] != true {
		out["error"] = &bridgeError{asString(out["error_code"]), asString(out["error_message"])}
		if graph := asObject(asObject(out["fallback_decision"])["workflow"]); validateLiveGraph(graph, allowWrite) == nil {
			setLiveDelivery(graph)
		} else {
			delete(out, "fallback_decision")
		}
		return out, nil
	}
	graph := asObject(asObject(out[key])["workflow"])
	if err := validateLiveGraph(graph, allowWrite); err != nil {
		return nil, err
	}
	setLiveDelivery(graph)
	return out, nil
}

func (c *Client) callMissionAction(method string, req object) object {
	payload, err := c.missionParams(req["mission_handle"])
	if err != nil {
		return fail(err)
	}
	switch method {
	case "getWorkflowNodeOutput":
		forwardKeys(req, payload, "node_id", "attempt_no", "offset", "limit")
		chunk, err := c.request("get_workflow_node_output", payload, requestLimit)
		return envelope(chunk, err, "chunk")
	case "getWorkflowCandidateDiff":
		forwardKeys(req, payload, "candidate_id", "offset_chars", "limit_chars")
		page, err := c.request("get_workflow_candidate_diff", payload, requestLimit)
		return envelope(page, err, "page")
	case "confirmWorkflowCheckpoint":
		if err := c.requireLiveModelsEnabled(); err != nil && req["action"] != "abort" {
			return fail(err)
		}
		forwardKeys(req, payload, "node_id", "attempt_no", "owner_generation", "action", "comment")
		detail, err := c.request("confirm_workflow_checkpoint", payload, requestLimit)
		return envelope(detail, err, "mission")
	default:
		return fail(invalid("未知任务操作。"))
	}
}
