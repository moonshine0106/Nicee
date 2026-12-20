package consent

import (
	"strings"
	"testing"
	"time"
)

func TestReply(t *testing.T) {
	now := time.Unix(200, 0).UTC()
	h := strings.Repeat("c", 64)
	r := Reply{"approve", "pending", "file_change", h, h, now.Add(time.Second).Format(time.RFC3339Nano), 2, 2, 2, true}
	if r.Route(now).Route != "approve" {
		t.Fatal("matching request rejected")
	}
	for name, mutate := range map[string]func(*Reply){
		"changed":       func(r *Reply) { r.ExpectedHash = strings.Repeat("e", 64) },
		"generation":    func(r *Reply) { r.ApprovalGeneration-- },
		"stale":         func(r *Reply) { r.ExpectedGeneration-- },
		"expired":       func(r *Reply) { r.Deadline = now.Format(time.RFC3339Nano) },
		"invalid date":  func(r *Reply) { r.Deadline = "tomorrow" },
		"replay":        func(r *Reply) { r.Status = "approved" },
		"wrong channel": func(r *Reply) { r.Kind = "merge" },
		"new kind":      func(r *Reply) { r.Kind = "unknown" },
		"absent":        func(r *Reply) { r.Native = false },
	} {
		stale := r
		mutate(&stale)
		if stale.Route(now).Code == "" {
			t.Errorf("approved %s", name)
		}
	}
	r.Decision, r.Native = "deny", false
	if r.Route(now).Route != "deny" {
		t.Fatal("cannot deny without dialog")
	}
}

func TestCheckpoint(t *testing.T) {
	c := Checkpoint{Action: "continue", Node: "n", Workflow: "paused_for_human", Generation: 2, ExpectedGeneration: 2,
		Attempt: 1, ExpectedAttempt: 1, Nodes: map[string]Node{
			"n":       {Kind: "review", Review: "plan", Status: "awaiting_human", Children: []string{"middle"}},
			"middle":  {Kind: "plan", Children: []string{"write"}},
			"write":   {Kind: "execute", Mode: "modify_code", Status: "completed", Children: []string{"n", "sibling"}},
			"sibling": {Status: "pending"},
		}}
	if c.Route().Code != "PLAN_APPROVAL_REQUIRED" {
		t.Fatal("unapproved plan bypassed")
	}
	c.Failure = "REVIEW_TIMEOUT"
	if got := c.Route(); got.Route != "retry_review" || got.Evidence {
		t.Fatal(got)
	}
	c.Nodes["n"] = Node{Kind: "review", Review: "candidate_diff", Status: "awaiting_human"}
	if got := c.Route(); got.Route != "retry_review" || !got.Evidence {
		t.Fatal(got)
	}
	c.Failure = ""
	if c.Route().Code != "CANDIDATE_REVIEW_NOT_APPROVED" {
		t.Fatal("candidate bypassed review")
	}
	c.Action, c.CandidateNode = "rework", "write"
	if got := c.Route(); got.Route != "rework" || got.Target != "write" {
		t.Fatal(got)
	}
	c.Nodes["sibling"] = Node{Status: "running"}
	if c.Route().Code != "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH" {
		t.Fatal("branch lost")
	}
	c.Action = "abort"
	c.Attempt++
	if c.Route().Code != "STALE_NODE_ATTEMPT" {
		t.Fatal("stale cancellation")
	}
	c.ExpectedAttempt++
	if c.Route().Route != "abort" {
		t.Fatal("abort rejected")
	}
	c.Nodes["n"] = Node{Kind: "execute", Status: "awaiting_human"}
	c.Action = "continue"
	c.Failure = "PROVIDER_QUOTA_EXHAUSTED"
	if c.Route().Code != "QUOTA_RESUME_ACTION_REQUIRED" {
		t.Fatal("quota bypass")
	}
	c.Failure = "QUALITY_GATE_CODE_FAILURE"
	if !c.Route().Evidence {
		t.Fatal("gate bypass")
	}
	c.Failure = "MODEL_TRANSPORT_INTERRUPTED"
	if c.Route().Route != "retry_model" {
		t.Fatal("model bypass")
	}
}

func TestMergeEvidence(t *testing.T) {
	m := Merge{Manual: true, Native: true, Expected: map[string]string{}, Live: map[string]string{}}
	for _, k := range strings.Fields("receipt_id binding_snapshot_sha256 target_base_commit_sha candidate_ref reviewed_candidate_sha target_ref old_target_sha diff_sha256 gate_receipt_ids_sha256") {
		m.Expected[k], m.Live[k] = k, k
	}
	if m.Route().Route != "merge" {
		t.Fatal(m.Route())
	}
	for k := range m.Live {
		m.Expected[k] = "moved"
		if m.Route().Code != "MERGE_CONFIRMATION_SNAPSHOT_MISMATCH" {
			t.Fatal(k)
		}
		delete(m.Expected, k)
		if m.Route().Code != "MERGE_SNAPSHOT_REQUIRED" {
			t.Fatal(k)
		}
		m.Expected[k] = k
	}
	m.Policy = true
	if m.Route().Code != "NATIVE_AUTH_REQUIRED" {
		t.Fatal("policy cannot replace consent")
	}
}

func TestMalformedConsent(t *testing.T) {
	if (Protected{Native: true, Pending: true, Head: "h", Base: "b", ExpectedHead: "h", ExpectedBase: "b"}).Route().Code != "NATIVE_AUTH_REQUIRED" {
		t.Fatal("missing approval accepted")
	}
}

func TestReworkSubgraph(t *testing.T) {
	nodes := map[string]Node{
		"start":  {Status: "completed", Children: []string{"a", "b"}},
		"a":      {Status: "completed", Children: []string{"review"}},
		"b":      {Status: "completed", Children: []string{"review"}},
		"review": {Status: "awaiting_human", Children: []string{"later"}},
		"later":  {Status: "pending"},
	}
	can := func() bool {
		return CanRework("start", "review", func(id string) (string, []string) { n := nodes[id]; return n.Status, n.Children })
	}
	if !can() {
		t.Fatal("converging paths blocked")
	}
	for name, bad := range map[string]Node{
		"a":     {Status: "running", Children: []string{"review"}},
		"b":     {Status: "completed", Children: []string{"start"}},
		"later": {Status: "completed"},
		"start": {Status: "completed"},
	} {
		old := nodes[name]
		nodes[name] = bad
		if can() {
			t.Errorf("unsafe rework accepted at %s", name)
		}
		nodes[name] = old
	}
}
