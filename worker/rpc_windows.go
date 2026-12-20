package worker

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

var missionIDPattern = regexp.MustCompile(`^msn_[a-z0-9]{12}$`)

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

func (c *Client) ensureWorkspace() (object, error) {
	c.workspaceMu.Lock()
	defer c.workspaceMu.Unlock()
	if c.workspace != nil {
		return c.workspace, nil
	}
	if c.live != nil {
		return nil, &bridgeError{"WORKSPACE_NOT_BOUND", "请先选择项目文件夹。"}
	}
	gitPath := filepath.Join(c.repo, ".git")
	_, err := os.Lstat(gitPath)
	create := os.IsNotExist(err)
	if err != nil && !create {
		return nil, err
	}
	if !create {
		resolved, err := existingDirectory(gitPath)
		if err != nil || !strings.EqualFold(resolved, gitPath) {
			return nil, errors.New("演示项目的 Git 数据目录指向了其他位置")
		}
	}
	info, err := c.request("bind_workspace", object{
		"repo_path": c.repo, "create_project": create, "workspace_handle": workspaceID,
	}, requestLimit)
	if err != nil {
		return nil, err
	}
	if info["git_isolation_ok"] != true {
		return nil, &bridgeError{"DEMO_GIT_UNSAFE", "演示仓库未通过 Nice 的 Git 隔离检查。"}
	}
	info["workspace_handle"] = workspaceID
	c.workspace = info
	return info, nil
}

func argAt(args []any, index int) any {
	if index < len(args) {
		return args[index]
	}
	return nil
}

func (c *Client) requireWorkspace(handle any) error {
	if c.live != nil {
		if c.live.handle == "" || asString(handle) != c.live.handle {
			return &bridgeError{"UNKNOWN_HANDLE", "请重新选择项目文件夹。"}
		}
		return nil
	}
	if handle != workspaceID {
		return &bridgeError{"UNKNOWN_HANDLE", "请先打开离线演示项目。"}
	}
	_, err := c.ensureWorkspace()
	return err
}

func (c *Client) missionParams(handle any) (object, error) {
	if c.live != nil {
		c.workspaceMu.Lock()
		_, known := c.live.missions[asString(handle)]
		c.workspaceMu.Unlock()
		if !known {
			return nil, &bridgeError{"UNKNOWN_HANDLE", "当前项目里找不到这条任务，请刷新任务列表。"}
		}
		return object{"mission_id": handle}, nil
	}
	if !missionIDPattern.MatchString(asString(handle)) {
		return nil, &bridgeError{"UNKNOWN_HANDLE", "找不到演示任务。"}
	}
	if _, err := c.ensureWorkspace(); err != nil {
		return nil, err
	}
	return object{"mission_id": handle}, nil
}

