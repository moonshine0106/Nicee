package providers

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"

	"nice.studio/mygo/internal/release"
)

func overlay(dir string, readonly bool) (string, error) {
	temp, e := filepath.EvalSymlinks(os.TempDir())
	if e != nil || inside(dir, temp) {
		return "", invalid
	}
	parent, e := os.MkdirTemp(temp, "nice-acp-")
	if e != nil {
		return "", e
	}
	var b strings.Builder
	for _, id := range strings.Fields("tool-pwsh tool-bash tool-jobs tool-plugin-manager tool-working-directory tool-agent-team tool-subagent-control tool-subagent tool-subagent-fork tool-workflow tool-web tool-skill mcp-resources tool-todo tool-goal plan-mode tool-executor-ptc") {
		fmt.Fprintf(&b, "- id: %s\n  disabled: true\n", id)
	}
	fmt.Fprintf(&b, "- id: tool-fs\n  config:\n    read: true\n    readImage: false\n    write: %t\n    edit: %t\n    applyPatch: %t\n", !readonly, !readonly, !readonly)
	path := filepath.Join(parent, "policy.yml")
	if e = os.WriteFile(path, []byte(b.String()), 0600); e != nil {
		os.RemoveAll(parent)
		return "", e
	}
	return path, nil
}

func native(provider, raw string) string {
	if provider != dsh {
		return raw
	}
	var pair []string
	if json.Unmarshal([]byte(raw), &pair) != nil || len(pair) != 2 || strings.Join(pair, "/") != OpenKodo || strings.Contains(pair[0]+pair[1], "/") {
		return ""
	}
	return OpenKodo
}

type choice struct {
	key, current string
	values       []string
	names        map[string]string
	legacy       bool
}

func (c *choice) add(items []any, field string) {
	for _, v := range items {
		item := obj(v)
		if sub := arr(item["options"]); sub != nil {
			c.add(sub, field)
			continue
		}
		if id := str(item[field]); id != "" {
			c.values = append(c.values, id)
			c.names[id] = first(item, "name", field)
		}
	}
}
func choices(m Object) (map[string]*choice, error) {
	out := map[string]*choice{}
	for _, v := range arr(m["configOptions"]) {
		opt := obj(v)
		id := str(opt["id"])
		role := str(opt["category"])
		if role == "thought_level" || slices.Contains([]string{"thought_level", "reasoning_effort", "reasoning", "effort"}, id) {
			role = "reasoning"
		}
		if role != "reasoning" && role != "model" && role != "mode" {
			role = id
		}
		if role != "reasoning" && role != "model" && role != "mode" {
			continue
		}
		if id == "" || out[role] != nil {
			return nil, invalid
		}
		c := &choice{key: id, current: str(opt["currentValue"]), names: map[string]string{}}
		c.add(arr(opt["options"]), "value")
		out[role] = c
	}
	for role, key := range map[string]string{"model": "Model", "mode": "Mode"} {
		old := obj(m[role+"s"])
		if out[role] != nil || old == nil {
			continue
		}
		c := &choice{key: role, current: str(old["current"+key+"Id"]), names: map[string]string{}, legacy: true}
		c.add(arr(old["available"+key+"s"]), role+"Id")
		out[role] = c
	}
	return out, nil
}

type acpState struct {
	*session
	config map[string]*choice
	locked map[string]string
	tools  map[string]Object
	used   map[string]bool
}

