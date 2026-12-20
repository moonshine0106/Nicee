package worker

import (
	"encoding/json"
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"
)

func (c *Client) webGateCommands() [][]string {
	return [][]string{{"nice:check-web"}}
}

func normalizeGateArgv(input any) ([][]string, error) {
	commands := [][]string{}
	if input == nil {
		return commands, nil
	}
	rows, ok := input.([]any)
	if !ok || len(rows) > 20 {
		return nil, invalid("测试命令须为参数数组，最多 20 条。")
	}
	var total int
	for _, raw := range rows {
		row, ok := raw.([]any)
		if !ok || len(row) == 0 || len(row) > 64 {
			return nil, invalid("每条测试命令需要包含程序和最多 63 个参数。")
		}
		argv := make([]string, len(row))
		for i, raw := range row {
			arg, ok := raw.(string)
			if !ok || !utf8.ValidString(arg) || len(arg) > 4096 || strings.ContainsFunc(arg, unicode.IsControl) ||
				(i == 0 && (strings.TrimSpace(arg) == "" || arg != strings.TrimSpace(arg))) {
				return nil, invalid("测试命令含无效的程序名或参数。")
			}
			total += len(arg) + 4
			argv[i] = arg
		}
		commands = append(commands, argv)
	}
	if total > 8192 {
		return nil, invalid("测试命令太长，无法在确认窗口中完整显示。")
	}
	return commands, nil
}

// prepareGatePayload freezes the launch settings. Only execution entry points
// pass authorize, so a planning preview can never authorize command execution.
func (c *Client) prepareGatePayload(req, payload object, allowWrite, authorize bool) error {
	mode := asString(req["gate_mode"])
	if req["gate_mode"] == nil {
		mode = "local"
	}
	if mode != "local" && mode != "strict_offline" {
		return invalid("请选择本地或严格断网测试。")
	}
	source := asString(req["gate_source"])
	if req["gate_source"] != nil && source != "manual" && source != "auto" {
		return invalid("测试命令来源无效。")
	}
	commands, err := normalizeGateArgv(req["gate_commands"])
	if err != nil {
		return err
	}
	kind := asString(req["gate_kind"])
	if req["gate_kind"] == nil {
		kind = "web"
		if len(commands) > 0 {
			kind = "custom"
		} else if source == "auto" {
			kind = "auto"
		}
	}
	if !allowWrite {
		if len(commands) != 0 || req["gate_kind"] != nil && kind != "web" {
			return invalid("只读任务不会执行测试命令。")
		}
		payload["gate_mode"], payload["gate_source"], payload["gate_commands"] = mode, "manual", [][]string{}
		return nil
	}
	payload["gate_mode"], payload["gate_source"] = mode, "manual"
	delete(payload, "gate_commands_confirmed_native_dialog")
	switch kind {
	case "web":
		if len(commands) != 0 {
			return invalid("内置网页检查由应用提供，请清空测试命令。")
		}
		payload["gate_commands"] = c.webGateCommands()
	case "auto":
		if len(commands) != 0 {
			return invalid("自动检测模式请清空测试命令。")
		}
		payload["gate_source"], payload["gate_commands"] = "auto", commands
	case "custom":
		if len(commands) == 0 {
			return invalid("请输入至少一条测试命令。")
		}
		if authorize {
			if err := c.confirmGateCommands(mode, commands); err != nil {
				return err
			}
			payload["gate_commands_confirmed_native_dialog"] = true
		}
		payload["gate_commands"] = commands
	default:
		return invalid("请选择内置网页检查、自动检测或自定义测试。")
	}
	return nil
}

func (c *Client) confirmGateCommands(mode string, commands [][]string) error {
	if c.live.confirm == nil {
		return &bridgeError{"NATIVE_AUTH_REQUIRED", "请在桌面程序中确认测试命令。"}
	}
	modeLabel := "本地运行，可以访问本机资源"
	if mode == "strict_offline" {
		modeLabel = "严格断网，必须通过隔离环境检查"
	}
	var summary strings.Builder
	fmt.Fprintf(&summary, "项目 %s\n执行方式：%s\n以下命令将在该任务的候选工作树中运行：\n", c.repo, modeLabel)
	for i, argv := range commands {
		display, err := json.Marshal(argv)
		if err != nil {
			return err
		}
		fmt.Fprintf(&summary, "\n%d. %s", i+1, display)
	}
	if !c.live.confirm("确认测试命令", summary.String()) {
		return &bridgeError{"NATIVE_AUTH_DECLINED", "已取消执行这些测试命令。"}
	}
	return nil
}

func (c *Client) configureWorkflowGates(args []any) object {
	req := asObject(argAt(args, 0))
	payload, err := c.missionParams(req["mission_handle"])
	if err != nil {
		return fail(err)
	}
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err != nil {
		return fail(err)
	}
	if !c.registerLiveDetail(detail) {
		return fail(&bridgeError{"WORKSPACE_MISMATCH", "任务不属于当前工作区。"})
	}
	run := asObject(detail["workflow_run"])
	if run == nil || run["status"] == "running" {
		return fail(&bridgeError{"MISSION_ALREADY_RUNNING", "请等任务结束或暂停后再改测试命令。"})
	}
	settings := object{"gate_mode": run["gate_mode"]}
	forwardKeys(req, settings, "gate_kind", "gate_commands")
	if settings["gate_kind"] == "auto" {
		return fail(invalid("启动任务时可以选择自动检测测试。"))
	}
	payload["owner_generation"] = asObject(detail["summary"])["owner_generation"]
	payload["expected_gate_commands_sha256"] = run["gate_commands_sha256"]
	payload["repo_path"], payload["workspace_handle"] = c.repo, c.live.handle
	if err := c.prepareGatePayload(settings, payload, true, true); err != nil {
		return fail(err)
	}
	result, err := c.request("configure_workflow_gates", payload, requestLimit)
	return envelope(result, err, "mission")
}
