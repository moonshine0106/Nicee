package consent

type checkpoint struct {
	Action, Node, Workflow, Pause, Failure, Verdict, CandidateNode string
	Generation, ExpectedGeneration, Attempt, ExpectedAttempt       int64
	GateFailure                                                    bool
	Nodes                                                          map[string]node
}
type node struct {
	Kind, Mode, Review, Rework, Status string
	Children                           []string
}

func (c checkpoint) downstreamWrites() bool {
	pending := []string{c.Node}
	seen := map[string]bool{}
	for len(pending) > 0 {
		current := pending[0]
		pending = pending[1:]
		if seen[current] {
			continue
		}
		seen[current] = true
		n, ok := c.Nodes[current]
		if !ok || n.Mode == "modify_code" {
			return true
		}
		pending = append(pending, n.Children...)
	}
	return false
}

func (c checkpoint) route() decision {
	switch c.Action {
	case "abort", "rework", "continue":
	default:
		return refuse("INVALID_CHECKPOINT_ACTION")
	}
	if c.Generation < 1 || c.Generation != c.ExpectedGeneration {
		return refuse("STALE_MISSION_GENERATION")
	}
	if c.Workflow == "" || c.Workflow == "completed" || c.Workflow == "cancelled" || c.Workflow == "failed" {
		return refuse("WORKFLOW_ALREADY_TERMINAL")
	}
	if c.Pause == "OWNER_TREE_EXIT_UNPROVEN" {
		return refuse(c.Pause)
	}
	current, exists := c.Nodes[c.Node]
	if !exists || current.Kind == "" {
		return refuse("WORKFLOW_NODE_NOT_FOUND")
	}
	if current.Status != "awaiting_human" {
		return refuse("NODE_NOT_AWAITING_HUMAN")
	}
	if c.Attempt < 1 || c.Attempt != c.ExpectedAttempt {
		return refuse("STALE_NODE_ATTEMPT")
	}
	if c.Action == "abort" {
		return decision{Route: "abort"}
	}
	reviewing := current.Kind == "review"
	candidate := reviewing && current.Review == "candidate_diff"
	if c.Action == "rework" {
		if current.Kind == "execute" && (c.Failure == "L2_SELF_HEAL_EXHAUSTED" || c.Failure == "QUALITY_GATE_CODE_FAILURE") {
			return decision{Route: "retry_write"}
		}
		target := current.Rework
		if candidate && target == "" {
			if origin := c.Nodes[c.CandidateNode]; origin.Kind == "execute" && origin.Mode == "modify_code" {
				target = c.CandidateNode
			}
		}
		if !reviewing || target == "" {
			return refuse("REWORK_NOT_CONFIGURED")
		}
		source, ok := c.Nodes[target]
		if !ok || source.Status == "" || target == c.Node {
			return refuse("WORKFLOW_NODE_NOT_FOUND")
		}
		for _, sibling := range source.Children {
			if sibling != c.Node && c.Nodes[sibling].Status != "pending" {
				return refuse("REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH")
			}
		}
		return decision{Route: "rework", Target: target}
	}
	switch c.Failure {
	case "PROVIDER_QUOTA_EXHAUSTED":
		return refuse("QUOTA_RESUME_ACTION_REQUIRED")
	case "REVIEW_REASON_CONFLICT":
		return refuse(c.Failure)
	case "REVIEW_UNVERIFIED":
		if !candidate {
			return refuse(c.Failure)
		}
	}
	if reviewing && current.Review == "plan" && c.Verdict != "approved" && c.Failure != "REVIEW_TIMEOUT" && c.downstreamWrites() {
		return refuse("PLAN_APPROVAL_REQUIRED")
	}
	if (candidate && (c.Failure == "GATES_NOT_CONFIGURED" || c.Failure == "L2_GATE_EVIDENCE_INVALID" || c.Failure == "REVIEW_UNVERIFIED")) ||
		(reviewing && c.Failure == "REVIEW_TIMEOUT") {
		return decision{Route: "retry_review", Evidence: candidate}
	}
	if candidate && c.Verdict != "approved" {
		return refuse("CANDIDATE_REVIEW_NOT_APPROVED")
	}
	evidence := false
	if current.Kind == "execute" {
		evidence = c.GateFailure
		switch c.Failure {
		case "QUALITY_GATE_INFRA_FAILURE", "QUALITY_GATE_CODE_FAILURE", "L2_SELF_HEAL_EXHAUSTED", "AUTO_GATE_ENV_UNSUPPORTED", "AUTO_GATE_NO_TESTS_FOUND":
			evidence = true
		}
	}
	switch c.Failure {
	case "MODEL_IDLE_TIMEOUT", "MODEL_HARD_TIMEOUT", "MODEL_TRANSPORT_INTERRUPTED":
		return decision{Route: "retry_model", Evidence: evidence}
	}
	return decision{Route: "complete", Evidence: evidence}
}
