package worktree

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type verification struct {
	Git      bool   `json:"is_git_repo"`
	Isolated bool   `json:"is_isolated_worktree"`
	Branch   string `json:"branch"`
	Common   string `json:"repo_common_dir"`
	Reason   string `json:"reason"`
	gitDir   string
	head     string
}

func (v verification) reject(reason string, args ...any) verification {
	v.Reason = fmt.Sprintf(reason, args...)
	return v
}

// With -z each record ends in two NULs. Paths may include spaces or newlines.
// Never accept the first (primary) worktree even when its .git is a file.
func registration(raw, path string) (map[string]string, bool) {
	_, linked, found := strings.Cut(raw, "\x00\x00")
	if !found {
		return nil, false
	}
	for _, record := range strings.Split(linked, "\x00\x00") {
		values := make(map[string]string)
		for _, field := range strings.Split(record, "\x00") {
			key, value, _ := strings.Cut(field, " ")
			values[key] = value
		}
		if values["worktree"] != "" && same(filepath.Clean(values["worktree"]), path) {
			return values, true
		}
	}
	return nil, false
}

func verify(g *gitexec.Runner, q request) verification {
	v := verification{}
	dir := canonical("", g.Dir)
	if dir == "" {
		return v.reject("Workspace directory does not exist.")
	}
	paths := strings.Split(strings.ReplaceAll(read(g, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"), "\r\n", "\n"), "\n")
	if len(paths) != 3 {
		return v.reject("Not a Git repository; cannot verify worktree isolation.")
	}
	v.Git = true
	if !same(dir, canonical(dir, paths[0])) {
		return v.reject("Workspace cwd `%s` does not match worktree root `%s`.", dir, paths[0])
	}
	v.Common = canonical(dir, paths[2])
	marker := filepath.Join(dir, ".git")
	if st, err := os.Lstat(marker); err != nil || !st.Mode().IsRegular() {
		return v.reject("Primary Git working tree detected (.git is not a linked worktree file).")
	}
	v.gitDir = canonical(dir, paths[1])
	if v.Common == "" || v.gitDir == "" || !same(filepath.Dir(v.gitDir), filepath.Join(v.Common, "worktrees")) {
		return v.reject("Git dir `%s` is not a linked worktree entry (possible submodule).", v.gitDir)
	}
	backlink, err := os.ReadFile(filepath.Join(v.gitDir, "gitdir"))
	if err != nil || !same(canonical(v.gitDir, strings.TrimRight(string(backlink), "\r\n")), marker) {
		return v.reject("Linked worktree metadata does not point back to `%s`.", dir)
	}
	entry, ok := registration(read(g, "worktree", "list", "--porcelain", "-z"), dir)
	if !ok {
		return v.reject("Directory is not registered as a linked worktree in `git worktree list`.")
	}
	v.head = entry["HEAD"]
	// Read the full ref to avoid ambiguous short names (e.g. a tag named main).
	ref, err := g.Run("symbolic-ref", "--quiet", "HEAD")
	if err != nil {
		return v.reject("Could not determine worktree branch.")
	}
	if q.Detached {
		if _, ok := entry["detached"]; !ok || ref.Code != 1 {
			return v.reject("Expected a detached snapshot worktree.")
		}
	} else {
		name := strings.TrimRight(string(ref.Stdout), "\r\n")
		if ref.Code != 0 || !strings.HasPrefix(name, "refs/heads/") || entry["branch"] != name {
			return v.reject("Detached HEAD is not permitted for isolated `accept-edits` mode.")
		}
		v.Branch = strings.TrimPrefix(name, "refs/heads/")
		if slices.Contains(q.Protected, v.Branch) {
			return v.reject("Worktree is checked out on protected branch `%s`.", v.Branch)
		}
	}
	if q.ExpectedRepo != "" {
		common := read(g.At(q.ExpectedRepo), "rev-parse", "--git-common-dir")
		if !same(v.Common, canonical(q.ExpectedRepo, common)) {
			return v.reject("Worktree does not belong to expected repository `%s`.", q.ExpectedRepo)
		}
	}
	if q.Root != "" && !within(canonical("", q.Root), dir) {
		return v.reject("Worktree `%s` is outside managed root `%s`.", dir, q.Root)
	}
	v.Isolated = true
	v.Reason = fmt.Sprintf("Verified registered linked Git worktree on branch `%s`.", v.Branch)
	return v
}
