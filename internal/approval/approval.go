// Package approval evaluates immutable snapshots from the worker. The worker
// supplies OS-resolved paths, policy records and clock readings, and owns I/O.
package approval

import (
	"bytes"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"time"
	"unicode"
)

type pathFact struct {
	Raw      string
	Resolved string
}

type snapshot struct {
	Root            string
	Category        string
	Method          string
	Command         string
	Summary         string
	Cwd             pathFact
	Targets         []pathFact
	Scopes          []pathFact
	Effects         []string
	Forbidden       []string
	Protected       []string
	PolicyProtected []string
	Policy          *policy
	Expected        expectations
	Diff            []string

	Mission      bool
	ReadOnly     *bool
	DenyOutside  *bool
	ACP          bool
	AutoCommands bool
	PolicyID     string
	// At dispatch only. Human approvals never inherit automatic authority.
	Origin    string
	Cancelled bool
	Changed   bool
	Approved  *bool
	Defer     bool
	Now       string
	Deadline  string
}

type outcome struct {
	Action string `json:"action"`
	Reason string `json:"reason"`
	By     string `json:"by"`
}

func prompt(reason string) outcome { return outcome{"prompt_human", reason, ""} }
func deny(reason string) outcome   { return outcome{"deny", reason, ""} }
func allow(reason string) outcome  { return outcome{"allow", reason, ""} }

type risk struct {
	Level   string   `json:"level"`
	Reasons []string `json:"reasons"`
	Outside bool     `json:"outside"`
}

// These labels annotate risk only. The OS sandbox remains essential.
var patterns = []struct {
	label string
	re    *regexp.Regexp
}{
	{"git_push_or_force", regexp.MustCompile(`(?i)\bgit\s+(push|reset\s+--hard|clean\s+-fd|rebase\s+-i)\b`)},
	{"recursive_delete_posix", regexp.MustCompile(`(?i)\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r`)},
	{"recursive_delete_win", regexp.MustCompile(`(?i)\b(remove-item\b.*-recurse|rmdir\s+/s|del\s+/[fqsa]*s)\b`)},
	{"disk_or_system_cmd", regexp.MustCompile(`(?i)\b(format(\.com)?|diskpart|shutdown|bcdedit|reg\s+delete)\b`)},
	{"remote_pipe_exec", regexp.MustCompile(`(?i)\b(curl|wget|irm|invoke-webrequest)\b.*(\|\s*(sh|bash|pwsh|powershell|iex)|\biex\b)`)},
	{"sensitive_credential_path", regexp.MustCompile(`(?i)(\.ssh|\.aws|\.git-credentials|id_rsa|AppData\\Roaming\\\.codex)`)},
}

func (s snapshot) assess() risk {
	r := risk{"medium", []string{}, false}
	flag := func(reason string) { r.Outside = true; r.Reasons = append(r.Reasons, reason) }
	suffix := "_unbounded:"
	if s.Root != "" {
		suffix = "_outside_workspace:"
		if s.Cwd.Raw != "" && !within(s.Root, s.Cwd.Resolved) {
			flag("cwd_outside_workspace:" + s.Cwd.Raw)
		}
		for _, t := range s.Targets {
			if t.Raw != "" && !within(s.Root, t.Resolved) {
				flag("path_outside_workspace:" + t.Raw)
			}
		}
	}
	for _, p := range s.Scopes {
		switch {
		case strings.HasPrefix(p.Raw, "special:"):
			flag("special_scope" + suffix + p.Raw)
		case strings.HasPrefix(p.Raw, "glob:"):
			flag("glob_scope" + suffix + p.Raw)
		case p.Raw == "network:enabled":
			flag("network_permission_disallowed")
		case s.Root != "" && p.Raw != "" && !within(s.Root, p.Resolved):
			flag("grant_scope_outside_workspace:" + p.Raw)
		}
	}
	// RE2's \s handles ASCII only. Preserve Python's Unicode whitespace
	// recognition without joining distinct lines in a multi-line command.
	text := strings.Map(func(r rune) rune {
		if r != '\n' && unicode.IsSpace(r) {
			return ' '
		}
		return r
	}, s.Command+" "+s.Summary)
	for _, pat := range patterns {
		if pat.re.MatchString(text) {
			r.Reasons = append(r.Reasons, "auxiliary_pattern:"+pat.label)
		}
	}
	if r.Outside {
		r.Level = "critical"
	} else if len(r.Reasons) > 0 || s.Category == "permissions" {
		r.Level = "high"
	}
	return r
}

