package gitmerge

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"nice.studio/mygo/internal/gitexec"
)

func write(t *testing.T, root, name, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(root, name), []byte(content), 0600); err != nil {
		t.Fatal(err)
	}
}

func git(t *testing.T, g *gitexec.Runner, args ...string) string {
	t.Helper()
	res, err := g.Run(args...)
	if err != nil || res.Code != 0 {
		t.Fatalf("%v: %v %s", args, err, res.Stderr)
	}
	return strings.TrimSpace(string(res.Stdout))
}

func fixture(t *testing.T) (*gitexec.Runner, request) {
	t.Helper()
	path, err := exec.LookPath("git")
	if err != nil {
		t.Fatal(err)
	}
	g := &gitexec.Runner{Git: path, Dir: t.TempDir(), Home: t.TempDir()}
	// On Windows loose Git objects are read-only, even inside t.TempDir.
	t.Cleanup(func() {
		if err := filepath.Walk(g.Dir, func(p string, info os.FileInfo, err error) error {
			if err == nil && info.Mode().IsRegular() {
				return os.Chmod(p, 0600)
			}
			return err
		}); err != nil {
			t.Error(err)
		}
	})
	write(t, g.Home, "empty_gitconfig", "")
	write(t, g.Home, "empty_gitattributes", "")
	git(t, g, "init", "--initial-branch=main", "--template=")
	git(t, g, "config", "user.name", "Offline")
	git(t, g, "config", "user.email", "test@local")
	write(t, g.Dir, "file", "base\n")
	git(t, g, "add", "file")
	git(t, g, "commit", "-m", "base")
	old := git(t, g, "rev-parse", "HEAD")
	git(t, g, "checkout", "-b", "topic")
	write(t, g.Dir, "file", "candidate\n")
	git(t, g, "commit", "-am", "topic")
	head := git(t, g, "rev-parse", "HEAD")
	git(t, g, "checkout", "main")
	dir := filepath.Join(g.Dir, ".git")
	cfg, err := os.ReadFile(filepath.Join(dir, "config"))
	if err != nil {
		t.Fatal(err)
	}
	digest := func(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }
	g.Frozen = &gitexec.Frozen{
		Common: dir, GitDir: dir, CheckTree: true,
		Config:     digest([]byte(digest(cfg) + "|MISSING|" + digest(nil))),
		Attributes: digest([]byte("MISSING|MISSING|" + digest(nil))),
	}
	return g, request{Target: "main", Candidate: "topic", Old: old, Head: head, Author: "Nice", Email: "nice@local", Approval: "ap-123", Receipt: "rc-1", Limit: 40}
}

func call(t *testing.T, g *gitexec.Runner, r request, op string) reply {
	t.Helper()
	raw, err := json.Marshal(r)
	if err != nil {
		t.Fatal(err)
	}
	value, err := Handle(g, "merge."+op, raw)
	if err != nil {
		t.Fatal(err)
	}
	return value.(reply)
}

func TestDualRefAndRecovery(t *testing.T) {
	g, r := fixture(t)
	r.OID = call(t, g, r, "precompute")["oid"].(string)
	if git(t, g, "show", "-s", "--format=%P", r.OID) != r.Old+" "+r.Head || !strings.Contains(git(t, g, "show", "-s", "--format=%B", r.OID), "Nice-Review-Receipt: rc-1") {
		t.Fatal("parents or receipt mismatch")
	}
	git(t, g, "update-ref", "refs/heads/topic", r.Old)
	if call(t, g, r, "update")["rejected"] == nil || git(t, g, "rev-parse", "main") != r.Old {
		t.Fatal("candidate CAS failed")
	}
	git(t, g, "update-ref", "refs/heads/topic", r.Head)
	git(t, g, "update-ref", "refs/heads/main", r.Head)
	if call(t, g, r, "update")["rejected"] == nil || git(t, g, "rev-parse", "main") != r.Head {
		t.Fatal("target CAS failed")
	}
	git(t, g, "update-ref", "refs/heads/main", r.Old)
	if call(t, g, r, "update")["committed"] != true || call(t, g, r, "find")["oid"] != r.OID {
		t.Fatal("missing merge")
	}
	r.Approval = "ap-12"
	if call(t, g, r, "find")["oid"] != nil {
		t.Fatal("partial approval matched")
	}
	probe := call(t, g, r, "probe")
	if probe["is_landed"] != true || probe["target_worktree_clean"] != true {
		t.Fatal(probe)
	}
	if call(t, g, r, "sync")["changed"] != true || call(t, g, r, "sync")["changed"] != false {
		t.Fatal("sync must be idempotent")
	}
	git(t, g, "commit", "--allow-empty", "-m", "next")
	r.Managed = true
	if call(t, g, r, "probe")["is_landed"] != true || call(t, g, r, "sync")["status"] != "skipped_target_advanced" {
		t.Fatal("advanced target")
	}
}

func TestConflictAndInterruptedUpdate(t *testing.T) {
	g, r := fixture(t)
	write(t, g.Dir, "file", "conflict\n")
	git(t, g, "commit", "-am", "conflict")
	r.Old = git(t, g, "rev-parse", "HEAD")
	if call(t, g, r, "precompute")["rejected"] == nil {
		t.Fatal("conflict accepted")
	}
	r.OID = r.Head
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	g.Context = cancelled
	if result, err := r.update(g); err == nil || result != nil {
		t.Fatal("interrupted update must have unknown outcome")
	}
}
