// Package gitmerge runs Git plumbing while the caller holds the repository
// lock. The durable authorization transition separates precompute from update.
package gitmerge

import (
	"fmt"
	"regexp"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type Request struct {
	Target    string
	Candidate string
	Old       string
	Head      string
	OID       string
	Approval  string
	Receipt   string
	Author    string
	Email     string
}

type Result struct {
	Rejected, OID, Status, Error         string
	Committed, Changed, Rebased, Aborted bool
}

func reject(format string, args ...any) *Result {
	return &Result{Rejected: fmt.Sprintf(format, args...)}
}

var oidPattern = regexp.MustCompile(`^([0-9a-f]{40}|[0-9a-f]{64})$`)

func (r Request) validTarget() bool {
	return oidPattern.MatchString(r.Old) && r.Target != "" && !strings.ContainsAny(r.Target+r.Candidate+r.Approval+r.Receipt, "\x00\r\n")
}
func (r Request) validMerge() bool {
	return r.validTarget() && r.Candidate != "" && r.Candidate != r.Target && oidPattern.MatchString(r.Head)
}

func detail(res gitexec.Result) string {
	s := strings.TrimSpace(string(res.Stderr))
	if s == "" {
		s = strings.TrimSpace(string(res.Stdout))
	}
	return s
}

func (r Request) identity() map[string]string {
	return map[string]string{
		"GIT_AUTHOR_NAME": r.Author, "GIT_AUTHOR_EMAIL": r.Email,
		"GIT_COMMITTER_NAME": r.Author, "GIT_COMMITTER_EMAIL": r.Email,
	}
}

func (r Request) Precompute(g *gitexec.Runner) (*Result, error) {
	if g.Frozen == nil || !r.validMerge() {
		return reject("Missing verified Git context or invalid arguments for merge.precompute"), nil
	}
	tree, err := g.Run("merge-tree", "--write-tree", r.Old, r.Head)
	if err != nil {
		return nil, err
	}
	oid, _, _ := strings.Cut(strings.TrimSpace(string(tree.Stdout)), "\n")
	oid = strings.TrimSpace(oid)
	if tree.Code != 0 || !oidPattern.MatchString(oid) {
		return reject("git merge-tree failed or detected conflicts between `%.12s` and `%.12s`: %.400s", r.Old, r.Head, detail(tree)), nil
	}
	msg := fmt.Sprintf("Merge nice candidate %s (%.12s) into %s", r.Candidate, r.Head, r.Target)
	trailers := []string{}
	if r.Approval != "" {
		trailers = append(trailers, "Nice-Approval-Id: "+r.Approval)
	}
	if r.Receipt != "" {
		trailers = append(trailers, "Nice-Review-Receipt: "+r.Receipt)
	}
	if len(trailers) > 0 {
		msg += "\n\n" + strings.Join(trailers, "\n")
	}
	commit, err := g.RunWith(nil, r.identity(), "-c", "commit.gpgsign=false", "commit-tree", oid,
		"-p", r.Old, "-p", r.Head, "-m", msg)
	if err != nil {
		return nil, err
	}
	merge := strings.TrimSpace(string(commit.Stdout))
	if commit.Code != 0 || !oidPattern.MatchString(merge) {
		return reject("git commit-tree failed: %s", detail(commit)), nil
	}
	return &Result{OID: merge}, nil
}

// NUL framing keeps each ref and object name in its own field. Never infer
// successful commit from an absent response, or retry a lost transaction.
func (r Request) Update(g *gitexec.Runner) (*Result, error) {
	if g.Frozen == nil || !r.validMerge() || !oidPattern.MatchString(r.OID) {
		return reject("Missing verified Git context or invalid arguments for merge.update"), nil
	}
	tx := strings.Join([]string{
		"start", "verify refs/heads/" + r.Candidate, r.Head,
		"update refs/heads/" + r.Target, r.OID, r.Old, "prepare", "commit", "",
	}, "\x00")
	result, err := g.RunWith([]byte(tx), nil, "update-ref", "--stdin", "-z")
	if err != nil {
		return nil, err
	}
	if result.Code != 0 {
		// An interrupted process can die after commit. Only an explicit
		// pre-commit refusal is evidence that no ref was changed.
		if result.Code < 0 || strings.Contains(string(result.Stdout), "prepare: ok") || len(result.Stderr) == 0 {
			return nil, fmt.Errorf("indeterminate git update-ref exit %d: %s", result.Code, detail(result))
		}
		return reject("Atomic dual-SHA ref update rejected (external concurrent ref movement detected): %s", detail(result)), nil
	}
	return &Result{Committed: true}, nil
}

func (r Request) Rebase(g *gitexec.Runner) (*Result, error) {
	if g.Frozen == nil || !oidPattern.MatchString(r.Old) || !oidPattern.MatchString(r.Head) {
		return reject("Missing verified Git context or invalid arguments for merge.rebase"), nil
	}
	head, err := g.Run("rev-parse", "--verify", "HEAD")
	if err != nil {
		return nil, err
	}
	if head.Code != 0 || strings.TrimSpace(string(head.Stdout)) != r.Head {
		return reject("候选提交已变化，请刷新后重试变基。"), nil
	}
	result, err := g.RunWith(nil, r.identity(), "-c", "commit.gpgsign=false", "rebase", r.Old)
	if err != nil {
		return nil, err
	}
	if result.Code == 0 {
		return &Result{Rebased: true}, nil
	}
	abort, err := g.Run("rebase", "--abort")
	if err != nil {
		return nil, err
	}
	return &Result{Rebased: false, Aborted: abort.Code == 0, Error: detail(result)}, nil
}
