package worker

import (
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode"
)

var recoveryNodeID = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)
var recoveryPolicyID = regexp.MustCompile(`^pol_[A-Za-z0-9_-]{6,64}$`)
var recoveryGitSHA = regexp.MustCompile(`^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)

func recoveryInteger(v any) float64 {
	n, valid := v.(float64)
	if !valid || n < 1 || n > 9007199254740991 || math.Trunc(n) != n {
		return 0
	}
	return n
}

func (c *Client) recoveryAction(method string, args []any) object {
	if c.live == nil {
		return fail(liveUnavailable("请在已绑定项目的桌面会话使用恢复和项目权限。"))
	}
	arg := argAt(args, 0)
	req := asObject(arg)
	switch method {
	case "getProjectPolicy", "signProjectPolicy", "revokeProjectPolicy":
		return c.projectPolicyAction(method, arg)
	}

	if req == nil || recoveryInteger(req["owner_generation"]) == 0 {
		return fail(invalid("任务恢复请求缺少有效的归属代次。"))
	}
	if (method == "recoverWorkflowWriteNode" || method == "authorizeWorkflowCandidateProtectedPaths") &&
		asString(req["mission_id"]) == "" {
		return fail(invalid("请求缺少任务标识。"))
	}
	payload, detail, err := c.currentRecoveryMission(req)
	if err != nil {
		return fail(err)
	}
	action := asString(req["action"])
	prompt := ""
	var rpc string
	switch method {
	case "recoverMission":
		rpc = "recover_mission"
		switch action {
		case "resume", "abort":
			if req["confirm_takeover"] == true {
				return fail(invalid("该操作不能强制接管旧任务。"))
			}
		case "force_takeover":
			if asObject(detail["summary"])["pause_reason"] != "OWNER_TREE_EXIT_UNPROVEN" {
				return fail(&bridgeError{"INVALID_RECOVERY_STATE", "只有等待确认旧进程退出的任务可以强制接管。"})
			}
			prompt = "请确认原任务的工作树进程均已退出，再强制接管。"
		default:
			return fail(invalid("请选择继续、终止或强制接管。"))
		}
		payload["action"] = action
	case "recoverWorkflowWriteNode", "resumeWorkflowQuotaNode":
		node, nodeErr := recoveryNode(req, detail)
		if nodeErr != nil {
			return fail(nodeErr)
		}
		forwardKeys(req, payload, "node_id", "attempt_no")
		if method == "resumeWorkflowQuotaNode" {
			rpc = "resume_workflow_quota_node"
			if node["status"] != "awaiting_human" || node["error_code"] != "PROVIDER_QUOTA_EXHAUSTED" {
				return fail(&bridgeError{"NODE_NOT_QUOTA_PAUSED", "该节点当前未因额度不足暂停。"})
			}
			if raw, present := req["clear_cooldown"]; present {
				if clear, valid := raw.(bool); valid {
					payload["clear_cooldown"] = clear
				} else {
					return fail(invalid("清除额度冷却的选项无效。"))
				}
			}
		} else {
			rpc = "recover_workflow_write_node"
			labels := map[string]string{
				"adopt_committed_candidate": "采纳工作树已提交的候选",
				"commit_and_continue":       "提交工作树中尚未提交的修改并继续",
				"retry_clean":               "清理当前工作树并重跑这个节点",
				"abort":                     "清理当前工作树并中止这个节点",
			}
			label := labels[action]
			if label == "" {
				return fail(invalid("写入节点恢复方式无效。"))
			}
			if node["status"] != "paused_unknown" {
				return fail(&bridgeError{"INVALID_RECOVERY_STATE", "该写入节点已离开中断恢复状态。"})
			}
			info := asObject(node["conflict_info"])
			prompt = fmt.Sprintf("%s\n节点 %s，第 %v 次尝试\n探测状态 %q\n当前提交 %q\n工作树 %q",
				label, node["node_id"], node["attempt_no"], info["probe_state"], asString(info["head_sha"]), asString(info["worktree_path"]))
			payload["action"] = action
		}
	case "authorizeWorkflowCandidateProtectedPaths":
		rpc = "authorize_workflow_candidate_protected_paths"
		approved, valid := req["approved"].(bool)
		if !valid {
			return fail(invalid("请选择授权或拒绝。"))
		}
		candidate, candidateErr := recoveryProtectedCandidate(req, detail)
		if candidateErr != nil {
			return fail(candidateErr)
		}
		paths, _ := candidate["protected_paths_touched"].([]any)
		if approved {
			quotedPaths, _ := json.Marshal(paths)
			prompt = fmt.Sprintf("确认候选 %s 修改这些受保护路径？\n候选提交 %s\n目标基线 %s\n路径 %s",
				candidate["candidate_id"], candidate["candidate_head_sha"], candidate["target_base_commit_sha"], quotedPaths)
		}
		if comment, present := req["comment"]; present {
			value, valid := comment.(string)
			if !valid || len(value) > 2000 {
				return fail(invalid("授权备注无效。"))
			}
			payload["comment"] = value
		}
		forwardKeys(req, payload, "candidate_id", "approved", "expected_candidate_head_sha", "expected_target_base_sha")
	default:
		return fail(liveUnavailable("无效的任务恢复操作。"))
	}

	safeAbort := method == "recoverMission" && action == "abort"
	if c.live.modelsDisabled && !safeAbort {
		return fail(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
	}
	if prompt != "" {
		context := fmt.Sprintf("\n\n项目 %s\n任务 %s，归属代次 %v", c.repo, payload["mission_id"], payload["owner_generation"])
		if len(prompt)+len(context) > 10_000 || strings.ContainsRune(prompt+context, 0) ||
			strings.ContainsFunc(prompt+context, func(r rune) bool { return unicode.In(r, unicode.Cf, unicode.Zl, unicode.Zp) }) {
			return fail(invalid("原生确认内容包含无法安全展示的字符或长度。"))
		}
		if c.live.confirm == nil || !c.live.confirm(method, prompt+context) {
			return nativeRecoveryDeclined()
		}
		_, refreshed, refreshErr := c.currentRecoveryMission(req)
		if refreshErr != nil {
			return fail(refreshErr)
		}
		if !sameRecoveryConfirmation(method, req, detail, refreshed) {
			return fail(&bridgeError{"RECOVERY_CONFIRMATION_STALE", "确认期间任务状态发生变化，请刷新后重试。"})
		}
		payload["human_confirmed_native_dialog"] = true
	}
	out, err := c.request(rpc, payload, requestLimit)
	if err == nil && !c.registerLiveDetail(out) {
		err = &bridgeError{"WORKSPACE_MISMATCH", "恢复结果与当前项目不一致，请刷新任务。"}
	}
	return envelope(out, err, "mission")
}

func nativeRecoveryDeclined() object {
	return object{"ok": false, "cancelled": true, "error": &bridgeError{"NATIVE_AUTH_DECLINED", "未确认这项操作。"}}
}

func (c *Client) currentRecoveryMission(req object) (object, object, error) {
	payload, err := c.missionParams(req["mission_handle"])
	if err != nil {
		return nil, nil, err
	}
	if id, present := req["mission_id"]; present && asString(id) != payload["mission_id"] {
		return nil, nil, invalid("任务标识与当前任务不一致。")
	}
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err != nil {
		return nil, nil, err
	}
	if asObject(detail["summary"])["mission_id"] != payload["mission_id"] || !c.registerLiveDetail(detail) {
		return nil, nil, &bridgeError{"WORKSPACE_MISMATCH", "任务不属于当前绑定的项目。"}
	}
	if asObject(detail["summary"])["owner_generation"] != req["owner_generation"] {
		return nil, nil, &bridgeError{"STALE_GENERATION", "任务已由新的进程接管，请刷新后重试。"}
	}
	payload["owner_generation"] = req["owner_generation"]
	payload["repo_path"] = c.repo
	payload["workspace_handle"] = c.live.handle
	return payload, detail, nil
}

func recoveryNode(req, detail object) (object, error) {
	nodeID := asString(req["node_id"])
	attempt := recoveryInteger(req["attempt_no"])
	if !recoveryNodeID.MatchString(nodeID) || attempt == 0 {
		return nil, invalid("节点标识或尝试次数无效。")
	}
	list, _ := asObject(detail["workflow_run"])["nodes"].([]any)
	var latest object
	for _, entry := range list {
		node := asObject(entry)
		if node["node_id"] == nodeID && recoveryInteger(node["attempt_no"]) > recoveryInteger(latest["attempt_no"]) {
			latest = node
		}
	}
	if latest == nil || latest["attempt_no"] != attempt {
		return nil, &bridgeError{"STALE_NODE_ATTEMPT", "该节点的尝试次数已变化，请刷新任务。"}
	}
	return latest, nil
}

func recoveryProtectedCandidate(req, detail object) (object, error) {
	id := asString(req["candidate_id"])
	head, base := asString(req["expected_candidate_head_sha"]), asString(req["expected_target_base_sha"])
	if id == "" || !recoveryGitSHA.MatchString(head) || !recoveryGitSHA.MatchString(base) {
		return nil, invalid("受保护路径授权需要候选和目标基线的完整提交 SHA。")
	}
	var found object
	candidates, _ := asObject(detail["workflow_run"])["candidates"].([]any)
	for _, item := range candidates {
		candidate := asObject(item)
		if candidate["has_inflight_merge"] == true {
			return nil, &bridgeError{"UNRESOLVED_MERGE_AUTHORIZATION", "当前任务还有未完成的合并记录，请先处理。"}
		}
		if candidate["candidate_id"] == id && candidate["mission_id"] == asObject(detail["summary"])["mission_id"] {
			found = candidate
		}
	}
	if found == nil || found["candidate_head_sha"] != head || found["target_base_commit_sha"] != base {
		return nil, &bridgeError{"HASH_MISMATCH", "候选或目标基线已变化，请刷新后重新核对。"}
	}
	paths, _ := found["protected_paths_touched"].([]any)
	if len(paths) == 0 || found["protected_authorized"] == true || found["status"] != "active" {
		return nil, &bridgeError{"INVALID_RECOVERY_STATE", "该候选没有待授权的受保护路径。"}
	}
	return found, nil
}

func sameRecoveryConfirmation(method string, req, before, after object) bool {
	switch method {
	case "recoverMission":
		a, b := asObject(before["summary"]), asObject(after["summary"])
		return a["pause_reason"] == b["pause_reason"] && a["status"] == b["status"]
	case "recoverWorkflowWriteNode":
		a, _ := recoveryNode(req, before)
		b, err := recoveryNode(req, after)
		return err == nil && a["status"] == b["status"] &&
			objectJSON(a["conflict_info"]) == objectJSON(b["conflict_info"])
	case "authorizeWorkflowCandidateProtectedPaths":
		a, _ := recoveryProtectedCandidate(req, before)
		b, err := recoveryProtectedCandidate(req, after)
		return err == nil && objectJSON(a["protected_paths_touched"]) == objectJSON(b["protected_paths_touched"])
	}
	return false
}

func objectJSON(value any) string {
	encoded, _ := json.Marshal(value)
	return string(encoded)
}

func (c *Client) projectPolicyAction(method string, arg any) object {
	req := asObject(arg)
	handle := arg
	if method != "getProjectPolicy" {
		handle = req["workspace_handle"]
	}
	if err := c.requireWorkspace(handle); err != nil {
		return fail(err)
	}
	payload := object{"repo_path": c.repo, "workspace_handle": c.live.handle}
	rpc, timeout := "get_project_policy", requestLimit
	switch method {
	case "signProjectPolicy":
		if c.workspace["git_isolation_ok"] != true {
			return fail(&bridgeError{"WORKSPACE_UNSAFE", "请先解决项目的 Git 隔离问题。"})
		}
		terms, err := c.projectPolicyTerms(req)
		if err != nil {
			return fail(err)
		}
		for key, value := range terms {
			payload[key] = value
		}
		// Go displays the canonical signed record in its native consent dialog.
		rpc, timeout = "sign_project_policy", 7*time.Minute
	case "revokeProjectPolicy":
		id := asString(req["policy_id"])
		if !recoveryPolicyID.MatchString(id) {
			return fail(invalid("项目权限标识无效。"))
		}
		reason := strings.TrimSpace(asString(req["reason"]))
		if len(reason) > 2000 {
			return fail(invalid("撤销原因过长。"))
		}
		payload["policy_id"] = id
		payload["reason"] = reason
		rpc = "revoke_project_policy"
	}
	out, err := c.request(rpc, payload, timeout)
	if err != nil {
		if typed, ok := err.(*bridgeError); rpc == "sign_project_policy" && ok && typed.Code == "NATIVE_CONFIRMATION_REQUIRED" {
			return nativeRecoveryDeclined()
		}
		return fail(err)
	}
	out["ok"] = true
	c.describePolicyGate(asObject(out["policy"]))
	if history, ok := out["policies"].([]any); ok {
		for _, item := range history {
			c.describePolicyGate(asObject(item))
		}
	}
	return out
}

func (c *Client) projectPolicyTerms(req object) (object, error) {
	for _, field := range []string{"allow_network", "auto_merge_local"} {
		if value, present := req[field]; present && value != false {
			return nil, invalid("项目权限只能用于隔离工作树里的文件写入。")
		}
	}
	gates, err := c.policyGateCommands(req)
	if err != nil {
		return nil, err
	}
	prefixes, ok := policyCommandPrefixes(req["allowed_command_prefixes"])
	if !ok {
		return nil, invalid("命令前缀必须是有效的参数数组。")
	}
	globs, valid := req["allowed_write_globs"].([]any)
	if !valid || len(globs) == 0 || len(globs) > 32 {
		return nil, invalid("请输入 1 到 32 个可写路径规则。")
	}
	for _, item := range globs {
		pattern := strings.TrimSpace(asString(item))
		if pattern == "" || len(pattern) > 768 || strings.ContainsAny(pattern, "\x00\r\n") {
			return nil, invalid("可写路径规则无效。")
		}
	}
	expiry, err := time.Parse(time.RFC3339, asString(req["expires_at"]))
	if err != nil || !expiry.After(time.Now()) {
		return nil, invalid("请选择将来的项目权限到期时间。")
	}
	counts := object{"max_calls_per_mission": 16, "max_concurrency": 2}
	for field, limit := range map[string]float64{"max_calls_per_mission": 64, "max_concurrency": 4} {
		if value, present := req[field]; present {
			n := recoveryInteger(value)
			if n == 0 || n > limit {
				return nil, invalid(fmt.Sprintf("%s 超出允许的范围。", field))
			}
			counts[field] = n
		}
	}
	branch := strings.TrimSpace(asString(req["target_branch"]))
	if branch == "" || len(branch) > 256 || strings.ContainsFunc(branch, unicode.IsControl) {
		return nil, invalid("项目权限需要指定当前检出的目标分支。")
	}
	return object{
		"target_branch": branch, "allowed_write_globs": globs,
		"allowed_command_prefixes": prefixes, "gate_commands": gates,
		"max_calls_per_mission": counts["max_calls_per_mission"], "max_concurrency": counts["max_concurrency"],
		"allow_network": false, "auto_merge_local": false, "expires_at": expiry.UTC().Format(time.RFC3339Nano),
	}, nil
}

func (c *Client) policyGateCommands(req object) ([][]string, error) {
	commands, err := normalizeGateArgv(req["gate_commands"])
	if err != nil {
		return nil, err
	}
	kind := asString(req["gate_kind"])
	if kind == "auto" || req["gate_source"] == "auto" {
		return nil, &bridgeError{"POLICY_DYNAMIC_GATES", "自动探测可能改变验收命令，请使用固定门禁签署项目权限。"}
	}
	if _, present := req["gate_kind"]; !present {
		if req["gate_commands"] == nil {
			return c.webGateCommands(), nil
		}
		return commands, nil
	}
	switch kind {
	case "web":
		if len(commands) == 0 {
			return c.webGateCommands(), nil
		}
	case "none":
		if len(commands) == 0 {
			return commands, nil
		}
	case "custom":
		if len(commands) > 0 {
			return commands, nil
		}
	}
	return nil, invalid("验收类型与所填命令不一致。")
}

func policyCommandPrefixes(raw any) ([][]string, bool) {
	rows := [][]string{}
	if raw == nil {
		return rows, true
	}
	data, ok := raw.([]any)
	if !ok || len(data) > 32 {
		return nil, false
	}
	for _, item := range data {
		values, ok := item.([]any)
		if !ok || len(values) == 0 || len(values) > 16 {
			return nil, false
		}
		row := make([]string, 0, len(values))
		for _, value := range values {
			arg := strings.TrimSpace(asString(value))
			if arg == "" || len(arg) > 128 || strings.ContainsFunc(arg, unicode.IsControl) {
				return nil, false
			}
			row = append(row, arg)
		}
		rows = append(rows, row)
	}
	return rows, true
}

func (c *Client) describePolicyGate(policy object) {
	commands, ok := policy["frozen_gate_commands"].([]any)
	if !ok {
		return
	}
	switch {
	case len(commands) == 0:
		policy["gate_kind"] = "none"
	case slices.Equal(recoveryPolicyCommandSignatures(commands), recoveryCommandSignatures(c.webGateCommands())):
		policy["gate_kind"] = "web"
	default:
		policy["gate_kind"] = "custom"
	}
}

func (c *Client) bindLaunchProjectPolicy(req, payload object) error {
	if req["project_policy_id"] == nil {
		return nil
	}
	id := asString(req["project_policy_id"])
	if !recoveryPolicyID.MatchString(id) {
		return invalid("项目权限标识无效。")
	}
	if payload["gate_source"] == "auto" {
		return &bridgeError{"POLICY_DYNAMIC_GATES", "自动探测门禁无法绑定项目权限，请选择固定验收。"}
	}
	launchCommands, validLaunch := payload["gate_commands"].([][]string)
	if !validLaunch {
		return invalid("任务门禁命令格式无效。")
	}
	out, err := c.request("get_project_policy", object{"repo_path": c.repo, "workspace_handle": c.live.handle}, requestLimit)
	if err != nil {
		return err
	}
	active := asObject(out["policy"])
	commands, valid := active["frozen_gate_commands"].([]any)
	if active["policy_id"] != id || active["currently_valid"] != true || active["signed_by_human"] != true ||
		active["allow_network"] != false || active["auto_merge_local"] != false || !valid ||
		!slices.Equal(recoveryPolicyCommandSignatures(commands), recoveryCommandSignatures(launchCommands)) {
		return &bridgeError{"PROJECT_POLICY_INACTIVE", "项目权限已变化、已到期或与当前验收配置不一致，请刷新项目权限。"}
	}
	payload["project_policy_id"] = id
	return nil
}

func recoveryPolicyCommandSignatures(commands []any) []string {
	out := make([]string, 0, len(commands))
	for _, item := range commands {
		out = append(out, objectJSON(asObject(item)["argv"]))
	}
	return out
}

func recoveryCommandSignatures(commands [][]string) []string {
	out := make([]string, 0, len(commands))
	for _, argv := range commands {
		out = append(out, objectJSON(argv))
	}
	return out
}
