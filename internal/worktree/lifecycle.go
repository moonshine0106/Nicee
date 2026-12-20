package worktree

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

func checked(g *gitexec.Runner, label string, args ...string) error {
	result, err := g.Run(args...)
	if err != nil {
		return err
	}
	if result.Code != 0 {
		return fmt.Errorf("%s: %s", label, strings.TrimSpace(string(result.Stderr)))
	}
	return nil
}

// Git writes read-only objects on Windows. A failed publish can otherwise
// leave part of the private staging repository in the selected directory.
func cleanStage(stage string) error {
	if err := os.RemoveAll(stage); err == nil {
		return nil
	}
	if err := filepath.WalkDir(stage, func(path string, d os.DirEntry, err error) error {
		if err == nil && d.Type().IsRegular() {
			return os.Chmod(path, 0600)
		}
		return err
	}); err != nil {
		return err
	}
	return os.RemoveAll(stage)
}

func initialize(g *gitexec.Runner) (result map[string]bool, err error) {
	conflict := map[string]bool{"exists": true}
	entries, err := os.ReadDir(g.Dir)
	if err != nil {
		return nil, err
	}
	if len(entries) != 0 {
		return conflict, nil
	}

	// Publish .git only after the initial commit succeeds. This newly allocated
	// staging directory is the only directory we ever remove recursively.
	stage, err := os.MkdirTemp(g.Dir, ".nice-init-")
	if err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, cleanStage(stage)) }()
	temp := g.At(stage)
	if err := checked(temp, "git init failed", "init", "--initial-branch=main", "--template="); err != nil {
		return nil, err
	}
	if err := checked(temp, "git commit failed", "-c", "user.name=Nice", "-c", "user.email=nice@local",
		"-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Initial commit"); err != nil {
		return nil, err
	}
	entries, err = os.ReadDir(g.Dir)
	if err != nil {
		return nil, err
	}
	if len(entries) != 1 || entries[0].Name() != filepath.Base(stage) {
		return conflict, nil
	}
	if err := os.Rename(filepath.Join(stage, ".git"), filepath.Join(g.Dir, ".git")); err != nil {
		return nil, err
	}
	return map[string]bool{"exists": false}, nil
}

func prepare(g *gitexec.Runner, q request) (map[string]string, error) {
	if !same(canonical("", g.Dir), canonical(g.Dir, read(g, "rev-parse", "--show-toplevel"))) {
		return nil, fmt.Errorf("`%s` is not a Git repository root.", g.Dir)
	}
	branch := strings.TrimSpace(q.Branch)
	if branch == "" && !q.Detached {
		branch = read(g, "symbolic-ref", "--quiet", "--short", "HEAD")
		if branch == "" {
			return nil, fmt.Errorf("Repository `%s` has detached HEAD; pass explicit `base_branch`.", g.Dir)
		}
	}
	var sha string
	if q.Start != "" || q.Detached {
		sha = read(g, "rev-parse", "--verify", "--end-of-options", q.Start+"^{commit}")
		if sha == "" {
			return nil, fmt.Errorf("Invalid `start_point` commit `%s`.", q.Start)
		}
	} else {
		var err error
		sha, err = branchHead(g, branch)
		if err != nil {
			return map[string]string{"branch_error": err.Error()}, nil
		}
	}
	return map[string]string{"sha": sha, "target_branch": branch}, nil
}

var (
	safeSlug = regexp.MustCompile(`^[a-zA-Z0-9._-]+$`)
	fullSHA  = regexp.MustCompile(`^([0-9a-f]{40}|[0-9a-f]{64})$`)
)

// Store provenance in per-worktree Git metadata, outside the checkout. Force
// must never turn a caller-supplied path into an arbitrary deletion target.
const ownershipFile = "nice-worktree.json"

type ownership struct {
	Path    string `json:"path"`
	Branch  string `json:"branch"`
	Initial string `json:"initial"`
}

