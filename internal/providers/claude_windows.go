package providers

import (
	"crypto/rand"
	"fmt"
	"slices"
	"strings"
)

func uuid() string {
	var id [16]byte
	rand.Read(id[:])
	id[6] = id[6]&15 | 64
	id[8] = id[8]&63 | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
}
func (s *session) claude(argv []string) error {
	auth, err := s.cliJSON(append(slices.Clone(argv), "auth", "status", "--json"))
	if err != nil || obj(auth)["loggedIn"] != true {
		return authRequired
	}
	s.sid = uuid()
	tools := "Read,Glob,Grep"
	if !s.ReadOnly {
		tools += ",Edit,Write,Bash"
	}
	argv = append(argv, "-p", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json", "--include-partial-messages", "--permission-prompt-tool", "stdio", "--permission-mode", "default", "--tools", tools, "--strict-mcp-config", "--no-session-persistence", "--session-id", s.sid)
	if s.model != "" && s.model != "default" {
		argv = append(argv, "--model", s.model)
	}
	if s.effort != "" && s.effort != "off" {
		argv = append(argv, "--effort", s.effort)
	}
	if err := s.start(argv); err != nil {
		return err
	}
	defer s.proc.close()
	init := uuid()
	if err := s.proc.send(Object{"type": "control_request", "request_id": init, "request": Object{"subtype": "initialize", "hooks": Object{}}}); err != nil {
		return err
	}
	for {
		m, e := s.proc.read()
		if e != nil {
			return e
		}
		if m["type"] == "system" {
			continue
		}
		reply := obj(m["response"])
		if m["type"] != "control_response" || reply["request_id"] != init || reply["subtype"] != "success" {
			return invalid
		}
		data := obj(reply["response"])
		s.version = str(data["version"])
		for _, raw := range arr(data["models"]) {
			row := obj(raw)
			var levels []string
			if row["supportsEffort"] != false {
				for _, v := range arr(row["supportedEffortLevels"]) {
					if slices.Contains([]string{"low", "medium", "high", "xhigh", "max"}, str(v)) {
						levels = append(levels, str(v))
					}
				}
			}
			if len(levels) == 0 {
				levels = []string{"off"}
			}
			s.addModel(str(row["value"]), first(row, "displayName", "value"), levels)
		}
		break
	}
	if s.model == "" {
		return nil
	}
	if !s.supported() {
		return invalid
	}
	var content any = s.Prompt
	if len(s.Images)+len(s.InlineImages) > 0 {
		blocks, e := s.blocks()
		if e != nil {
			return e
		}
		content = blocks
	}
	if err := s.proc.send(Object{"type": "user", "session_id": s.sid, "parent_tool_use_id": nil, "message": Object{"role": "user", "content": content}}); err != nil {
		return err
	}
	pending := map[string]bool{}
	for {
		m, e := s.proc.read()
		if e != nil {
			return e
		}
		if m["session_id"] != nil && m["session_id"] != s.sid {
			return invalid
		}
		switch m["type"] {
		case "system":
			id := strings.ToLower(str(m["model"]))
			if id != "" && (strings.Contains(id, "deepseek") || strings.Contains(id, "openkodo") || id != s.model && !slices.Contains([]string{"default", "sonnet", "opus", "haiku", "opusplan"}, s.model)) {
				return invalid
			}
		case "control_request":
			if err := s.claudePermission(m); err != nil {
				return err
			}
		case "stream_event":
			delta := obj(obj(m["event"])["delta"])
			if delta["type"] == "text_delta" {
				s.progress(str(delta["text"]))
			}
		case "assistant", "user":
			for _, v := range arr(obj(m["message"])["content"]) {
				block := obj(v)
				if block["type"] == "tool_use" {
					name := str(block["name"])
					if !slices.Contains(strings.Split(tools, ","), name) || str(block["id"]) == "" {
						return invalid
					}
					pending[str(block["id"])] = true
				}
				if block["type"] == "tool_result" {
					delete(pending, str(block["tool_use_id"]))
				}
			}
		case "result":
			if m["subtype"] != "success" || m["is_error"] != false || len(pending) > 0 || m["stop_reason"] != nil && m["stop_reason"] != "end_turn" && m["stop_reason"] != "stop_sequence" {
				return protocol
			}
			s.text.WriteString(str(m["result"]))
			s.usage = obj(m["usage"])
			return nil
		}
	}
}
func (s *session) claudePermission(m Object) error {
	id := str(m["request_id"])
	r := obj(m["request"])
	if id == "" {
		return protocol
	}
	response := Object{"subtype": "error", "request_id": id, "error": "Unsupported control request"}
	if r["subtype"] == "can_use_tool" {
		name := str(r["tool_name"])
		args := obj(r["input"])
		category, cmd, paths, ok := toolDetails(Object{"name": name, "args": args})
		answer := Object{"behavior": "deny", "message": "Nice 拒绝了这次操作"}
		if args != nil && ok && slices.Contains(strings.Fields("Read Glob Grep Edit Write Bash"), name) && s.ask("can_use_tool", category, "Claude Code · "+name, cmd, paths) {
			answer = Object{"behavior": "allow", "updatedInput": args}
		}
		response = Object{"subtype": "success", "request_id": id, "response": answer}
	}
	if s.proc.fault != nil {
		return s.proc.fault
	}
	return s.proc.send(Object{"type": "control_response", "response": response})
}
