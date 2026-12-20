package approval

import (
	"path/filepath"
	"strings"
	"testing"
)

func fixture(t *testing.T) Snapshot {
	root := t.TempDir()
	ro, outside := false, true
	return Snapshot{
		Root: root, Mission: true, ReadOnly: &ro, DenyOutside: &outside, ACP: true, AutoCommands: true,
		Category: "file_change", Targets: []PathFact{{"src/app.py", filepath.Join(root, "src", "app.py")}},
		Effects: []string{"src/app.py"}, Scopes: []PathFact{}, Forbidden: []string{filepath.Join(root, "private")},
		Protected: []string{"security/"}, PolicyProtected: []string{"security/", ".env.*"},
	}
}

func TestOrderAndRisk(t *testing.T) {
	s := fixture(t)
	s.Scopes = []PathFact{{Raw: "special:root"}, {Raw: "glob:**"}, {Raw: "network:enabled"}}
	s.Command = "git push origin HEAD"
	*s.ReadOnly = true
	if _, d := s.Route(); d.By != "readonly_policy_guard" {
		t.Fatal(d)
	}
	*s.ReadOnly = false
	if _, d := s.Route(); d.By != "workspace_boundary_guard" {
		t.Fatal(d)
	}
	if r := s.assess(); r.Level != "critical" || len(r.Reasons) != 4 {
		t.Fatal(r)
	}
	s.Category = "command_execution"
	s.Scopes = []PathFact{}
	if _, d := s.Route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
	s.Command = "git status"
	if _, d := s.Route(); d.By != "worktree_command_guard" {
		t.Fatal(d)
	}
	s.Origin = "worktree_command_guard"
	s.Command = "Remove-Item -Recurse x"
	if d := s.Dispatch(); d.Action != "deny" {
		t.Fatal(d)
	}
	s.Cancelled = true
	if d := s.Dispatch(); d.Reason != "MISSION_CANCELLED" {
		t.Fatal(d)
	}
}

func TestProjectPolicy(t *testing.T) {
	s := fixture(t)
	p := &Policy{ID: "p", Repo: "repo", Branch: "main", Expires: "2031-01-01T00:00:00Z", Signed: true,
		GateSHA: Digest("[]"), Gates: "[]", Globs: `["src/**/*.py"]`}
	p.Version = p.version()
	s.Expected = Expectations{Now: "2030-01-01T00:00:00Z", Version: &p.Version}
	s.PolicyID = p.ID
	s.Policy = p
	if _, d := s.Route(); d.By != "project_policy:p" {
		t.Fatal(d)
	}
	s.Origin = "project_policy:p"
	if d := s.Dispatch(); d.Action != "allow" {
		t.Fatal(d)
	}
	p.Revoked = "now"
	if d := s.Dispatch(); d.Reason != "POLICY_REVOKED" {
		t.Fatal(d)
	}
	p.Revoked = ""
	p.Globs = `["**"]`
	if d := s.Dispatch(); d.Reason != "POLICY_VERSION_TAMPERED" {
		t.Fatal(d)
	}
	p.Version = p.version()
	s.Expected.Now = p.Expires
	if d := s.Dispatch(); d.Reason != "POLICY_EXPIRED" {
		t.Fatal(d)
	}
	s.Expected.Now = "2030-01-01T00:00:00Z"
	s.Effects = nil
	if _, d := s.Route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
	diff := []string{"src/main.py", "src/.env.dev"}
	if result := CheckDiff(p.Globs, s.PolicyProtected, diff); result.Valid || !strings.Contains(result.Reason, "PROTECTED_PATH") {
		t.Fatal(result)
	}
	s.Command = "git status"
	if _, d := s.Route(); d.Action != "prompt_human" {
		t.Fatal(d)
	}
}

func TestPathRecheckAndGlobs(t *testing.T) {
	s := fixture(t)
	if _, d := s.Route(); d.By != "acp_stage3_path_guard" {
		t.Fatal(d)
	}
	s.Origin = "acp_stage3_path_guard"
	for _, name := range []string{"security/app.py", ".git/index", "private/db", "../neighbor/file"} {
		s.Targets[0].Resolved = filepath.Join(s.Root, name)
		if d := s.Dispatch(); d.Action != "deny" {
			t.Fatal(name, d)
		}
	}
	globs := Policy{Globs: `["src/**/*.go","tests/?_*.py","docs/*"]`}.globs()
	for name, want := range map[string]bool{
		"src/mod.go": true, "src/pkg/mod.go": true, "tests/a_b.py": true, "tests/ab_c.py": false,
		"docs/inside/file": false, "docs/file": true, "pkg/mod.go": false,
	} {
		if globs.matches(name) != want {
			t.Error(name)
		}
	}
}

func TestMissingApprovalFields(t *testing.T) {
	for _, omit := range []func(*Snapshot){
		func(s *Snapshot) { s.Category = "" }, func(s *Snapshot) { s.Targets = nil }, func(s *Snapshot) { s.Scopes = nil },
		func(s *Snapshot) { s.Forbidden = nil }, func(s *Snapshot) { s.Protected = nil }, func(s *Snapshot) { s.PolicyProtected = nil },
		func(s *Snapshot) { s.ReadOnly = nil }, func(s *Snapshot) { s.DenyOutside = nil },
	} {
		s := fixture(t)
		s.Origin = "human"
		omit(&s)
		if _, d := s.Route(); d.Action != "deny" || s.Dispatch().Action != "deny" {
			t.Fatal(d)
		}
	}
	if (Snapshot{Origin: "human"}).Commit().Action != "invalid" || CheckDiff(`["**"]`, nil, []string{"a"}).Valid {
		t.Fatal("incomplete approval accepted")
	}
}

func TestCommit(t *testing.T) {
	yes := true
	s := Snapshot{Approved: &yes, Origin: "human", Now: "2031-01-01T00:00:00Z", Deadline: "2031-01-01T00:00:01Z"}
	if d := s.Commit(); d.Action != "dispatch" {
		t.Fatal(d)
	}
	s.Origin = "project_policy:p"
	if d := s.Commit(); d.Action != "defer" {
		t.Fatal(d)
	}
	s.Now = s.Deadline
	if d := s.Commit(); d.Action != "timeout" {
		t.Fatal(d)
	}
	s.Cancelled = true
	if d := s.Commit(); d.Action != "cancel" {
		t.Fatal(d)
	}
}
