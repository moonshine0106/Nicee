package recovery

import (
	"reflect"
	"testing"
)

func TestWriteSafety(t *testing.T) {
	for _, c := range []struct {
		w       Worktree
		state   string
		actions []string
	}{
		{Worktree{}, "worktree_missing", []string{"retry_clean", "abort"}},
		{Worktree{true, true, "a", "a", ""}, "interrupted_clean", []string{"retry_clean", "abort"}},
		{Worktree{true, false, "b", "a", "candidate"}, "dirty_uncommitted", []string{"commit_and_continue", "retry_clean", "abort"}},
		{Worktree{true, true, "b", "a", ""}, "committed_unregistered", []string{"adopt_committed_candidate", "retry_clean", "abort"}},
		{Worktree{true, true, "b", "a", "candidate"}, "already_registered", []string{}},
	} {
		p := c.w.Classify()
		if p.State != c.state || !reflect.DeepEqual(p.Actions, c.actions) {
			t.Fatalf("%s got %v", c.state, p)
		}
	}
}
