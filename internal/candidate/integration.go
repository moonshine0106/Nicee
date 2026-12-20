package candidate

import (
	"fmt"
	"slices"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

func validParents(q request) bool {
	if len(q.Parents) < 2 || q.Mission == "" || !oid.MatchString(q.Base) {
		return false
	}
	ids, heads := map[string]bool{}, map[string]bool{}
	for _, p := range q.Parents {
		if p.ID == "" || ids[p.ID] || !oid.MatchString(p.Head) || heads[p.Head] ||
			p.Mission != q.Mission || p.Base != q.Base {
			return false
		}
		ids[p.ID], heads[p.Head] = true, true
	}
	return true
}

func changed(g *gitexec.Runner, a, b string) (bool, error) {
	r, err := g.Run("diff", "--quiet", "--no-ext-diff", "--no-textconv", a, b, "--")
	if err != nil {
		return false, err
	}
	switch r.Code {
	case 0, 1:
		return r.Code == 1, nil
	default:
		return false, fmt.Errorf("cannot verify candidate range %s..%s: %s", a, b, r.Stderr)
	}
}

// Recheck the immutable range even on recovery. A no-op executor may claim a
// delivery only if the worktree was created by a genuine ordered integration.
func verify(g *gitexec.Runner, q request) (bool, error) {
	if !q.HasFiles || !oid.MatchString(q.Start) || q.Head == q.Base {
		return false, nil
	}
	if ok, err := changed(g, q.Base, q.Head); err != nil || !ok || q.Base == q.Start {
		return ok, err
	}
	if q.Start != q.Head {
		return changed(g, q.Start, q.Head)
	}
	if !validParents(q) {
		return false, nil
	}
	for _, p := range q.Parents {
		if p.Head == q.Start {
			return false, nil
		}
		if ok, err := changed(g, p.Head, q.Start); err != nil || !ok {
			return false, err
		}
	}
	cursor := q.Start
	for i := len(q.Parents) - 1; i > 0; i-- {
		h := q.Parents[i].Head
		line, err := run(g, "rev-list", "rev-list", "--parents", "-1", cursor)
		if err != nil {
			return false, err
		}
		parents := strings.Fields(line)
		if len(parents) == 0 || parents[0] != cursor {
			return false, nil
		}
		if len(parents) == 3 && parents[2] == h {
			cursor = parents[1]
			continue
		}
		// Git skips a merge if this input was already included.
		r, err := g.Run("merge-base", "--is-ancestor", h, cursor)
		if err != nil || r.Code != 0 {
			return false, err
		}
	}
	return cursor == q.Parents[0].Head, nil
}

func integrate(g *gitexec.Runner, q request) (row, error) {
	if !validParents(q) {
		return nil, fmt.Errorf("invalid candidate integration parents")
	}
	if err := checkStart(g, q.Branch, q.Parents[0].Head); err != nil {
		return nil, err
	}
	env := map[string]string{
		"GIT_AUTHOR_NAME": "Nice DAG Integrator", "GIT_AUTHOR_EMAIL": "nice@local.nice",
		"GIT_COMMITTER_NAME": "Nice DAG Integrator", "GIT_COMMITTER_EMAIL": "nice@local.nice",
	}
	for _, p := range q.Parents[1:] {
		message := fmt.Sprintf("Integrate candidate %s (%s)", p.ID, p.Head[:12])
		r, err := g.RunWith(nil, env, "-c", "commit.gpgsign=false", "merge", "--no-ff", "-m", message, p.Head)
		if err != nil {
			return nil, err
		}
		if r.Code != 0 {
			conflict, err := g.Run("diff", "--name-only", "--diff-filter=U")
			if err != nil {
				return nil, err
			}
			if _, err = g.Run("merge", "--abort"); err != nil {
				return nil, err
			}
			files := names(gitText(conflict.Stdout))
			slices.Sort(files)
			return row{"ok": false, "conflicted_files": slices.Compact(files),
				"merge_error": substring(strings.TrimSpace(gitText(r.Stderr)), 0, 1000)}, nil
		}
	}
	head, err := run(g, "rev-parse", "rev-parse", "--verify", "HEAD")
	return row{"ok": true, "head": head}, err
}