// Call accepts the desktop API. The renderer supplies
// its positional arguments in params["args"]. Errors from expected actions use
// the original response shapes.
func (c *Client) Call(method string, params map[string]any) (any, error) {
	if c.live != nil {
		c.live.binding.RLock()
		defer c.live.binding.RUnlock()
	}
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
		if c.live != nil {
			return object{"cancelled": false, "error": liveUnavailable("请使用桌面的目录选择器。")}, nil
		}
		if arg != nil && arg != "open" {
			return object{"cancelled": false, "error": &bridgeError{"DEMO_WORKSPACE_ONLY", "请打开固定的离线演示项目。"}}, nil
		}
		workspace, err := c.ensureWorkspace()
		if err != nil {
			return object{"cancelled": false, "error": fail(err)["error"]}, nil
		}
		return object{"cancelled": false, "workspace": workspace}, nil
	case "discoverModels":
		if c.live != nil {
			result, err := c.discoverLive(arg, argAt(args, 1) == true)
			return envelope(result, err, "discovery"), nil
		}
		if arg != nil || argAt(args, 1) != true {
			if err := c.requireWorkspace(arg); err != nil {
				return fail(err), nil
			}
		} else if _, err := c.ensureWorkspace(); err != nil {
			return fail(err), nil
		}
		discovery, err := c.request("discover_models", object{"repo_path": c.repo}, requestLimit)
		return envelope(discovery, err, "discovery"), nil
	case "previewWorkflowRoute", "generateWorkflowDag", "launchMission":
		return c.planOrLaunch(method, req), nil
	case "listMissions":
		if arg != nil {
			if err := c.requireWorkspace(arg); err != nil {
				return fail(err), nil
			}
		} else if c.live != nil && c.workspace == nil {
			return object{"ok": true, "missions": []any{}}, nil
		}
		if _, err := c.ensureWorkspace(); err != nil {
			return fail(err), nil
		}
		list, err := c.request("list_missions", object{"repo_path": c.repo}, requestLimit)
		if err != nil {
			return fail(err), nil
		}
		if c.live != nil {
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
			list["missions"] = visible
		}
		return object{"ok": true, "missions": list["missions"]}, nil
	case "getMissionDetail", "getModelSpeech":
		payload, err := c.missionParams(arg)
		if err != nil {
			return fail(err), nil
		}
		detail, err := c.request("get_mission_detail", payload, requestLimit)
		if method == "getMissionDetail" || err != nil {
			return envelope(detail, err, "mission"), nil
		}
		payload["cursor"] = argAt(args, 1)
		payload["workspace_handle"] = workspaceID
		if c.live != nil {
			payload["workspace_handle"] = c.live.handle
		}
		payload["owner_generation"] = asObject(detail["summary"])["owner_generation"]
		page, err := c.request("get_model_speech", payload, requestLimit)
		return envelope(page, err, "page"), nil
	case "getWorkflowNodeOutput", "getWorkflowCandidateDiff", "confirmWorkflowCheckpoint", "resolveApproval":
		return c.callMissionAction(method, req), nil
	default:
		if c.live != nil {
			return c.callLiveAction(method, args), nil
		}
		return fail(&bridgeError{"DEMO_ACTION_UNAVAILABLE", "此操作未接入离线演示。"}), nil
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
	if c.live != nil {
		return c.planOrLaunchLive(method, req, goal)
	}
	payload := object{
		"repo_path": c.repo, "workspace_handle": workspaceID, "goal": goal,
		"mock_mode": true, "gate_source": "manual",
		"gate_commands": [][]string{{"nice:check-demo"}},
	}
	forwardKeys(req, payload, "pause_after_plan_approved", "allow_write")
	switch method {
	case "launchMission":
		forwardKeys(req, payload, "stage_models", "max_concurrency", "review_mode", "enforce_generated_policy")
		if err := c.prepareDemoWorkflow(req, payload); err != nil {
			return fail(err)
		}
		detail, err := c.request("start_mission", payload, requestLimit)
		return envelope(detail, err, "mission")
	case "previewWorkflowRoute":
		out, err := c.request("preview_workflow_route", payload, requestLimit)
		if err != nil {
			return fail(err)
		}
		out["ok"] = true
		keepCandidate(asObject(asObject(out["route"])["workflow"]))
		return out
	default:
		out, err := c.request("generate_workflow_dag", payload, requestLimit)
		if err != nil {
			return fail(err)
		}
		if out["ok"] != true {
			out["error"] = &bridgeError{asString(out["error_code"]), asString(out["error_message"])}
		}
		keepCandidate(asObject(asObject(out["decision"])["workflow"]))
		keepCandidate(asObject(asObject(out["fallback_decision"])["workflow"]))
		return out
	}
}

func keepCandidate(graph object) {
	if graph != nil && graph["delivery_mode"] != "competition" {
		graph["delivery_mode"] = "candidate"
	}
}

func (c *Client) prepareDemoWorkflow(req, payload object) error {
	if graph := asObject(req["workflow"]); graph != nil {
		copyGraph := make(object, len(graph)+1)
		for k, v := range graph {
			copyGraph[k] = v
		}
		keepCandidate(copyGraph)
		payload["workflow"] = copyGraph
		forwardKeys(req, payload, "workflow_source", "declared_protected_paths")
		return nil
	}
	auto := asString(req["auto_route_mode"])
	if auto != "template" && auto != "on_demand" {
		return nil
	}

	// A worker-side automatic route can also land its result. Resolve the route
	// first, then start the chosen DAG with delivery limited to the candidate.
	planning := object{}
	forwardKeys(payload, planning, "repo_path", "goal", "mock_mode", "gate_source",
		"gate_commands", "allow_write", "pause_after_plan_approved")
	method, resultKey, source := "preview_workflow_route", "route", "auto_route"
	if auto == "on_demand" {
		method, resultKey, source = "generate_workflow_dag", "decision", "generated"
	}
	out, err := c.request(method, planning, requestLimit)
	if err != nil {
		return err
	}
	if auto == "on_demand" && out["ok"] != true {
		return &bridgeError{asString(out["error_code"]), asString(out["error_message"])}
	}
	decision := asObject(out[resultKey])
	if decision["template_id"] == "competition" {
		return &bridgeError{"COMPETITION_PREVIEW_REQUIRED", "请先查看双方案，再确认创建演示任务。"}
	}
	graph := asObject(decision["workflow"])
	if graph == nil {
		return &bridgeError{"WORKER_ERROR", "Go worker 未返回可运行的演示工作流。"}
	}
	keepCandidate(graph)
	payload["workflow"] = graph
	payload["workflow_source"] = source
	if paths, hasPaths := decision["matched_protected_paths"]; hasPaths {
		payload["declared_protected_paths"] = paths
	}
	delete(payload, "stage_models")
	return nil
}