func (s snapshot) route() outcome {
	if *s.ReadOnly {
		kind := "session"
		if s.Mission {
			kind = "stage"
		}
		return outcome{"deny", "Denied automatically: " + kind + " is enforced READ_ONLY.", "readonly_policy_guard"}
	}
	if s.Changed {
		return outcome{"deny", "Approval request changed after registration.", "state_guard"}
	}
	r := s.assess()
	if r.Outside {
		if *s.DenyOutside {
			return outcome{"deny", "Denied automatically: requested path, cwd, or grantRoot escapes authorized workspace.", "workspace_boundary_guard"}
		}
		return prompt("Outside workspace.")
	}
	if !s.Mission || s.Root == "" {
		return prompt("Explicit approval required.")
	}
	bound := s.PolicyID != "" || s.Expected.Version != nil
	if s.ACP {
		d := s.acp()
		if d.Action == "deny" || (d.Action == "allow" && !bound) {
			d.By = "acp_stage3_path_guard"
			return d
		}
	}
	if bound {
		if why := s.boundPolicy(); why != "OK" {
			return prompt(why)
		}
		d := s.policyRequest()
		switch d.Action {
		case "deny":
			d.By = "project_policy_deny:" + s.PolicyID
		case "allow":
			d.By = "project_policy:" + s.PolicyID
		}
		return d
	}
	if s.AutoCommands && s.Category == "command_execution" && strings.TrimSpace(s.Command) != "" && r.Level == "medium" && len(r.Reasons) == 0 && len(s.Scopes) == 0 {
		for _, t := range s.Targets {
			if d := s.checkPath(t, false, nil); d.Action != "allow" {
				return prompt(d.Reason)
			}
		}
		return outcome{"allow", "Auto-approved non-high-risk command inside isolated worktree.", "worktree_command_guard"}
	}
	return prompt("Explicit approval required.")
}

// Select the next broker action under its I/O lock. A policy-based allow
// always needs the transport's final dispatch callback. The SQL transaction
// independently checks cancellation, deadline, generation and policy again.
func (s snapshot) commit() outcome {
	if s.Cancelled {
		return outcome{"cancel", "Denied: mission cancelled before approval reply dispatch.", "cancellation_guard"}
	}
	now, e1 := time.Parse(time.RFC3339Nano, s.Now)
	deadline, e2 := time.Parse(time.RFC3339Nano, s.Deadline)
	if e1 != nil || e2 != nil || !now.Before(deadline) {
		return outcome{"timeout", "Approval deadline elapsed without a valid decision.", "timeout_guard"}
	}
	if !*s.Approved {
		return deny("OK")
	}
	if s.Defer || strings.HasPrefix(s.Origin, "project_policy:") {
		return outcome{"defer", "OK", s.Origin}
	}
	return outcome{"dispatch", "OK", s.Origin}
}

func (s snapshot) dispatch() outcome {
	if s.Cancelled {
		return deny("MISSION_CANCELLED")
	}
	if s.Changed {
		return deny("APPROVAL_REQUEST_CHANGED")
	}
	if s.Origin == "human" {
		if *s.ReadOnly || (*s.DenyOutside && s.assess().Outside) {
			return deny("APPROVAL_BOUNDARY_CHANGED")
		}
		if s.ACP && s.Root != "" && s.acp().Action == "deny" {
			return deny("APPROVAL_PATH_RECHECK_REFUSED")
		}
		return allow("OK")
	}
	if strings.HasPrefix(s.Origin, "project_policy:") {
		if s.Root == "" {
			return deny("POLICY_WORKSPACE_MISSING_BEFORE_DISPATCH")
		}
		if why := s.boundPolicy(); why != "OK" {
			return deny(why)
		}
	}
	d := s.route()
	if d.Action != "allow" || d.By != s.Origin {
		if strings.HasPrefix(s.Origin, "project_policy:") {
			return deny("POLICY_PATH_RECHECK_REFUSED")
		}
		return deny("APPROVAL_PATH_RECHECK_REFUSED")
	}
	return allow("OK")
}

// Decide is the sole scheduler entry. Missing decision inputs are never
// inferred as permission, including absent read-only and scope restrictions.
func Decide(op string, raw json.RawMessage) (any, error) {
	var s snapshot
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&s); err != nil {
		return nil, err
	}
	invalid := errors.New("invalid approval snapshot")
	switch op {
	case "approval.commit":
		if s.Approved == nil || s.Origin == "" {
			return nil, invalid
		}
		return s.commit(), nil
	case "approval.validity":
		why := s.validity()
		return map[string]any{"valid": why == "OK", "reason": why}, nil
	case "approval.command":
		return shellPrompt(), nil
	case "approval.diff":
		if s.Policy == nil || s.PolicyProtected == nil || s.Diff == nil {
			return nil, invalid
		}
		return s.diff(), nil
	case "approval.path":
		if s.Root == "" || s.Policy == nil || s.PolicyProtected == nil || len(s.Targets) != 1 || s.Forbidden == nil {
			return nil, invalid
		}
		return s.checkPath(s.Targets[0], true, s.Policy.globs()), nil
	}
	if s.Category == "" || s.Targets == nil || s.Scopes == nil {
		return nil, invalid
	}
	if op == "approval.risk" {
		return s.assess(), nil
	}
	if s.Forbidden == nil || s.Protected == nil || s.PolicyProtected == nil {
		return nil, invalid
	}
	switch op {
	case "approval.acp":
		if s.Root == "" {
			return nil, invalid
		}
		return s.acp(), nil
	case "approval.policy":
		if s.Root == "" || s.Policy == nil {
			return nil, invalid
		}
		return s.policyRequest(), nil
	case "approval.route", "approval.dispatch":
		if s.ReadOnly == nil || s.DenyOutside == nil {
			return nil, invalid
		}
		if op == "approval.route" {
			return s.route(), nil
		}
		if !s.Mission || s.Origin == "" {
			return nil, invalid
		}
		return s.dispatch(), nil
	}
	return nil, invalid
}
