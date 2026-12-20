package providers

import (
	"path/filepath"
	"slices"
	"strings"

	"nice.studio/mygo/internal/release"
)

type codexState struct {
	*session
	turn, final string
	done        bool
	items       map[string]Object
}

func (s *session) codex(argv []string) error {
	if err := s.start(append(argv, "app-server", "--stdio")); err != nil {
		return err
	}
	defer s.proc.close()
	init, e := s.call("initialize", Object{"clientInfo": Object{"name": "nice-orchestrator", "version": release.Version}})
	if e != nil {
		return e
	}
	s.version = first(init, "version", "userAgent")
	if e := s.proc.send(Object{"jsonrpc": "2.0", "method": "initialized", "params": Object{}}); e != nil {
		return e
	}
	params := Object{}
	seen := map[string]bool{}
	for {
		m, e := s.call("model/list", params)
		if e != nil {
			return e
		}
		for _, item := range arr(m["data"]) {
			row := obj(item)
			var levels []string
			for _, n := range arr(row["supportedReasoningEfforts"]) {
				v := str(n)
				if v == "" {
					v = str(obj(n)["reasoningEffort"])
				}
				if v != "" {
					levels = append(levels, v)
				}
			}
			s.addModel(str(row["id"]), first(row, "displayName", "id"), levels)
		}
		next := str(m["nextCursor"])
		if next == "" {
			break
		}
		if seen[next] || len(seen) >= 50 {
			return protocol
		}
		seen[next] = true
		params["cursor"] = next
	}
	if s.model == "" {
		return nil
	}
	if !s.supported() {
		return invalid
	}
	sandbox := "workspace-write"
	if s.ReadOnly {
		sandbox = "read-only"
	}
	r, e := s.call("thread/start", Object{"model": s.model, "cwd": s.Dir, "sandbox": sandbox, "approvalPolicy": "untrusted", "approvalsReviewer": "user", "config": Object{"model_reasoning_effort": s.effort}})
	if e != nil {
		return e
	}
	thread := obj(r["thread"])
	s.sid = str(thread["id"])
	for _, key := range []string{"model", "approvalPolicy", "reasoningEffort", "sandbox"} {
		if r[key] == nil {
			r[key] = thread[key]
		}
	}
	if r["sandbox"] == nil {
		r["sandbox"] = r["sandboxPolicy"]
	}
	if s.sid == "" || r["model"] != s.model || r["approvalPolicy"] != "untrusted" || r["approvalsReviewer"] != "user" || r["reasoningEffort"] != s.effort || !strings.EqualFold(filepath.Clean(str(r["cwd"])), s.Dir) || !s.sandbox(obj(r["sandbox"])) {
		return invalid
	}
	state := codexState{session: s, items: map[string]Object{}}
	s.onEvent = state.update
	s.onRequest = state.permission
	blocks, e := s.blocks()
	if e != nil {
		return e
	}
	r, e = s.call("turn/start", Object{"threadId": s.sid, "effort": s.effort, "input": blocks})
	if e != nil {
		return e
	}
	turn := str(obj(r["turn"])["id"])
	if turn == "" || state.turn != "" && turn != state.turn {
		return invalid
	}
	state.turn = turn
	for !state.done {
		frame, e := s.proc.read()
		if e != nil {
			return e
		}
		if e = s.event(frame); e != nil {
			return e
		}
	}
	if state.final != "" {
		s.text.Reset()
		s.text.WriteString(state.final)
	}
	return nil
}
func (s *session) sandbox(m Object) bool {
	if m["networkAccess"] != false {
		return false
	}
	if s.ReadOnly {
		return m["type"] == "readOnly" && len(m) == 2
	}
	_, ok1 := m["excludeTmpdirEnvVar"].(bool)
	_, ok2 := m["excludeSlashTmp"].(bool)
	if m["type"] != "workspaceWrite" || !ok1 || !ok2 || len(m) != 5 || arr(m["writableRoots"]) == nil {
		return false
	}
	for _, path := range arr(m["writableRoots"]) {
		if _, ok := s.resolve(str(path)); !ok {
			return false
		}
	}
	return true
}
func (c *codexState) update(method string, p Object) error {
	if p["threadId"] != nil && p["threadId"] != c.sid {
		return invalid
	}
	if method == "model/rerouted" || method == "thread/modelChanged" {
		return invalid
	}
	for _, settings := range []Object{p, obj(p["settings"]), obj(p["thread"]), obj(p["config"]), obj(obj(p["collaborationMode"])["settings"])} {
		for key, want := range map[string]string{"model": c.model, "reasoningEffort": c.effort, "model_reasoning_effort": c.effort, "approvalPolicy": "untrusted", "approvalsReviewer": "user"} {
			if v, present := settings[key]; present && v != want {
				return invalid
			}
		}
		for _, key := range []string{"sandbox", "sandboxPolicy"} {
			if v, present := settings[key]; present && !c.sandbox(obj(v)) {
				return invalid
			}
		}
	}
	if !strings.HasPrefix(method, "item/") && method != "turn/started" && method != "turn/completed" && method != "thread/tokenUsage/updated" {
		return nil
	}
	turn := str(p["turnId"])
	if turn == "" {
		turn = str(obj(p["turn"])["id"])
	}
	if p["threadId"] != c.sid || turn == "" || c.turn != "" && c.turn != turn {
		return invalid
	}
	c.turn = turn
	item := obj(p["item"])
	id := str(item["id"])
	switch method {
	case "item/started":
		if id != "" {
			c.items[id] = item
		}
	case "item/agentMessage/delta":
		return c.appendText(str(p["delta"]))
	case "item/completed":
		delete(c.items, id)
		if item["type"] == "agentMessage" {
			c.final = str(item["text"])
		}
		if c.ReadOnly && item["type"] == "fileChange" && item["status"] == "completed" {
			return invalid
		}
	case "thread/tokenUsage/updated":
		c.usage = obj(obj(p["tokenUsage"])["last"])
	case "turn/completed":
		if obj(p["turn"])["status"] != "completed" {
			return protocol
		}
		c.done = true
	}
	return nil
}
func (c *codexState) permission(method string, p Object) (Object, error) {
	if method == "item/permissions/requestApproval" {
		return Object{"permissions": Object{}, "scope": "turn"}, nil
	}
	if method != "item/commandExecution/requestApproval" && method != "item/fileChange/requestApproval" {
		return nil, nil
	}
	decline := Object{"decision": "decline"}
	if c.ReadOnly || c.done || c.turn == "" || p["threadId"] != c.sid || p["turnId"] != c.turn || p["grantRoot"] != nil || p["additionalPermissions"] != nil || p["networkApprovalContext"] != nil {
		return decline, nil
	}
	if cwd := str(p["cwd"]); cwd != "" && !strings.EqualFold(filepath.Clean(cwd), c.Dir) {
		return decline, nil
	}
	if options := arr(p["availableDecisions"]); options != nil && !slices.Contains(options, any("accept")) {
		return decline, nil
	}
	item := c.items[str(p["itemId"])]
	category := "file_change"
	title := "Codex 文件修改"
	command := ""
	var paths []string
	if method == "item/commandExecution/requestApproval" {
		category = "command_execution"
		command = str(p["command"])
		if prev := str(item["command"]); prev != "" {
			if command != "" && prev != command {
				return decline, nil
			}
			command = prev
		}
		title = command
	} else {
		for _, source := range []Object{item, p} {
			if path := str(source["path"]); path != "" {
				paths = append(paths, path)
			}
			for _, v := range arr(source["changes"]) {
				path := str(obj(v)["path"])
				if path == "" {
					return decline, nil
				}
				paths = append(paths, path)
				if dest := str(obj(obj(v)["kind"])["move_path"]); dest != "" {
					paths = append(paths, dest)
				}
			}
		}
	}
	if c.ask(method, category, title, command, paths) {
		return Object{"decision": "accept"}, nil
	}
	return decline, nil
}
