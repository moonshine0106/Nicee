// Package candidate owns candidate Git operations. The caller holds the locks,
// freezes the Git context for writes, and persists only accepted candidates.
package candidate

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

type row = map[string]any

type parent struct {
	ID      string `json:"candidate_id"`
	Mission string `json:"mission_id"`
	Base    string `json:"base"`
	Head    string `json:"head"`
}

type request struct {
	Base     string   `json:"base"`
	Head     string   `json:"head"`
	Start    string   `json:"start"`
	Mission  string   `json:"mission_id"`
	Parents  []parent `json:"parents"`
	HasFiles bool     `json:"has_files"`
	Message  string   `json:"message"`
	Name     string   `json:"author_name"`
	Email    string   `json:"author_email"`
	Branch   string   `json:"branch"`
	Offset   int      `json:"offset"`
	Limit    int      `json:"limit"`
}

var oid = regexp.MustCompile("^[0-9a-f]{40}([0-9a-f]{24})?$")

func Handle(g *gitexec.Runner, op string, raw json.RawMessage) (any, error) {
	var q request
	if err := json.Unmarshal(raw, &q); err != nil {
		return nil, err
	}
	switch op {
	case "candidate.commit":
		return commit(g, q)
	case "candidate.integrate":
		return integrate(g, q)
	case "candidate.versions":
		return versions(g, q)
	}
	if !oid.MatchString(q.Base) || !oid.MatchString(q.Head) {
		return nil, fmt.Errorf("candidate range requires full commit IDs")
	}
	switch op {
	case "candidate.changes":
		changes, err := listChanges(g, q.Base, q.Head)
		return row{"changes": changes}, err
	case "candidate.diff", "candidate.page":
		return diff(g, q, op == "candidate.page")
	case "candidate.verify":
		ok, err := verify(g, q)
		return row{"accepted": ok}, err
	default:
		return nil, fmt.Errorf("unknown candidate operation %q", op)
	}
}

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

func commit(g *gitexec.Runner, q request) (row, error) {
	if err := checkStart(g, q.Branch, q.Start); err != nil {
		return nil, err
	}
	if _, err := run(g, "add -A", "add", "-A"); err != nil {
		return nil, err
	}
	if _, err := run(g, "commit", "-c", "user.name="+q.Name, "-c", "user.email="+q.Email,
		"-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", q.Message); err != nil {
		return nil, err
	}
	line, err := run(g, "rev-list", "rev-list", "--parents", "-1", "HEAD")
	if err != nil {
		return nil, err
	}
	ids := strings.Fields(line)
	if len(ids) != 2 || ids[1] != q.Start {
		return nil, fmt.Errorf("unexpected candidate commit ancestry")
	}
	return row{"head": ids[0]}, nil
}
