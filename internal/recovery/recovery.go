// Package recovery classifies worktrees after interrupted writes.
package recovery

type Worktree struct {
	Exists      bool
	Clean       bool
	Head        string
	Start       string
	CandidateID string
}

type Probe struct {
	State       string
	Actions     []string
	CandidateID string
}

func (w Worktree) Classify() Probe {
	safe := []string{"retry_clean", "abort"}
	switch {
	case !w.Exists:
		return Probe{"worktree_missing", safe, ""}
	case !w.Clean:
		return Probe{"dirty_uncommitted", []string{"commit_and_continue", "retry_clean", "abort"}, ""}
	case w.Head != "" && w.CandidateID != "":
		return Probe{"already_registered", []string{}, w.CandidateID}
	case w.Head != "" && w.Start != "" && w.Head != w.Start:
		return Probe{"committed_unregistered", []string{"adopt_committed_candidate", "retry_clean", "abort"}, ""}
	default:
		return Probe{"interrupted_clean", safe, ""}
	}
}
