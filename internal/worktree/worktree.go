// Package worktree manages linked Git checkouts. The caller holds the repository
// lock across verification of the pinned tree, and add.
package worktree

import (
	"fmt"
	"path/filepath"
	"runtime"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type Request struct {
	ExpectedRepo string
	Root         string
	Protected    []string
	SHA          string
	Target       string
	Slug         string
	Path         string
	Status       string
	Detached     bool
	Force        bool
}

func (q Request) Verify(g *gitexec.Runner) (Verification, error) {
	q.Detached = false
	return verify(g, q), nil
}
func requireFrozen(g *gitexec.Runner) error {
	if g.Frozen == nil || !same(canonical(g.Dir, read(g, "rev-parse", "--git-dir")), g.Frozen.GitDir) {
		return fmt.Errorf("A valid frozen Git context for this repository is required.")
	}
	return nil
}
func (q Request) Add(g *gitexec.Runner) (map[string]string, error) {
	if err := requireFrozen(g); err != nil {
		return nil, err
	}
	return add(g, q)
}
func (q Request) Remove(g *gitexec.Runner) (Removal, error) {
	if err := requireFrozen(g); err != nil {
		return Removal{}, err
	}
	return remove(g, q)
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

func ancestor(g *gitexec.Runner, sha, target string) (bool, error) {
	if sha == "" || target == "" || strings.HasPrefix(sha, "-") || strings.HasPrefix(target, "-") {
		return false, nil
	}
	result, err := g.Run("merge-base", "--is-ancestor", sha, target)
	return err == nil && result.Code == 0, err
}

type snapshot struct {
	Head  string
	Lines []string
	Clean bool
}

func capture(g *gitexec.Runner) (snapshot, error) {
	s := snapshot{
		Head:  read(g, "rev-parse", "--verify", "HEAD"),
		Lines: []string{},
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