func (a *acpState) check(found map[string]*choice, full bool) error {
	for role, value := range a.locked {
		opt := found[role]
		if opt == nil && !full {
			continue
		}
		if opt == nil || opt.key != a.config[role].key {
			return invalid
		}
		actual := opt.current
		if role == "model" {
			actual = native(a.provider, actual)
		}
		if actual != value {
			return invalid
		}
	}
	return nil
}
func (a *acpState) selectOption(role, value string) error {
	opt := a.config[role]
	if opt == nil {
		return invalid
	}
	actual := value
	if role == "model" {
		actual = native(a.provider, value)
	}
	a.locked[role] = actual
	if opt.current == value && a.provider != agy {
		return nil
	}
	m := Object{"sessionId": a.sid, "configId": opt.key, "value": value}
	if opt.legacy {
		if a.provider != open {
			return invalid
		}
		_, err := a.call("session/set_"+role, Object{"sessionId": a.sid, role + "Id": value})
		return err
	}
	reply, e := a.call("session/set_config_option", m)
	if e != nil {
		return e
	}
	fresh, e := choices(reply)
	if e != nil || a.check(fresh, true) != nil {
		return invalid
	}
	for k, v := range fresh {
		a.config[k] = v
	}
	return nil
}
func (s *session) acp(argv []string) error {
	var connected map[string]bool
	switch s.provider {
	case dsh:
		if !s.ReadOnly {
			s.Prompt = "当前由 Nice 负责 Git 提交和无界面浏览器验收。请只在候选目录用文件工具完成修改，不要运行命令、创建验收脚本或自行启动浏览器。按下文要求返回结果。\n" + s.Prompt
		}
		patch, e := overlay(s.Dir, s.ReadOnly)
		if e != nil {
			return e
		}
		defer os.RemoveAll(filepath.Dir(patch))
		argv = append(argv, "--profile", "acp", "--patch", patch)
	case agy:
		argv = append(argv, "acp", "--sandbox")
	case open:
		connected = map[string]bool{}
		reply, err := s.cliJSON(append(slices.Clone(argv), "auth", "list", "--format", "json", "--standalone"))
		if err != nil {
			return authRequired
		}
		rows := arr(reply)
		if rows == nil {
			rows = arr(obj(reply)["integrations"])
		}
		for _, v := range rows {
			for _, c := range arr(obj(v)["connections"]) {
				if obj(c)["type"] == "credential" && str(obj(c)["id"]) != "" {
					connected[str(obj(v)["id"])] = true
				}
			}
		}
		if len(connected) == 0 {
			return authRequired
		}
		argv = append(argv, "acp")
	}
	if err := s.start(argv); err != nil {
		return err
	}
	defer s.proc.close()
	init, e := s.call("initialize", Object{"protocolVersion": 1, "clientCapabilities": Object{}, "clientInfo": Object{"name": "nice", "version": release.Version}})
	if e != nil {
		return e
	}
	if init["protocolVersion"] != json.Number("1") {
		return protocol
	}
	s.version = str(obj(init["agentInfo"])["version"])
	if len(s.InlineImages) > 0 && obj(obj(init["agentCapabilities"])["promptCapabilities"])["image"] != true {
		return errors.New("当前 ACP 模型不支持图片附件")
	}
	r, e := s.call("session/new", Object{"cwd": s.Dir, "mcpServers": []any{}})
	if e != nil {
		return e
	}
	s.sid = str(r["sessionId"])
	found, e := choices(r)
	if s.sid == "" || e != nil || found["model"] == nil {
		return invalid
	}
	model := found["model"]
	effort := found["reasoning"]
	levels := []string{"off"}
	if effort != nil {
		levels = effort.values
	} else if s.provider != open {
		return invalid
	}
	if s.provider == dsh && native(dsh, model.current) != OpenKodo {
		return invalid
	}
	selected := ""
	for _, raw := range model.values {
		id := native(s.provider, raw)
		if id == "" || s.provider == open && !connected[strings.SplitN(id, "/", 2)[0]] {
			continue
		}
		label := model.names[raw]
		if s.provider == dsh {
			if native(dsh, label) != "" || label == id || label == strings.TrimPrefix(id, "openkodo/") || len(s.catalog) > 0 {
				return invalid
			}
		}
		s.addModel(id, label, levels)
		if id == s.model {
			selected = raw
		}
	}
	if s.model == "" {
		return nil
	}
	if selected == "" || !permitted(s.provider, s.model) {
		return invalid
	}
	a := acpState{s, found, map[string]string{}, map[string]Object{}, map[string]bool{}}
	if e := a.selectOption("model", selected); e != nil {
		return e
	}
	if c := found["reasoning"]; c != nil {
		if !slices.Contains(c.values, s.effort) {
			return invalid
		}
		if e := a.selectOption("reasoning", s.effort); e != nil {
			return e
		}
	} else if s.effort != "off" {
		return invalid
	}
	if mode := found["mode"]; mode != nil {
		wanted := []string{"default", "build", "code", "workspace-write", "agent"}
		if s.ReadOnly {
			wanted = []string{"plan", "read-only", "readonly", "ask"}
		}
		for _, v := range wanted {
			if slices.Contains(mode.values, v) {
				if err := a.selectOption("mode", v); err != nil {
					return err
				}
				break
			}
		}
		if a.locked["mode"] == "" {
			return invalid
		}
	} else if s.provider != dsh {
		return invalid
	}
	s.onEvent = a.update
	s.onRequest = a.permission
	blocks, e := s.blocks()
	if e != nil {
		return e
	}
	result, e := s.call("session/prompt", Object{"sessionId": s.sid, "prompt": blocks})
	if e != nil {
		return e
	}
	if result["stopReason"] != "end_turn" {
		return protocol
	}
	s.usage = obj(result["usage"])
	return nil
}
func (a *acpState) update(method string, p Object) error {
	if method != "session/update" {
		return nil
	}
	if p["sessionId"] != a.sid {
		return invalid
	}
	u := obj(p["update"])
	switch u["sessionUpdate"] {
	case "agent_message_chunk":
		content := obj(u["content"])
		if content["type"] == "text" {
			return a.appendText(str(content["text"]))
		}
	case "config_option_update":
		found, e := choices(u)
		if e != nil {
			return e
		}
		return a.check(found, a.provider == dsh)
	case "current_mode_update":
		if a.locked["mode"] != "" && a.locked["mode"] != u["currentModeId"] {
			return invalid
		}
	case "tool_call", "tool_call_update":
		id := str(u["toolCallId"])
		if id == "" {
			return invalid
		}
		tool := a.tools[id]
		if tool == nil {
			tool = Object{}
			a.tools[id] = tool
		} else if u["sessionUpdate"] == "tool_call" {
			return invalid
		}
		for k, v := range u {
			if slices.Contains([]string{"title", "name", "rawInput", "args", "kind", "locations"}, k) && tool[k] != nil && !reflect.DeepEqual(v, tool[k]) {
				return invalid
			}
			tool[k] = v
		}
		status := str(tool["status"])
		if slices.Contains([]string{"done", "completed", "succeeded", "failed", "error", "cancelled", "rejected"}, status) {
			a.used[id] = true
		}
		if slices.Contains([]string{"done", "completed", "succeeded"}, status) {
			category, _, paths, ok := toolDetails(tool)
			if a.ReadOnly && (category == "file_change" || category == "command_execution" || a.provider == dsh && (!ok || category != "permissions")) {
				return invalid
			}
			if a.provider == dsh && (!ok || category == "command_execution") {
				return invalid
			}
			for _, path := range paths {
				if _, ok := a.resolve(path); !ok {
					return invalid
				}
			}
		}
	}
	return nil
}
func (a *acpState) permission(method string, p Object) (Object, error) {
	if method != "session/request_permission" {
		return nil, nil
	}
	reply := func(id string) Object {
		if id == "" {
			return Object{"outcome": Object{"outcome": "cancelled"}}
		}
		return Object{"outcome": Object{"outcome": "selected", "optionId": id}}
	}
	yes, no := optionIDs(arr(p["options"]))
	if a.ReadOnly || p["sessionId"] != a.sid || yes == "" {
		return reply(no), nil
	}
	tool := obj(p["toolCall"])
	if id, has := tool["toolCallId"]; has {
		if str(id) == "" || a.used[str(id)] {
			return reply(no), nil
		}
		a.used[str(id)] = true
		for _, k := range []string{"kind", "name", "title", "rawInput", "args", "locations"} {
			prior := a.tools[str(id)][k]
			if prior != nil {
				if v, exists := tool[k]; exists && !reflect.DeepEqual(v, prior) {
					return reply(no), nil
				}
				tool[k] = prior
			}
		}
	}
	category, cmd, paths, ok := toolDetails(tool)
	if !ok || a.provider == dsh && category == "command_execution" {
		return reply(no), nil
	}
	if a.ask(method, category, first(tool, "title", "name", "kind"), cmd, paths) {
		return reply(yes), nil
	}
	return reply(no), nil
}