func (c *Client) planOrLaunchLive(method string, req object, goal string) object {
	if req["stage_policies"] != nil {
		return fail(liveUnavailable("当前版本使用固定的模型和候选交付配置。"))
	}
	if method == "launchMission" && c.workspace["git_isolation_ok"] != true {
		return fail(&bridgeError{"WORKSPACE_UNSAFE", "此仓库未通过 Git 隔离检查，请查看工作区提醒。"})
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
		copyGraph := make(object, len(graph)+1)
		for key, value := range graph {
			copyGraph[key] = value
		}
		graph = copyGraph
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
	detail, err := c.request("start_mission", payload, requestLimit)
	if err == nil && !c.registerLiveDetail(detail) {
		err = &bridgeError{"WORKSPACE_MISMATCH", "任务所属的工作区已变更，请刷新任务列表。"}
	}
	return envelope(detail, err, "mission")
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
		if c.live != nil && c.live.modelsDisabled && req["action"] != "abort" {
			return fail(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
		}
		forwardKeys(req, payload, "node_id", "attempt_no", "owner_generation", "action", "comment")
		detail, err := c.request("confirm_workflow_checkpoint", payload, requestLimit)
		return envelope(detail, err, "mission")
	default:
		if c.live != nil {
			return c.resolveLiveApproval(req)
		}
		return c.resolveApproval(req, payload)
	}
}

func (c *Client) resolveApproval(req, payload object) object {
	decision := asString(req["decision"])
	if decision != "approve" && decision != "deny" {
		return fail(invalid("请选择批准或拒绝。"))
	}
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err != nil {
		return fail(err)
	}
	pending := asObject(detail["pending_approval"])
	approvalID := asString(pending["approval_id"])
	if approvalID == "" || req["approval_handle"] != pending["approval_handle"] {
		return fail(&bridgeError{"APPROVAL_NOT_ACTIVE", "该审批已结束或发生变化。"})
	}
	for _, field := range []string{"mission_id", "owner_generation", "operation_summary_sha256"} {
		if fmt.Sprint(req[field]) != fmt.Sprint(pending[field]) {
			return fail(&bridgeError{"APPROVAL_CHANGED", "审批内容已变化，请刷新任务。"})
		}
	}
	if decision == "approve" {
		if c.live != nil {
			if c.live.modelsDisabled {
				return fail(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
			}
			switch pending["operation_kind"] {
			case "file_change", "user_input":
			default:
				return fail(liveUnavailable("当前版本只接受隔离候选的文件变更和人工输入确认。"))
			}
		} else {
			switch pending["operation_kind"] {
			case "merge", "permissions", "command_execution":
				return fail(&bridgeError{"DEMO_ACTION_UNAVAILABLE", "离线演示关闭了合并、外部权限和命令执行。"})
			}
			if !confirmDemoApproval(asString(pending["operation_summary"])) {
				return object{"ok": true, "approved": false, "cancelled": true}
			}
		}
	}
	forwardKeys(pending, payload, "owner_generation", "operation_summary_sha256")
	payload["approval_id"] = approvalID
	payload["decision"] = decision
	// An in-app click cannot attest to a native confirmation. Let the
	// supervisor refuse any operation that requires such a confirmation.
	if c.live == nil {
		payload["human_confirmed_native_dialog"] = decision == "approve"
	}
	_, err = c.request("resolve_approval", payload, requestLimit)
	if err != nil {
		return fail(err)
	}
	return object{"ok": true, "approved": decision == "approve"}
}
