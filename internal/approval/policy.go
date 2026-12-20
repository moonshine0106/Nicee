package approval

import (
	"fmt"
	"path/filepath"
	"strings"
	"time"
)

type Policy struct {
	ID, Repo, Version, Branch       string
	Globs, Prefixes, GateSHA, Gates string
	MaxCalls, MaxConcurrency        int
	Network, AutoMerge, Signed      bool
	Expires, Revoked                string
}

type Expectations struct {
	Repo, Version, Branch, GateSHA *string
	AutoMerge                      bool
	Now                            string
}

func (p Policy) version() string {
	// Match the existing nice.project_policy.v1 sorted UTF-8 JSON fingerprint.
	return PolicyVersion(map[string]any{
		"repo_common_dir_sha256":        p.Repo,
		"target_branch":                 p.Branch,
		"allowed_write_globs_json":      p.Globs,
		"allowed_command_prefixes_json": p.Prefixes,
		"frozen_gate_commands_sha256":   p.GateSHA,
		"max_calls_per_mission":         p.MaxCalls,
		"max_concurrency":               p.MaxConcurrency,
		"allow_network":                 p.Network,
		"auto_merge_local":              p.AutoMerge,
		"expires_at":                    p.Expires,
	})
}

func (s Snapshot) validity() string {
	p, e := s.Policy, s.Expected
	switch {
	case p == nil:
		return "POLICY_NOT_FOUND"
	case !p.Signed:
		return "POLICY_NOT_HUMAN_SIGNED"
	case p.Network:
		return "POLICY_NETWORK_FORBIDDEN"
	case strings.TrimSpace(p.Revoked) != "":
		return "POLICY_REVOKED"
	case !ValidGates(p.Gates, p.GateSHA) || p.Version == "" || p.version() != p.Version:
		return "POLICY_VERSION_TAMPERED"
	case e.Version != nil && *e.Version != p.Version:
		return "POLICY_VERSION_MISMATCH"
	case e.Repo != nil && *e.Repo != p.Repo:
		return "POLICY_REPO_MISMATCH"
	case e.Branch != nil && *e.Branch != p.Branch:
		return "POLICY_TARGET_BRANCH_MISMATCH"
	case e.GateSHA != nil && *e.GateSHA != p.GateSHA:
		return "POLICY_GATE_COMMANDS_MISMATCH"
	case e.AutoMerge && !p.AutoMerge:
		return "POLICY_AUTO_MERGE_DISABLED"
	}
	now, err := time.Parse(time.RFC3339Nano, e.Now)
	end, expErr := time.Parse(time.RFC3339Nano, p.Expires)
	if err != nil || expErr != nil {
		return "POLICY_INVALID_EXPIRY"
	}
	if !end.After(now) {
		return "POLICY_EXPIRED"
	}
	return "OK"
}

func (s Snapshot) boundPolicy() string {
	if s.PolicyID == "" || s.Expected.Version == nil || *s.Expected.Version == "" || s.Policy == nil || s.Policy.ID != s.PolicyID {
		return "POLICY_NOT_FOUND"
	}
	return s.validity()
}

func shellPrompt() Outcome {
	return prompt("Project policies never authorize shell commands; explicit human approval required.")
}

func fileCategory(category string) bool {
	switch category {
	case "file_change", "write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "create_file", "delete_file", "apply_patch":
		return true
	}
	return false
}

func (s Snapshot) policyRequest() Outcome {
	if s.Cwd.Raw != "" && !within(s.Root, s.Cwd.Resolved) {
		return deny(fmt.Sprintf("Hard-denied: request cwd `%s` escapes isolated worktree `%s`.", s.Cwd.Raw, s.Root))
	}
	for _, p := range s.Scopes {
		if p.Raw == "" {
			continue
		}
		if p.Raw == "network:enabled" || strings.HasPrefix(p.Raw, "special:") || strings.HasPrefix(p.Raw, "glob:") {
			return deny(fmt.Sprintf("Hard-denied: scope `%s` is forbidden under project policy.", p.Raw))
		}
		if !within(s.Root, p.Resolved) {
			return deny(fmt.Sprintf("Hard-denied: granted scope `%s` escapes isolated worktree `%s`.", p.Raw, s.Root))
		}
	}
	switch s.Category {
	case "network", "elevated_permission", "mcp", "permissions":
		return prompt(fmt.Sprintf("Approval category `%s` cannot be auto-allowed by project policy; human confirmation required.", s.Category))
	}
	command := s.Category == "command_execution" || s.Command != ""
	if !command {
		if !fileCategory(s.Category) {
			return prompt(fmt.Sprintf("Unhandled approval category `%s` requires human confirmation.", s.Category))
		}
		if len(s.Targets) == 0 {
			return deny("Hard-denied: file write request omitted `target_paths`.")
		}
		if len(s.Scopes) > 0 {
			return prompt("A filesystem scope grant requires explicit human approval.")
		}
	}
	globs := s.Policy.globs()
	targets := make(map[string]bool)
	var relative bool
	var pending Outcome
	for _, t := range s.Targets {
		d := s.checkPath(t, true, globs)
		if d.Action == "deny" {
			return d
		}
		if d.Action == "prompt_human" && pending.Action == "" {
			pending = d
		}
		targets[t.Raw] = true
		relative = relative || !filepath.IsAbs(t.Raw)
	}
	if pending.Action != "" {
		return pending
	}
	if command {
		return shellPrompt()
	}
	if relative && s.Cwd.Raw != "" && !within(s.Cwd.Resolved, s.Root) {
		return prompt("Relative file effects outside the session root require human confirmation.")
	}
	for _, p := range s.Effects {
		if _, ok := targets[p]; !ok {
			return incompleteEffects()
		}
		targets[p] = false
	}
	for _, missing := range targets {
		if missing {
			return incompleteEffects()
		}
	}
	return allow(fmt.Sprintf("File write targets authorized by signed project policy `%s`.", s.Policy.ID))
}

func incompleteEffects() Outcome {
	return prompt("File operation effects are incomplete or unsupported; human confirmation required.")
}

func (s Snapshot) acp() Outcome {
	method := strings.ToLower(s.Method)
	file := fileCategory(s.Category) || strings.Contains(method, "write") || strings.Contains(method, "edit") || strings.Contains(strings.ToLower(s.Category), "file")
	switch s.Category {
	case "command_execution", "network", "mcp", "elevated_permission", "permissions":
		file = false
	}
	if !file || s.Command != "" || len(s.Scopes) != 0 {
		return prompt("Non-file-write request requires explicit human approval in Stage 3 mode='default'.")
	}
	if len(s.Targets) == 0 {
		return deny("Hard-denied: Antigravity Stage 3 file write request omitted `target_paths`.")
	}
	var hits []string
	for _, t := range s.Targets {
		d := s.checkPath(t, false, nil)
		if d.Action == "deny" {
			return d
		}
		if d.Action == "prompt_human" {
			hits = append(hits, d.Reason)
		}
	}
	if len(hits) > 0 {
		return prompt("Protected path edit requires human confirmation: " + strings.Join(hits, ", "))
	}
	return allow("Verified file write strictly inside isolated worktree.")
}
