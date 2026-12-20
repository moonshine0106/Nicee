package worktree

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"nice.studio/mygo/internal/gitexec"
)

func fixture(t *testing.T) *gitexec.Runner {
	t.Helper()
	git, err := exec.LookPath("git")
	if err != nil {
		t.Skip("Git unavailable")
	}
	g := &gitexec.Runner{Git: git, Home: t.TempDir(), Dir: t.TempDir()}
	t.Cleanup(func() {
		if err := cleanStage(g.Dir); err != nil {
			t.Error(err)
		}
	})
	for _, name := range []string{"empty_gitconfig", "empty_gitattributes"} {
		if err := os.WriteFile(filepath.Join(g.Home, name), nil, 0600); err != nil {
			t.Fatal(err)
		}
	}
	return g
}

func TestInitializeFailureAndNonempty(t *testing.T) {
	g := fixture(t)
	g.Extra = []string{"-c", "commit.cleanup=invalid"}
	if _, err := initialize(g); err == nil || !strings.Contains(err.Error(), "git commit failed") {
		t.Fatalf("expected commit failure, got %v", err)
	}
	if files, err := os.ReadDir(g.Dir); err != nil || len(files) != 0 {
		t.Fatalf("staging leaked %v, %v", files, err)
	}
	g.Extra = nil
	if result, err := initialize(g); err != nil || result["exists"] {
		t.Fatalf("initialization: %v %v", result, err)
	}
	if result, err := initialize(g); err != nil || !result["exists"] {
		t.Fatalf("re-initialization: %v %v", result, err)
	}
}

func TestRegistrationUsesExactNULFields(t *testing.T) {
	raw := "worktree primary\x00HEAD main\x00\x00worktree a b\nc\x00HEAD abc\x00detached\x00\x00"
	for _, path := range []string{"primary", "a b", "c", "."} {
		if _, ok := registration(raw, path); ok {
			t.Fatalf("matched %q", path)
		}
	}
	if entry, ok := registration(raw, "a b\nc"); !ok || entry["HEAD"] != "abc" {
		t.Fatalf("registration %v", entry)
	}
}

func TestManagedLifecycle(t *testing.T) {
	g := fixture(t)
	if _, err := initialize(g); err != nil {
		t.Fatal(err)
	}
	prep, err := prepare(g, request{})
	if err != nil || prep["target_branch"] != "main" {
		t.Fatalf("prepare: %v %v", prep, err)
	}
	root := filepath.Join(t.TempDir(), "目录 space")
	q := request{Root: root, Slug: "task-1", SHA: prep["sha"]}
	for _, slug := range []string{"..", ".", "x/y", "x\\y"} {
		invalid := q
		invalid.Slug = slug
		if _, err := add(g, invalid); err == nil {
			t.Fatalf("accepted %q", slug)
		}
	}
	added, err := add(g, q)
	if err != nil {
		t.Fatal(err)
	}
	path := added["path"]
	wt := g.At(path)
	for _, q := range []request{{ExpectedRepo: g.Home}, {Root: g.Home}, {Protected: []string{"nice/task-1"}}} {
		if verify(wt, q).Isolated {
			t.Fatalf("accepted %+v", q)
		}
	}
	if _, err := add(g, q); err == nil {
		t.Fatal("overwrote existing worktree")
	}
	rm := request{Path: path, Status: "running", Target: "main"}
	expectRetained := func(reason string) {
		t.Helper()
		got, err := remove(g, rm)
		if err != nil || got.Removed || !strings.Contains(got.Reason, reason) {
			t.Fatalf("expected %q, got %+v %v", reason, got, err)
		}
	}
	expectRetained("task status")
	rm.Status = "completed"
	if err := os.WriteFile(filepath.Join(path, "user.txt"), []byte("retain"), 0600); err != nil {
		t.Fatal(err)
	}
	expectRetained("uncommitted")
	if err := checked(wt, "stage", "add", "user.txt"); err != nil {
		t.Fatal(err)
	}
	if err := checked(wt, "commit", "-c", "user.name=Nice", "-c", "user.email=nice@local", "commit", "-m", "change"); err != nil {
		t.Fatal(err)
	}
	expectRetained("ancestor")
	if err := checked(g, "merge", "merge", "--ff-only", "nice/task-1"); err != nil {
		t.Fatal(err)
	}
	if got, err := remove(g, rm); err != nil || !got.Removed {
		t.Fatalf("remove: %+v %v", got, err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("directory remained")
	}
}

func TestForceRejectsExternalWorktree(t *testing.T) {
	g := fixture(t)
	if _, err := initialize(g); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "external")
	if err := checked(g, "add", "worktree", "add", "-b", "nice/external", path, "HEAD"); err != nil {
		t.Fatal(err)
	}
	if got, err := remove(g, request{Path: path, Force: true}); err != nil || got.Removed || !strings.Contains(got.Reason, "ownership") {
		t.Fatalf("expected ownership refusal, got %+v %v", got, err)
	}
}
