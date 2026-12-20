package approval

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func fixture(t *testing.T) snapshot {
	root := t.TempDir()
	ro, outside := false, true
	return snapshot{
		Root: root, Mission: true, ReadOnly: &ro, DenyOutside: &outside, ACP: true, AutoCommands: true,
		Category: "file_change", Targets: []pathFact{{"src/app.py", filepath.Join(root, "src", "app.py")}},
		Effects: []string{"src/app.py"}, Scopes: []pathFact{}, Forbidden: []string{filepath.Join(root, "private")},
		Protected: []string{"security/"}, PolicyProtected: []string{"security/", ".env.*"},
	}
}

func TestOrderAndRisk(t *testing.T) {
	s := fixture(t)
	s.Scopes = []pathFact{{Raw: "special:root"}, {Raw: "glob:**"}, {Raw: "network:enabled"}}
	s.Command = "git push origin HEAD"
	*s.ReadOnly = true
	if d := s.route(); d.By != "readonly_policy_guard" {
		t.Fatal(d)
	}
	*s.ReadOnly = false
	if d := s.route(); d.By != "workspace_boundary_guard" {
		t.Fatal(d)
	}
	if r := s.assess(); r.Level != "critical" || len(r.Reasons) != 4 {
		t.Fatal(r)
	}
	s.Category = "command_execution"
	s.Scopes = []pathFact{}
	if d := s.route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
	s.Command = "git status"
	if d := s.route(); d.By != "worktree_command_guard" {
		t.Fatal(d)
	}
	s.Origin = "worktree_command_guard"
	s.Command = "Remove-Item -Recurse x"
	if d := s.dispatch(); d.Action != "deny" {
		t.Fatal(d)
	}
	s.Cancelled = true
	if d := s.dispatch(); d.Reason != "MISSION_CANCELLED" {
		t.Fatal(d)
	}
}

func TestProjectPolicy(t *testing.T) {
	s := fixture(t)
	p := &policy{ID: "p", Repo: "repo", Branch: "main", Expires: "2031-01-01T00:00:00Z", Signed: true,
		GateSHA: Digest("[]"), Gates: "[]", Globs: `["src/**/*.py"]`}
	p.Version = p.version()
	s.Expected = expectations{Now: "2030-01-01T00:00:00Z", Version: &p.Version}
	s.PolicyID = p.ID
	s.Policy = p
	if d := s.route(); d.By != "project_policy:p" {
		t.Fatal(d)
	}
	s.Origin = "project_policy:p"
	if d := s.dispatch(); d.Action != "allow" {
		t.Fatal(d)
	}
	p.Revoked = "now"
	if d := s.dispatch(); d.Reason != "POLICY_REVOKED" {
		t.Fatal(d)
	}
	p.Revoked = ""
	p.Globs = `["**"]`
	if d := s.dispatch(); d.Reason != "POLICY_VERSION_TAMPERED" {
		t.Fatal(d)
	}
	p.Version = p.version()
	s.Expected.Now = p.Expires
	if d := s.dispatch(); d.Reason != "POLICY_EXPIRED" {
		t.Fatal(d)
	}
	s.Expected.Now = "2030-01-01T00:00:00Z"
	s.Effects = nil
	if d := s.route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
	s.Diff = []string{"src/main.py", "src/.env.dev"}
	if result := s.diff(); result["valid"] != false || !strings.Contains(result["reason"].(string), "PROTECTED_PATH") {
		t.Fatal(result)
	}
	s.Command = "git status"
	if d := s.route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
}

func TestPathRecheckAndGlobs(t *testing.T) {
	s := fixture(t)
	if d := s.route(); d.By != "acp_stage3_path_guard" {
		t.Fatal(d)
	}
	s.Origin = "acp_stage3_path_guard"
	for _, name := range []string{"security/app.py", ".git/index", "private/db", "../neighbor/file"} {
		s.Targets[0].Resolved = filepath.Join(s.Root, name)
		if d := s.dispatch(); d.Action != "deny" {
			t.Fatal(name, d)
		}
	}
	globs := policy{Globs: `["src/**/*.go","tests/?_*.py","docs/*"]`}.globs()
	for name, want := range map[string]bool{
		"src/mod.go": true, "src/pkg/mod.go": true, "tests/a_b.py": true, "tests/ab_c.py": false,
		"docs/inside/file": false, "docs/file": true, "pkg/mod.go": false,
	} {
		if globs.matches(name) != want {
			t.Error(name)
		}
	}
}

func TestProtocol(t *testing.T) {
	for _, raw := range []string{`{}`, `{"Category":"file_change","Targets":[],"Scopes":[]}`, `{"AutoCommands":"yes"}`, `{"typo":true}`} {
		if _, err := Decide("approval.route", json.RawMessage(raw)); err == nil {
			t.Fatal(raw)
		}
	}
	s := fixture(t)
	body, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	d, err := Decide("approval.route", body)
	if err != nil || d.(outcome).Action != "allow" {
		t.Fatal(d, err)
	}
}

func TestCommit(t *testing.T) {
	yes := true
	s := snapshot{Approved: &yes, Origin: "human", Now: "2031-01-01T00:00:00Z", Deadline: "2031-01-01T00:00:01Z"}
	if d := s.commit(); d.Action != "dispatch" {
		t.Fatal(d)
	}
	s.Origin = "project_policy:p"
	if d := s.commit(); d.Action != "defer" {
		t.Fatal(d)
	}
	s.Now = s.Deadline
	if d := s.commit(); d.Action != "timeout" {
		t.Fatal(d)
	}
	s.Cancelled = true
	if d := s.commit(); d.Action != "cancel" {
		t.Fatal(d)
	}
}
