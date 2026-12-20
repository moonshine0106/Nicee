package worker

import (
	"math"
	"path/filepath"
	"regexp"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/missiondb"
)

var (
	versionHeadPattern    = regexp.MustCompile(`^([0-9a-f]{40}|[0-9a-f]{64})$`)
	iterationTokenPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)
	iterationKeyPattern   = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)
	wishNodePattern       = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)
)

func (c *Client) iterationAction(method string, args []any) object {
	arg := argAt(args, 0)
	switch method {
	case "projectNotes":
		if err := c.requireWorkspace(arg); err != nil {
			return fail(err)
		}
		payload := object{"repo_path": c.repo, "workspace_handle": c.live.handle}
		if notes := argAt(args, 1); notes != nil {
			payload["notes"] = notes
		}
		result, err := c.request("project_notes", payload, requestLimit)
		if err != nil {
			return fail(err)
		}
		return object{"ok": true, "notes": result["notes"]}
	case "getVersionFileChanges":
		left, right := c.versionRef(arg), c.versionRef(argAt(args, 1))
		if left == nil || right == nil {
			return fail(&bridgeError{"STALE_VERSION", "版本已变化，请重新选择。"})
		}
		result, err := c.request("version_file_changes", object{
			"repo_path": c.repo, "workspace_handle": c.live.handle, "left": left, "right": right,
		}, requestLimit)
		if err != nil {
			return fail(err)
		}
		return object{"ok": true, "changes": result["changes"], "truncated": result["truncated"]}
	}

	payload, err := c.missionParams(arg)
	if err != nil {
		return fail(err)
	}
	payload["repo_path"] = c.repo
	payload["workspace_handle"] = c.live.handle
	switch method {
	case "getProjectBill":
		bill, err := missiondb.Bill(filepath.Join(c.data, "state"), asString(c.workspace["repo_root"]),
			asString(c.workspace["repo_common_dir"]), asString(c.workspace["repo_common_dir_sha256"]), asString(arg))
		if err != nil {
			return fail(&bridgeError{"BILL_UNAVAILABLE", "读取当前项目的任务账单失败，请确认任务和数据目录仍然可用。"})
		}
		return object{"ok": true, "bill": bill}
	case "advanceQueue":
		if err := c.requireIterationLaunch(); err != nil {
			return fail(err)
		}
		return c.iterationMission("advance_queue", payload, asString(arg))
	case "previewIteration", "submitWish":
		return c.wishAction(method, args, payload)
	default:
		return fail(liveUnavailable("这个操作尚未接入当前版本。"))
	}
}

func (c *Client) versionRef(input any) object {
	ref := asObject(input)
	payload, err := c.missionParams(ref["mission_handle"])
	if err != nil || !validCandidateRef(ref) {
		return nil
	}
	payload["workspace_handle"] = c.live.handle
	forwardKeys(ref, payload, "candidate_id", "candidate_head_sha")
	return payload
}

func validCandidateRef(ref object) bool {
	id, head := asString(ref["candidate_id"]), asString(ref["candidate_head_sha"])
	return iterationKeyPattern.MatchString(id) && versionHeadPattern.MatchString(head)
}

func validIterationChoice(input any, launch bool) bool {
	choice := asObject(input)
	policies := asObject(choice["policies"])
	if policies == nil || len(policies) > 128 {
		return false
	}
	for key, raw := range policies {
		value := asString(raw)
		if !iterationKeyPattern.MatchString(key) || (value != "keep" && value != "flexible" && value != "retired") {
			return false
		}
	}
	source, present := choice["source"]
	if !present {
		return false
	}
	if ref := asObject(source); source != nil && (len(ref) != 2 || !validCandidateRef(ref)) {
		return false
	}
	if !launch {
		return len(choice) == 2
	}
	if len(choice) != 4 || !iterationTokenPattern.MatchString(asString(choice["token"])) {
		return false
	}
	switch asString(choice["route"]) {
	case "auto", "micro", "fix", "feature", "deep", "original":
		return true
	case "competition":
		return extraProvidersEnabled()
	default:
		return false
	}
}

