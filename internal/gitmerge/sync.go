package gitmerge

import (
	"fmt"
	"strings"

	"nice.studio/mygo/internal/gitexec"
)

func clean(g *gitexec.Runner, oid string, fast bool) ([]string, error) {
	issues, _, err := inspectCheckout(g, oid, fast)
	return issues, err
}

// diff-files -p compares content even when Windows stat cache timestamps
// changed. An untracked path must be compared literally, including whitespace.
func inspectCheckout(g *gitexec.Runner, oid string, fast bool) ([]string, *gitexec.Runner, error) {
	reasons := []string{}
	index, err := g.Run("diff-index", "--cached", "--name-only", oid, "--")
	if err != nil {
		return nil, nil, err
	}
	if index.Code != 0 || len(index.Stdout) > 0 {
		reasons = append(reasons, fmt.Sprintf("staged/index state differs from `%.12s` (%.200s)", oid, detail(index)))
		if fast {
			return reasons, g, nil
		}
	}
	files, err := g.Run("diff-files", "-p", "--no-color")
	if err != nil {
		return nil, nil, err
	}
	if (files.Code != 0 || len(files.Stdout) > 0) && g.RetryCRLF() {
		// Use the same conversion for read-tree if this check succeeds.
		// An LF-only read-tree can reject a clean CRLF checkout as stale.
		g = g.At(g.Dir)
		g.Extra = append(append([]string{}, g.Extra...), "-c", "core.autocrlf=true")
		files, err = g.Run("diff-files", "-p", "--no-color")
		if err != nil {
			return nil, nil, err
		}
	}
	if files.Code != 0 || len(files.Stdout) > 0 {
		reasons = append(reasons, fmt.Sprintf("working tree has local tracked modifications (%.200s)", detail(files)))
	}
	other, err := g.Run("ls-files", "-z", "--others", "--exclude-standard")
	if err != nil {
		return nil, nil, err
	}
	if other.Code != 0 {
		reasons = append(reasons, fmt.Sprintf("Cannot inspect untracked files in `%s` before post-merge sync: %s", g.Dir, detail(other)))
	} else {
		paths := []string{}
		for _, p := range strings.Split(string(other.Stdout), "\x00") {
			if p != "" && p != ".nice" && !strings.HasPrefix(p, ".nice/") {
				paths = append(paths, p)
				if len(paths) == 5 {
					break
				}
			}
		}
		if len(paths) > 0 {
			reasons = append(reasons, "untracked files present ("+strings.Join(paths, ", ")+")")
		}
	}
	return reasons, g, nil
}

func (r Request) live(g *gitexec.Runner) (string, error) {
	result, err := g.Run("rev-parse", "--verify", "refs/heads/"+r.Target)
	if err != nil {
		return "", err
	}
	sha := strings.TrimSpace(string(result.Stdout))
	if result.Code != 0 || !oidPattern.MatchString(sha) {
		return "", fmt.Errorf("cannot resolve target branch %q: %s", r.Target, detail(result))
	}
	return sha, nil
}

func (r Request) onTarget(g *gitexec.Runner) (bool, error) {
	br, err := g.Run("symbolic-ref", "--quiet", "HEAD")
	if err != nil {
		return false, err
	}
	if br.Code != 0 && br.Code != 1 {
		return false, fmt.Errorf("cannot inspect checkout: %s", detail(br))
	}
	return br.Code == 0 && strings.TrimSpace(string(br.Stdout)) == "refs/heads/"+r.Target, nil
}

func (r Request) Sync(g *gitexec.Runner) (*Result, error) {
	if g.Frozen == nil || !r.validTarget() || !oidPattern.MatchString(r.OID) {
		return reject("Missing verified Git context or invalid arguments for merge.sync"), nil
	}
	live, err := r.live(g)
	if err != nil {
		return nil, err
	}
	if live != r.OID {
		return &Result{Status: "skipped_target_advanced"}, nil
	}
	checked, err := r.onTarget(g)
	if err != nil {
		return nil, err
	}
	if !checked {
		return &Result{Status: "synced", Changed: false}, nil
	}
	issues, err := clean(g, r.OID, true)
	if err != nil {
		return nil, err
	}
	if len(issues) == 0 {
		return &Result{Status: "synced", Changed: false}, nil
	}
	issues, g, err = inspectCheckout(g, r.Old, false)
	if err != nil {
		return nil, err
	}
	if len(issues) > 0 {
		return &Result{Status: "needs_human_sync"}, nil
	}
	checked, err = r.onTarget(g)
	if err != nil {
		return nil, err
	}
	if !checked {
		return reject("Checkout changed before working-tree sync; refusing stale `read-tree`."), nil
	}
	live, err = r.live(g)
	if err != nil {
		return nil, err
	}
	if live != r.OID {
		return r.stale(live), nil
	}
	read, err := g.Run("read-tree", "-m", "-u", r.Old, r.OID)
	if err != nil {
		return nil, err
	}
	if read.Code != 0 {
		return reject("Ref `%s` updated to `%.12s`, but `git read-tree -m -u` failed: %s", r.Target, r.OID, detail(read)), nil
	}
	return r.finish(g)
}

func (r Request) stale(live string) *Result {
	return reject("Target branch `%s` moved right before working-tree sync (expected=%.12s, current=%.12s); refusing stale `read-tree`.", r.Target, r.OID, live)
}

func (r Request) finish(g *gitexec.Runner) (*Result, error) {
	live, err := r.live(g)
	if err != nil {
		return nil, err
	}
	checked, err := r.onTarget(g)
	if err != nil {
		return nil, err
	}
	if !checked {
		return reject("Checkout changed during working-tree sync; manual recovery required."), nil
	}
	if live != r.OID {
		// A split-phase hook can change the checkout. Verify it still
		// mirrors the just-applied tree before attempting a rollback.
		issues, checkout, err := inspectCheckout(g, r.OID, false)
		if err != nil {
			return nil, err
		}
		if len(issues) > 0 {
			return reject("Target branch `%s` moved during working-tree sync, and rollback to `%.12s` FAILED (%s); manual recovery required.", r.Target, r.Old, strings.Join(issues, "; ")), nil
		}
		reverse, err := checkout.Run("read-tree", "-m", "-u", r.OID, r.Old)
		if err != nil {
			return nil, err
		}
		issues, err = clean(checkout, r.Old, false)
		if err != nil {
			return nil, err
		}
		prefix := fmt.Sprintf("Target branch `%s` moved during working-tree sync (expected=%.12s, current=%.12s)", r.Target, r.OID, live)
		if reverse.Code == 0 && len(issues) == 0 {
			return reject("%s; rolled back stale sync to `%.12s`.", prefix, r.Old), nil
		}
		if reverse.Code != 0 {
			issues = append(issues, fmt.Sprintf("`git read-tree` rollback exited %d: %s", reverse.Code, detail(reverse)))
		}
		return reject("%s, and rollback to `%.12s` FAILED (%s); manual recovery required.", prefix, r.Old, strings.Join(issues, "; ")), nil
	}
	issues, err := clean(g, r.OID, false)
	if err != nil {
		return nil, err
	}
	if len(issues) > 0 {
		return reject("Post-merge working tree sync for `%.12s` left residual index/worktree differences (%s).", r.OID, strings.Join(issues, "; ")), nil
	}
	return &Result{Status: "synced", Changed: true}, nil
}
