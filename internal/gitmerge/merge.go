// Package gitmerge runs Git plumbing while the caller holds the repository
// lock. The durable authorization transition separates precompute from update.
package gitmerge

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type request struct {
	Target    string `json:"target_branch"`
	Candidate string `json:"candidate_branch"`
	Old       string `json:"expected_target_sha"`
	Head      string `json:"expected_head_sha"`
	OID       string `json:"merge_commit_sha"`
	Approval  string `json:"approval_id"`
	Receipt   string `json:"receipt_id"`
	Author    string `json:"author_name"`
	Email     string `json:"author_email"`
	Limit     int    `json:"max_commits"`
	Fast      bool   `json:"fail_fast"`
	Managed   bool   `json:"managed"`
	Stage     string `json:"stage"`
}

type reply = map[string]any

func reject(format string, args ...any) reply {
	return reply{"rejected": fmt.Sprintf(format, args...)}
}

var oidPattern = regexp.MustCompile(`^([0-9a-f]{40}|[0-9a-f]{64})$`)

func (r request) valid(op string) bool {
	if !oidPattern.MatchString(r.Old) {
		return false
	}
	if op == "merge.clean" {
		return true
	}
	if op == "merge.replay_trees" || op == "merge.rebase" {
		return oidPattern.MatchString(r.Head)
	}
	if r.Target == "" || strings.ContainsAny(r.Target+r.Candidate+r.Approval+r.Receipt, "\x00\r\n") {
		return false
	}
	switch op {
	case "merge.precompute", "merge.update":
		return r.Candidate != "" && r.Candidate != r.Target && oidPattern.MatchString(r.Head) &&
			(op == "merge.precompute" || oidPattern.MatchString(r.OID))
	case "merge.find":
		return oidPattern.MatchString(r.Head) && r.Limit >= 0
	case "merge.sync":
		return oidPattern.MatchString(r.OID)
	case "merge.probe":
		return r.OID == "" || oidPattern.MatchString(r.OID)
	}
	return false
}

func Handle(g *gitexec.Runner, op string, raw json.RawMessage) (any, error) {
	var r request
	if err := json.Unmarshal(raw, &r); err != nil {
		return nil, err
	}
	if !r.valid(op) {
		return reject("Invalid Git merge arguments for %s", op), nil
	}
	if g.Frozen == nil && (op == "merge.precompute" || op == "merge.update" ||
		op == "merge.rebase" || (op == "merge.sync" && r.Stage != "inspect")) {
		return reject("Missing verified Git context for %s", op), nil
	}
	switch op {
	case "merge.precompute":
		return r.precompute(g)
	case "merge.update":
		return r.update(g)
	case "merge.find":
		return r.find(g)
	case "merge.probe":
		return r.probe(g)
	case "merge.clean":
		reasons, err := clean(g, r.Old, r.Fast)
		return reply{"reasons": reasons}, err
	case "merge.sync":
		return r.sync(g)
	case "merge.replay_trees":
		result, err := g.Run("rev-list", r.Old+".."+r.Head)
		if err != nil {
			return nil, err
		}
		if result.Code != 0 {
			return reject("git rev-list failed: %s", detail(result)), nil
		}
		trees := strings.Fields(string(result.Stdout))
		if len(trees) == 0 {
			trees = []string{r.Head}
		}
		return reply{"trees": trees}, nil
	case "merge.rebase":
		return r.rebase(g)
	}
	return nil, fmt.Errorf("unknown operation %q", op)
}

func detail(res gitexec.Result) string {
	s := strings.TrimSpace(string(res.Stderr))
	if s == "" {
		s = strings.TrimSpace(string(res.Stdout))
	}
	return s
}

func (r request) identity() map[string]string {
	return map[string]string{
		"GIT_AUTHOR_NAME": r.Author, "GIT_AUTHOR_EMAIL": r.Email,
		"GIT_COMMITTER_NAME": r.Author, "GIT_COMMITTER_EMAIL": r.Email,
	}
}

func (r request) precompute(g *gitexec.Runner) (reply, error) {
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
	return reply{"oid": merge}, nil
}

// NUL framing keeps each ref and object name in its own field. Never infer
// successful commit from an absent response, or retry a lost transaction.
func (r request) update(g *gitexec.Runner) (reply, error) {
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
	return reply{"committed": true}, nil
}

func (r request) find(g *gitexec.Runner) (reply, error) {
	missing := reply{"oid": nil}
	if r.Approval == "" {
		return missing, nil
	}
	list, err := g.Run("rev-list", "--parents", fmt.Sprintf("-n%d", r.Limit), "refs/heads/"+r.Target)
	if err != nil || list.Code != 0 {
		return missing, err
	}
	for _, line := range strings.Split(string(list.Stdout), "\n") {
		parts := strings.Fields(line)
		if len(parts) != 3 || parts[1] != r.Old || parts[2] != r.Head {
			continue
		}
		msg, err := g.Run("show", "-s", "--format=%B", parts[0])
		if err != nil {
			return nil, err
		}
		if msg.Code == 0 {
			for _, line := range strings.Split(string(msg.Stdout), "\n") {
				if strings.TrimSuffix(line, "\r") == "Nice-Approval-Id: "+r.Approval {
					return reply{"oid": parts[0]}, nil
				}
			}
		}
	}
	return missing, nil
}

func (r request) rebase(g *gitexec.Runner) (reply, error) {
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
		return reply{"rebased": true}, nil
	}
	abort, err := g.Run("rebase", "--abort")
	if err != nil {
		return nil, err
	}
	return reply{"rebased": false, "aborted": abort.Code == 0, "error": detail(result)}, nil
}