func (c *Client) wishAction(method string, args []any, payload object) object {
	invalidWish := &bridgeError{"INVALID_WISH", "任务状态或续改设置已变化，请刷新后重新提交。"}
	generation, numeric := argAt(args, 1).(float64)
	request := asString(argAt(args, 2))
	if !numeric || generation < 0 || generation > (1<<53)-1 || generation != math.Trunc(generation) ||
		strings.TrimSpace(request) == "" || utf8.RuneCountInString(request) > 2000 {
		return fail(invalidWish)
	}
	payload["owner_generation"], payload["request"] = generation, request
	if method == "previewIteration" {
		choice := argAt(args, 3)
		if !validIterationChoice(choice, false) {
			return fail(invalidWish)
		}
		payload["iteration"] = choice
		preview, err := c.request("preview_iteration", payload, requestLimit)
		return envelope(preview, err, "preview")
	}
	if len(args) < 4 {
		return fail(invalidWish)
	}
	node, choice := args[3], argAt(args, 4)
	if choice != nil && (node != nil || !validIterationChoice(choice, true)) {
		return fail(invalidWish)
	}
	payload["node_id"] = node
	if node != nil {
		if !wishNodePattern.MatchString(asString(node)) {
			return fail(invalidWish)
		}
		if c.live.modelsDisabled {
			return fail(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
		}
		return c.iterationMission("add_requirement", payload, asString(payload["mission_id"]))
	}
	if err := c.requireIterationLaunch(); err != nil {
		return fail(err)
	}
	if choice != nil {
		if extraProvidersEnabled() {
			if err := c.confirmIterationCompetition(payload, asObject(choice)); err != nil {
				return fail(err)
			}
		}
		payload["iteration"] = choice
	}
	return c.iterationMission("continue_wish", payload, "")
}

func (c *Client) confirmIterationCompetition(payload, choice object) error {
	previewRequest := object{"iteration": object{"source": choice["source"], "policies": choice["policies"]}}
	forwardKeys(payload, previewRequest, "mission_id", "owner_generation", "repo_path", "workspace_handle", "request")
	preview, err := c.request("preview_iteration", previewRequest, requestLimit)
	if err != nil {
		return err
	}
	if asString(preview["token"]) != asString(choice["token"]) {
		return &bridgeError{"ITERATION_CHANGED", "版本、需求或路线已变化，请刷新预览后再启动。"}
	}
	route := asString(choice["route"])
	if route == "auto" {
		route = asString(preview["recommended"])
	}
	options, _ := preview["options"].([]any)
	for _, raw := range options {
		option := asObject(raw)
		if option["id"] != route {
			continue
		}
		if option["delivery_mode"] == "competition" {
			if err := c.confirmLiveCompetition(option, true); err != nil {
				return err
			}
			payload["competition_confirmed"] = true
		}
		return nil
	}
	return &bridgeError{"ITERATION_ROUTE_UNAVAILABLE", "所选流程已不可用，请重新选择。"}
}

func (c *Client) requireIterationLaunch() error {
	if c.workspace["git_isolation_ok"] != true {
		return &bridgeError{"WORKSPACE_UNSAFE", "此仓库未通过 Git 隔离检查，请查看工作区提醒。"}
	}
	return c.requireLiveModel()
}

func (c *Client) iterationMission(method string, payload object, expectedID string) object {
	detail, err := c.request(method, payload, requestLimit)
	if err == nil {
		summary := asObject(detail["summary"])
		if expectedID == "" {
			if asString(summary["parent_mission_id"]) != asString(payload["mission_id"]) {
				err = &bridgeError{"MISSION_MISMATCH", "续改任务与原任务不一致，请刷新任务列表。"}
			}
		} else if asString(summary["mission_id"]) != expectedID {
			err = &bridgeError{"MISSION_MISMATCH", "返回的任务与当前任务不一致，请刷新任务列表。"}
		}
		if err == nil && !c.registerLiveDetail(detail) {
			err = &bridgeError{"WORKSPACE_MISMATCH", "任务所属的工作区已变更，请刷新任务列表。"}
		}
	}
	return envelope(detail, err, "mission")
}
