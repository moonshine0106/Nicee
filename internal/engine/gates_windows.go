package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/storedb"
	"nice.studio/mygo/internal/winjob"
)

func normalizeGates(input any) ([]approval.Gate, string, error) {
	bad := fail("INVALID_GATE_COMMANDS", "测试命令需要完整的程序名和有效参数。")
	entries := arr(input)
	if list, ok := input.([][]string); ok {
		entries = asAnySlice(list)
	}
	if input != nil && entries == nil || len(entries) > 20 {
		return nil, "", bad
	}
	rows := make([]approval.Gate, 0, len(entries))
	for i, v := range entries {
		name := fmt.Sprintf("gate_%d", i)
		args := arr(v)
		if row := obj(v); row != nil {
			args = arr(row["argv"])
			if n := str(row["gate_name"]); n != "" {
				name = n
			}
		}
		if len(args) == 0 || len(args) > 64 {
			return nil, "", bad
		}
		argv := make([]string, len(args))
		for j, a := range args {
			arg, ok := a.(string)
			if !ok || len(arg) > 4096 || strings.ContainsFunc(arg, unicode.IsControl) || j == 0 && strings.TrimSpace(arg) == "" {
				return nil, "", bad
			}
			argv[j] = arg
		}
		rows = append(rows, approval.NewGate(i, name, argv))
	}
	return rows, approval.GateDigest(rows), nil
}
func webCommands(commands []approval.Gate) bool {
	return len(commands) == 1 && len(commands[0].Argv) == 1 && commands[0].Argv[0] == "nice:check-web"
}
func needsBrowser(commands []approval.Gate, c Obj) bool {
	if webCommands(commands) {
		return true
	}
	var paths []string
	if json.Unmarshal([]byte(str(c["files_changed_json"])), &paths) != nil {
		return true
	}
	for _, path := range paths {
		switch strings.ToLower(filepath.Ext(path)) {
		case ".htm", ".html":
			return true
		}
	}
	return false
}
func gateTool(name string) string {
	switch strings.ToLower(strings.TrimSuffix(strings.ToLower(name), ".exe")) {
	case "go", "cargo", "pytest", "codex":
		key := "NICE_GATE_" + strings.TrimSuffix(strings.ToUpper(name), ".EXE")
		if path := os.Getenv(key); filepath.IsAbs(path) && !strings.HasPrefix(path, `\\`) && strings.EqualFold(filepath.Base(path), strings.TrimPrefix(key, "NICE_GATE_")+".exe") {
			return path
		}
	}
	return name
}
func gateEnv() []string {
	out := []string{}
	for _, k := range []string{"SystemRoot", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "PATH", "PATHEXT", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "HOMEDRIVE", "HOMEPATH"} {
		if v := os.Getenv(k); v != "" {
			out = append(out, k+"="+v)
		}
	}
	for i, v := range out {
		if !strings.HasPrefix(v, "PATH=") {
			continue
		}
		for _, name := range []string{"go", "cargo", "pytest"} {
			if path := gateTool(name); filepath.IsAbs(path) {
				out[i] += string(os.PathListSeparator) + filepath.Dir(path)
			}
		}
	}
	return append(out, "GIT_TERMINAL_PROMPT=0", "CI=1", "NO_COLOR=1")
}
func strictGate(ctx context.Context, dir string, args []string) ([]string, error) {
	refused := fail("QUALITY_GATE_INFRA_FAILURE", "严格断网需要已配置的 Codex Windows 沙箱和启用中的防火墙。未执行命令。")
	exe := os.Getenv("NICE_CODEX_EXE")
	if exe == "" {
		exe, _ = exec.LookPath(gateTool("codex.exe"))
	}
	if !filepath.IsAbs(exe) || !strings.HasSuffix(strings.ToLower(exe), ".exe") {
		return nil, refused
	}
	probe, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	ps := filepath.Join(os.Getenv("SystemRoot"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
	test := exec.CommandContext(probe, ps, "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'; $profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore); if ($profiles.Count -lt 3 -or @($profiles | Where-Object { $_.Enabled -ne 'True' }).Count) { exit 1 }; exit 0")
	test.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	test.Env = gateEnv()
	if test.Run() != nil {
		return nil, refused
	}
	return append([]string{exe, "sandbox", "-C", dir, "-c", `windows.sandbox="elevated"`, "-c", "permissions.nice_gate.network.enabled=false", "-c", `permissions.nice_gate.filesystem={":root"="read", ":tmpdir"="write"}`, "-P", "nice_gate", "--sandbox-state-disable-network", "--"}, args...), nil
}
func gateCommand(ctx context.Context, dir string, args []string, strict bool) (int, error) {
	if len(args) == 0 {
		return -1, fail("GATES_NOT_CONFIGURED", "未配置测试。")
	}
	args = append([]string{gateTool(args[0])}, args[1:]...)
	if strict {
		var err error
		args, err = strictGate(ctx, dir, args)
		if err != nil {
			return -1, err
		}
	}
	if err := ctx.Err(); err != nil {
		return -1, err
	}
	cmd := exec.Command(args[0], args[1:]...)
	cmd.Dir = dir
	cmd.Env = gateEnv()
	cmd.WaitDelay = 2 * time.Second
	if cmd.Err != nil {
		return -1, fail("QUALITY_GATE_INFRA_FAILURE", "找不到测试程序 "+args[0])
	}
	cmd.Stdout = io.Discard
	cmd.Stderr = io.Discard
	job, err := winjob.Start(cmd)
	if err != nil {
		return -1, fail("QUALITY_GATE_INFRA_FAILURE", err.Error())
	}
	defer job.Close()
	finished := make(chan error, 1)
	go func() { finished <- cmd.Wait() }()
	select {
	case err = <-finished:
		if !job.WaitEmpty(500 * time.Millisecond) {
			job.Terminate()
			return -1, fail("QUALITY_GATE_INFRA_FAILURE", "测试退出后仍有子进程，已停止。")
		}
		if err != nil {
			return cmd.ProcessState.ExitCode(), fail("QUALITY_GATE_CODE_FAILURE", "验收命令未通过。"+err.Error())
		}
		return 0, nil
	case <-ctx.Done():
		job.Terminate()
		<-finished
		return -1, ctx.Err()
	}
}
func detectGates(dir string) []any {
	file := func(name string) bool {
		st, e := os.Lstat(filepath.Join(dir, name))
		return e == nil && st.Mode().IsRegular()
	}
	switch {
	case file("go.mod"):
		return []any{[]string{gateTool("go"), "test", "./..."}}
	case file("package.json"):
		data, e := os.ReadFile(filepath.Join(dir, "package.json"))
		if e == nil && str(obj(decode(string(data))["scripts"])["test"]) != "" {
			node, e := exec.LookPath("node.exe")
			if e == nil {
				return []any{[]string{node, filepath.Join(filepath.Dir(node), "node_modules", "npm", "bin", "npm-cli.js"), "test"}}
			}
		}
	case file("Cargo.toml"):
		return []any{[]string{gateTool("cargo"), "test", "--offline"}}
	case file("pyproject.toml") || file("pytest.ini"):
		return []any{[]string{gateTool("pytest"), "-q"}}
	}
	if file("index.html") || file("index.htm") {
		return []any{[]string{"nice:check-web"}}
	}
	return nil
}
func (s *Server) runGates(ctx context.Context, c Obj) error {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Minute)
	defer cancel()
	mid, cid, dir := str(c["mission_id"]), str(c["candidate_id"]), str(c["worktree_path"])
	if e := s.verifyPolicy(mid); e != nil {
		return e
	}
	if e := s.verifyCandidate(ctx, c); e != nil {
		return e
	}
	if !protectedAuthorized(c) {
		return fail("PROTECTED_PATH_APPROVAL_REQUIRED", "受保护路径尚未确认。")
	}
	r, e := s.one("SELECT * FROM workflow_runs WHERE mission_id=?", mid)
	if e != nil {
		return e
	}
	snap := decode(str(r["snapshot_json"]))
	if snap == nil || digest(str(r["snapshot_json"])) != r["snapshot_sha256"] {
		return fail("WORKFLOW_SNAPSHOT_CHANGED", "冻结任务快照已改变。")
	}
	strict := snap["gate_mode"] == "strict_offline"
	if snap["gate_source"] == "auto" && str(c["gate_commands_json"]) == "[]" {
		commands, hash, e := normalizeGates(detectGates(dir))
		if e != nil {
			return e
		}
		if len(commands) == 0 {
			return fail("GATES_NOT_CONFIGURED", "没有检测到测试命令，请为该版本指定验收方式。")
		}
		c["gate_commands_json"], c["gate_commands_sha256"] = jsonText(commands), hash
		if e = s.exec("UPDATE workflow_candidates SET gate_commands_json=?,gate_commands_sha256=? WHERE candidate_id=?", c["gate_commands_json"], hash, cid); e != nil {
			return e
		}
	}
	raw, hash := str(c["gate_commands_json"]), str(c["gate_commands_sha256"])
	if snap["gate_source"] != "auto" && (hash != r["gate_commands_sha256"] || hash != snap["gate_commands_sha256"]) {
		return fail("HASH_MISMATCH", "验收命令与任务快照不一致。")
	}
	commands, ok := approval.ParseGates(raw, hash)
	if !ok {
		return fail("HASH_MISMATCH", "测试命令记录不完整。")
	}
	if len(commands) == 0 {
		return fail("GATES_NOT_CONFIGURED", "请选择测试命令。")
	}
	if s.mock && (len(commands) != 1 || commands[0].JSON != `["nice:check-demo"]`) {
		return fail("INVALID_GATE_COMMANDS", "离线演示仅允许内置验收。")
	}
	if e = s.tx(func(db *storedb.DB) error {
		return invalidateCandidate(db, cid, "RETEST")
	}); e != nil {
		return e
	}
	web := webCommands(commands)
	for index, cmd := range commands {
		argv := cmd.Argv
		code := 0
		backend, network := "worktree_local", "local"
		sandbox := false
		switch {
		case web:
			backend, network = "go_webcheck", "loopback_only"
		case s.mock && argv[0] == "nice:check-demo":
			found, _ := filepath.Glob(filepath.Join(dir, "mock_*.txt"))
			if len(found) == 0 {
				e = fail("QUALITY_GATE_CODE_FAILURE", "缺少离线演示文件。")
				code = 1
			}
		default:
			// External programs can change the checkout. Always check just before and after.
			if e = s.verifyCandidate(ctx, c); e != nil {
				return e
			}
			if strict {
				backend, network = "codex_windows_elevated_ro", "isolated"
				sandbox = true
			}
			code, e = gateCommand(ctx, dir, argv, strict)
		}
		clean := s.verifyCandidate(ctx, c) == nil
		if e != nil && code < 0 {
			sandbox = false
			network = "unverified"
		}
		if err := s.exec("INSERT INTO workflow_candidate_gates(gate_evidence_id,mission_id,candidate_id,gate_id,gate_index,argv_json,argv_sha256,gate_commands_sha256,candidate_head_sha,passed,exit_code,sandbox_backend,sandbox_enforced,network_policy,network_isolated,worktree_clean_after,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", id("wge_"), mid, cid, id("gate_"), index, cmd.JSON, cmd.SHA, hash, c["candidate_head_sha"], e == nil && clean, code, backend, sandbox, network, sandbox, clean, now()); err != nil {
			return err
		}
		if e != nil {
			return e
		}
		if !clean {
			return fail("DIRTY_CANDIDATE", "验收后工作树已变化，请核对候选。")
		}
	}
	if needsBrowser(commands, c) {
		rows, e := s.rows("SELECT * FROM workflow_candidate_gates WHERE candidate_id=? AND status='valid' ORDER BY gate_index", cid)
		if e != nil {
			return e
		}
		if e = s.webGate(ctx, mid, c, gateIDs(rows)); e != nil {
			return e
		}
	}
	s.count("gates.passed")
	return s.checkGates(mid, cid)
}