func add(g *gitexec.Runner, q request) (map[string]string, error) {
	if !fullSHA.MatchString(q.SHA) {
		return nil, fmt.Errorf("Expected a pinned commit ID.")
	}
	if !filepath.IsAbs(q.Root) || !safeSlug.MatchString(q.Slug) || !filepath.IsLocal(q.Slug) || q.Slug == "." {
		return nil, fmt.Errorf("Invalid managed worktree destination.")
	}
	if err := os.MkdirAll(q.Root, 0755); err != nil {
		return nil, err
	}
	if !same(canonical("", q.Root), q.Root) {
		return nil, fmt.Errorf("Managed worktree root changed: `%s`.", q.Root)
	}
	path := filepath.Join(q.Root, q.Slug)
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		return nil, fmt.Errorf("Managed worktree path already exists: `%s`.", path)
	}
	branch := ""
	args := []string{"worktree", "add"}
	if q.Detached {
		args = append(args, "--detach")
	} else {
		branch = "nice/" + q.Slug
		args = append(args, "-b", branch)
	}
	args = append(args, path, q.SHA)
	if err := checked(g, fmt.Sprintf("Failed to provision linked worktree `%s`", path), args...); err != nil {
		return nil, err
	}
	q.ExpectedRepo = g.Dir
	v := verify(g.At(path), q)
	if !v.Isolated {
		return nil, fmt.Errorf("Newly provisioned worktree failed isolation verification: %s", v.Reason)
	}
	if v.Branch != branch || v.head != q.SHA {
		return nil, fmt.Errorf("New worktree branch or HEAD changed during provisioning.")
	}
	mark, err := os.OpenFile(filepath.Join(v.gitDir, ownershipFile), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return nil, err
	}
	err = json.NewEncoder(mark).Encode(ownership{Path: path, Branch: branch, Initial: q.SHA})
	closeErr := mark.Close()
	if err != nil {
		return nil, err
	}
	if closeErr != nil {
		return nil, closeErr
	}
	return map[string]string{"path": path, "branch": branch}, nil
}

type removal struct {
	Removed bool   `json:"removed"`
	Reason  string `json:"reason"`
}

func remove(g *gitexec.Runner, q request) (removal, error) {
	retain := func(reason string, args ...any) (removal, error) {
		return removal{Reason: fmt.Sprintf("Retaining worktree `%s` because ", q.Path) + fmt.Sprintf(reason, args...)}, nil
	}
	if !filepath.IsAbs(q.Path) || !same(canonical("", q.Path), q.Path) || same(g.Dir, q.Path) {
		return retain("its path is not a separate linked checkout.")
	}
	if !q.Detached && !q.Force {
		switch q.Status {
		case "pending", "routed", "completed", "cancelled":
		default:
			return retain("task status is `%s`.", q.Status)
		}
	}
	wt := g.At(q.Path)
	q.ExpectedRepo = g.Dir
	v := verify(wt, q)
	if !v.Isolated {
		return retain("isolation verification failed: %s", v.Reason)
	}
	var owner ownership
	raw, err := os.ReadFile(filepath.Join(v.gitDir, ownershipFile))
	if err != nil || json.Unmarshal(raw, &owner) != nil || !same(q.Path, owner.Path) || owner.Branch != v.Branch ||
		!fullSHA.MatchString(owner.Initial) || (q.Detached && owner.Initial != v.head) ||
		(!q.Detached && v.Branch != "nice/"+filepath.Base(q.Path)) {
		return retain("Nice ownership or the expected checkout could not be verified.")
	}
	force := q.Force && !q.Detached
	if !force {
		snap, err := capture(wt)
		if err != nil {
			return removal{}, err
		}
		if !snap.Clean {
			return retain("it has uncommitted changes (%d entries).", len(snap.Lines))
		}
		if snap.Head == "" || snap.Head != v.head {
			return retain("HEAD cannot be confirmed.")
		}
		if !q.Detached {
			if q.Target == "" {
				return retain("`target_branch` is unknown; cannot verify ancestry.")
			}
			merged, err := ancestor(g, snap.Head, "refs/heads/"+q.Target)
			if err != nil {
				return removal{}, err
			}
			if !merged {
				return retain("current HEAD `%.12s` is NOT confirmed as an ancestor of target branch `%s`.", snap.Head, q.Target)
			}
		}
	}
	args := []string{"worktree", "remove"}
	if force {
		args = append(args, "--force")
	}
	result, err := g.Run(append(args, q.Path)...)
	if err != nil {
		return removal{}, err
	}
	if result.Code != 0 {
		return removal{Reason: "git worktree remove failed: " + strings.TrimSpace(string(result.Stderr))}, nil
	}
	return removal{Removed: true, Reason: fmt.Sprintf("Removed managed worktree `%s`.", q.Path)}, nil
}
