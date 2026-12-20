// Package providers owns the lifetime, protocol and permission surface of a
// single model turn. Discovery performs handshakes only, never a prompt.
package providers

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"
)

type Object = map[string]any
type Request struct {
	Model        Object
	Dir, Prompt  string
	ReadOnly     bool
	Forbidden    []string
	Images       []string
	InlineImages [][]byte
	Approve      func(context.Context, Object) bool
	Progress     func(string)
}
type Result struct {
	Text      string
	Usage     Object
	SessionID string
}

const (
	dsh      = "deepseek_harness"
	agy      = "antigravity"
	code     = "codex"
	open     = "opencode"
	claude   = "claude_code"
	OpenKodo = "openkodo/deepseek-v4.1-flash-1214"
)

var invalid = errors.New("模型未确认请求的模型、档位或权限边界，已停止调用")
var protocol = errors.New("模型协议响应不完整，已停止本次调用")
var disabled = errors.New("当前环境已禁用真实模型")
var missing = errors.New("未找到本机命令行客户端")
var validID = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9._:/@+-]{0,149}$`)

type spec struct {
	provider, name, exe, override string
	npm                           []string
}

var specs = []spec{
	{dsh, "DeepSeek Harness", "dsh", "NICE_DSH_EXE", []string{"@deepseek-ai/dsh/lib/bin.js"}},
	{agy, "Antigravity", "agy", "NICE_AGY_EXE", nil},
	{code, "Codex", "codex", "NICE_CODEX_EXE", []string{"@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe", "@openai/codex/bin/codex.js"}},
	{open, "OpenCode", "opencode", "NICE_OPENCODE_EXE", []string{"@opencode/cli/bin/opencode.exe", "opencode-ai/bin/opencode.exe", "opencode-ai/bin/opencode", "opencode-windows-x64/bin/opencode.exe"}},
	{claude, "Claude Code", "claude", "NICE_CLAUDE_EXE", []string{"@anthropic-ai/claude-code/bin/claude.exe", "@anthropic-ai/claude-code/cli.js"}},
}

func str(v any) string { s, _ := v.(string); return s }
func obj(v any) Object { m, _ := v.(Object); return m }
func arr(v any) []any  { a, _ := v.([]any); return a }
func first(m Object, keys ...string) string {
	for _, k := range keys {
		if s := str(m[k]); s != "" {
			return s
		}
	}
	return ""
}
func exists(path string) bool {
	if !filepath.IsAbs(path) || strings.HasPrefix(path, `\\`) {
		return false
	}
	st, e := os.Stat(path)
	return e == nil && st.Mode().IsRegular()
}
func (s spec) command() ([]string, error) {
	// Never execute shell shims or resolve a relative executable in a model cwd.
	override := os.Getenv(s.override)
	bases := []string{filepath.Join(os.Getenv("APPDATA"), "npm")}
	if override != "" {
		if !exists(override) {
			return nil, missing
		}
		if strings.EqualFold(filepath.Ext(override), ".exe") {
			return []string{override}, nil
		}
		if !strings.EqualFold(filepath.Base(override), s.exe+".cmd") && !strings.EqualFold(filepath.Base(override), s.exe+".ps1") {
			return nil, missing
		}
		bases = []string{filepath.Dir(override)}
	} else {
		if path, err := exec.LookPath(s.exe + ".exe"); err == nil && exists(path) {
			return []string{path}, nil
		}
		if path, err := exec.LookPath(s.exe + ".cmd"); err == nil && exists(path) {
			bases = append(bases, filepath.Dir(path))
		}
		if s.provider == agy {
			path := filepath.Join(os.Getenv("LOCALAPPDATA"), "agy", "bin", "agy.exe")
			if exists(path) {
				return []string{path}, nil
			}
		}
	}
	for _, base := range bases {
		for _, rel := range s.npm {
			path := filepath.Join(base, "node_modules", rel)
			if !exists(path) {
				continue
			}
			if filepath.Ext(path) == ".exe" {
				return []string{path}, nil
			}
			node, _ := exec.LookPath("node.exe")
			for _, v := range []string{filepath.Join(base, "node.exe"), node, filepath.Join(os.Getenv("PROGRAMFILES"), "nodejs", "node.exe")} {
				if exists(v) {
					return []string{v, path}, nil
				}
			}
		}
	}
	return nil, missing
}
func permitted(provider, id string) bool {
	if provider == dsh {
		return id == OpenKodo
	}
	value := strings.ToLower(id)
	return slices.Contains([]string{agy, open, code, claude}, provider) && os.Getenv("NICE_MYGO_PROVIDERS") == "all" && !strings.Contains(value, "deepseek") && !strings.Contains(value, "openkodo")
}

func Allowed(model Object) bool {
	id := str(model["native_model"])
	return validID.MatchString(id) && permitted(str(model["provider"]), id)
}

type session struct {
	Request
	ctx                                   context.Context
	provider, model, effort, sid, version string
	catalog                               []any
	proc                                  *process
	onEvent                               func(string, Object) error
	onRequest                             func(string, Object) (Object, error)
	seq                                   int
	text                                  strings.Builder
	usage                                 Object
}

func (s *session) addModel(id, label string, levels []string) {
	if !validID.MatchString(id) || !permitted(s.provider, id) || len(levels) == 0 {
		return
	}
	for _, entry := range s.catalog {
		if obj(entry)["native_model"] == id {
			return
		}
	}
	values := []any{}
	for _, level := range levels {
		if validID.MatchString(level) {
			values = append(values, level)
		}
	}
	if len(values) == 0 {
		return
	}
	s.catalog = append(s.catalog, Object{"provider": s.provider, "native_model": id, "available": true, "supported_reasoning_levels": values, "note": label})
}
func (s *session) supported() bool {
	for _, v := range s.catalog {
		m := obj(v)
		if m["native_model"] == s.model && slices.Contains(arr(m["supported_reasoning_levels"]), any(s.effort)) {
			return true
		}
	}
	return false
}
func (s *session) progress(text string) {
	if s.Progress != nil && text != "" {
		s.Progress(text)
	}
}
func (s *session) appendText(text string) error {
	if s.text.Len()+len(text) > 16<<20 {
		return protocol
	}
	s.text.WriteString(text)
	s.progress(text)
	return nil
}
func (s *session) run(argv []string) error {
	switch s.provider {
	case dsh, agy, open:
		return s.acp(argv)
	case code:
		return s.codex(argv)
	case claude:
		return s.claude(argv)
	}
	return invalid
}
func Run(ctx context.Context, r Request) (Result, error) {
	provider, id, level := str(r.Model["provider"]), str(r.Model["native_model"]), str(r.Model["reasoning_level"])
	if !validID.MatchString(id) || !permitted(provider, id) || !validID.MatchString(level) || strings.TrimSpace(r.Prompt) == "" || !filepath.IsAbs(r.Dir) {
		return Result{}, invalid
	}
	if os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0" {
		return Result{}, disabled
	}
	root, e := filepath.EvalSymlinks(r.Dir)
	if e != nil || !strings.EqualFold(root, filepath.Clean(r.Dir)) {
		return Result{}, invalid
	}
	r.Dir = root
	for _, spec := range specs {
		if spec.provider != provider {
			continue
		}
		argv, e := spec.command()
		if e != nil {
			return Result{}, e
		}
		ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
		defer cancel()
		s := session{Request: r, ctx: ctx, provider: provider, model: id, effort: level}
		if e := s.run(argv); e != nil {
			return Result{}, fmt.Errorf("%s 调用失败，%w", spec.name, e)
		}
		if ctx.Err() != nil {
			return Result{}, ctx.Err()
		}
		if strings.TrimSpace(s.text.String()) == "" {
			return Result{}, protocol
		}
		return Result{Text: s.text.String(), Usage: normalize(s.usage), SessionID: s.sid}, nil
	}
	return Result{}, invalid
}

func Discover(ctx context.Context) (Object, error) {
	dir, e := os.MkdirTemp("", "nice-catalog-")
	if e != nil {
		return nil, e
	}
	defer os.RemoveAll(dir)
	ctx, cancel := context.WithTimeout(ctx, 22*time.Second)
	defer cancel()
	type probe struct {
		status Object
		models []any
	}
	var probes []chan probe
	for _, sp := range specs {
		if sp.provider != dsh && os.Getenv("NICE_MYGO_PROVIDERS") != "all" {
			continue
		}
		done := make(chan probe, 1)
		probes = append(probes, done)
		go func() {
			s := session{ctx: ctx, Request: Request{Dir: dir, ReadOnly: true}, provider: sp.provider}
			status := Object{"provider": sp.provider, "display_name": sp.name, "status": "probe_failed", "ok": false, "models_available": false, "authenticated": nil, "error": nil}
			argv, err := sp.command()
			status["installed"] = err == nil
			if os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0" {
				err = disabled
				status["status"] = "disabled"
			} else if err == nil {
				err = s.run(argv)
			} else {
				status["status"] = "not_installed"
			}
			status["cli_version"] = s.version
			status["version"] = s.version
			if err != nil || len(s.catalog) == 0 {
				s.catalog = nil
				status["error"] = "未能确认模型和权限配置。"
				if errors.Is(err, missing) || errors.Is(err, disabled) {
					status["error"] = err.Error()
				}
				if errors.Is(err, authRequired) {
					status["status"] = "auth_required"
					status["authenticated"] = false
					status["error"] = authRequired.Error()
				}
				if sp.provider == dsh {
					s.catalog = []any{Object{"provider": dsh, "native_model": OpenKodo, "available": false, "supported_reasoning_levels": []any{"low", "medium", "high"}, "note": "OpenKodo 1214（未探测到）"}}
				}
			} else {
				status["status"] = "ready"
				status["ok"] = true
				status["models_available"] = true
				if sp.provider == open || sp.provider == claude || sp.provider == dsh {
					status["authenticated"] = true
				}
			}
			done <- probe{status, s.catalog}
		}()
	}
	catalog, statuses := []any{}, []any{}
	for _, ch := range probes {
		p := <-ch
		catalog = append(catalog, p.models...)
		statuses = append(statuses, p.status)
	}
	return Object{"models_catalog": catalog, "providers_status": statuses}, nil
}

var authRequired = errors.New("无法确认本机登录状态。")
