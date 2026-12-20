// Package worktree manages linked Git checkouts. The caller holds the repository
// lock across prepare, verification of the pinned tree, and add.
package worktree

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type request struct {
	ExpectedRepo string   `json:"expected_repo"`
	Root         string   `json:"root"`
	Protected    []string `json:"protected"`
	Branch       string   `json:"branch"`
	Start        string   `json:"start"`
	SHA          string   `json:"sha"`
	Target       string   `json:"target"`
	Slug         string   `json:"slug"`
	Path         string   `json:"path"`
	Status       string   `json:"status"`
	Detached     bool     `json:"detached"`
	Force        bool     `json:"force"`
}

func Handle(g *gitexec.Runner, op string, raw json.RawMessage) (any, error) {
	var q request
	if err := json.Unmarshal(raw, &q); err != nil {
		return nil, err
	}
	if op == "worktree.add" || op == "worktree.remove" {
		if g.Frozen == nil || !same(canonical(g.Dir, read(g, "rev-parse", "--git-dir")), g.Frozen.GitDir) {
			return nil, fmt.Errorf("A valid frozen Git context for this repository is required.")
		}
	}
	switch op {
	case "worktree.verify":
		q.Detached = false
		return verify(g, q), nil
	case "worktree.snapshot":
		return capture(g)
	case "worktree.head":
		sha, err := branchHead(g, q.Branch)
		return map[string]string{"sha": sha}, err
	case "worktree.ancestor":
		ok, err := ancestor(g, q.SHA, q.Target)
		return map[string]bool{"ancestor": ok}, err
	case "worktree.lock_root":
		return map[string]string{"root": lockRoot(g)}, nil
	case "worktree.init":
		return initialize(g)
	case "worktree.prepare":
		return prepare(g, q)
	case "worktree.add":
		return add(g, q)
	case "worktree.remove":
		return remove(g, q)
	default:
		return nil, fmt.Errorf("unknown worktree operation %q", op)
	}
}

// An unavailable value never counts as positive evidence of isolation or a
// valid commit. Missing HEAD and a detached branch are normal snapshot states.
func read(g *gitexec.Runner, args ...string) string {
	result, err := g.Run(args...)
	if err != nil || result.Code != 0 {
		return ""
	}
	return strings.TrimRight(string(result.Stdout), "\r\n")
}

func canonical(dir, path string) string {
	if path == "" {
		return ""
	}
	if !filepath.IsAbs(path) {
		path = filepath.Join(dir, path)
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		return ""
	}
	return resolved
}

func within(root, path string) bool {
	if root == "" || path == "" {
		return false
	}
	rel, err := filepath.Rel(root, path)
	return err == nil && filepath.IsLocal(rel)
}

func same(a, b string) bool {
	return a != "" && b != "" && (a == b || (runtime.GOOS == "windows" && strings.EqualFold(a, b)))
}

func lockRoot(g *gitexec.Runner) string {
	if top := canonical(g.Dir, read(g, "rev-parse", "--show-toplevel")); top != "" {
		return top
	}
	for path := g.Dir; ; path = filepath.Dir(path) {
		if _, err := os.Stat(filepath.Join(path, ".git")); err == nil {
			return path
		}
		if path == filepath.Dir(path) {
			return ""
		}
	}
}

func branchHead(g *gitexec.Runner, name string) (string, error) {
	for _, ref := range []string{"refs/heads/" + name, name} {
		if sha := read(g, "rev-parse", "--verify", "--end-of-options", ref); sha != "" {
			return sha, nil
		}
	}
	return "", fmt.Errorf("Cannot resolve branch `%s` in `%s`.", name, g.Dir)
}

func ancestor(g *gitexec.Runner, sha, target string) (bool, error) {
	if sha == "" || target == "" || strings.HasPrefix(sha, "-") || strings.HasPrefix(target, "-") {
		return false, nil
	}
	result, err := g.Run("merge-base", "--is-ancestor", sha, target)
	return err == nil && result.Code == 0, err
}

type snapshot struct {
	Head   string   `json:"head_sha"`
	Branch string   `json:"branch"`
	Lines  []string `json:"porcelain_lines"`
	Clean  bool     `json:"is_clean"`
}

func capture(g *gitexec.Runner) (snapshot, error) {
	s := snapshot{
		Head:   read(g, "rev-parse", "--verify", "HEAD"),
		Branch: read(g, "symbolic-ref", "--quiet", "--short", "HEAD"),
		Lines:  []string{},
	}
	args := []string{"status", "--porcelain=v1", "--untracked-files=all"}
	result, err := g.Run(args...)
	if err != nil || result.Code != 0 {
		return s, err
	}
	if runtime.GOOS == "windows" && len(result.Stdout) > 0 && g.RetryCRLF() {
		retry, err := g.Run(append([]string{"-c", "core.autocrlf=true"}, args...)...)
		if err == nil && retry.Code == 0 {
			result = retry
		}
	}
	for _, line := range strings.Split(string(result.Stdout), "\n") {
		if strings.TrimSpace(line) != "" {
			s.Lines = append(s.Lines, strings.TrimSuffix(line, "\r"))
		}
	}
	s.Clean = len(s.Lines) == 0
	return s, nil
}
