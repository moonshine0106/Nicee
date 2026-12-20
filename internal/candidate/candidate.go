// Package candidate owns candidate Git operations. The caller holds the locks,
// freezes the Git context for writes, and persists only accepted candidates.
package candidate

import (
	"fmt"
	"regexp"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type Commit struct {
	Branch, Start, Message, Name, Email string
}

var oid = regexp.MustCompile("^[0-9a-f]{40}([0-9a-f]{24})?$")

func run(g *gitexec.Runner, label string, args ...string) (string, error) {
	r, err := g.Run(args...)
	if err != nil {
		return "", err
	}
	if r.Code != 0 {
		return "", fmt.Errorf("git %s failed in %s: %s", label, g.Dir, strings.TrimSpace(string(r.Stderr)))
	}
	return strings.TrimSpace(string(r.Stdout)), nil
}

func checkStart(g *gitexec.Runner, branch, start string) error {
	if g.Frozen == nil {
		return fmt.Errorf("candidate write requires a frozen Git context")
	}
	if !oid.MatchString(start) || branch == "" || branch == "main" || branch == "master" {
		return fmt.Errorf("invalid candidate worktree identity")
	}
	ref, err := run(g, "symbolic-ref", "symbolic-ref", "--quiet", "HEAD")
	if err != nil {
		return err
	}
	head, err := run(g, "rev-parse", "rev-parse", "--verify", "HEAD")
	if err != nil {
		return err
	}
	if ref != "refs/heads/"+branch || head != start {
		return fmt.Errorf("candidate worktree branch or HEAD changed before write")
	}
	return nil
}

func (q Commit) Write(g *gitexec.Runner) (string, error) {
	if err := checkStart(g, q.Branch, q.Start); err != nil {
		return "", err
	}
	if _, err := run(g, "add -A", "add", "-A"); err != nil {
		return "", err
	}
	if _, err := run(g, "commit", "-c", "user.name="+q.Name, "-c", "user.email="+q.Email,
		"-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", q.Message); err != nil {
		return "", err
	}
	line, err := run(g, "rev-list", "rev-list", "--parents", "-1", "HEAD")
	if err != nil {
		return "", err
	}
	ids := strings.Fields(line)
	if len(ids) != 2 || ids[1] != q.Start {
		return "", fmt.Errorf("unexpected candidate commit ancestry")
	}
	return ids[0], nil
}
