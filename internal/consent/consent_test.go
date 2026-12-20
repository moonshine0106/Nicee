package consent

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestReply(t *testing.T) {
	now := time.Unix(200, 0).UTC()
	h := strings.Repeat("c", 64)
	r := reply{"approve", "pending", "file_change", h, h, now.Add(time.Second).Format(time.RFC3339Nano), 2, 2, 2, true}
	if r.route(now).Route != "approve" {
		t.Fatal("matching request rejected")
	}
	for name, mutate := range map[string]func(*reply){
		"changed":       func(r *reply) { r.ExpectedHash = strings.Repeat("e", 64) },
		"generation":    func(r *reply) { r.ApprovalGeneration-- },
		"stale":         func(r *reply) { r.ExpectedGeneration-- },
		"expired":       func(r *reply) { r.Deadline = now.Format(time.RFC3339Nano) },
		"invalid date":  func(r *reply) { r.Deadline = "tomorrow" },
		"replay":        func(r *reply) { r.Status = "approved" },
		"wrong channel": func(r *reply) { r.Kind = "merge" },
		"new kind":      func(r *reply) { r.Kind = "unknown" },
		"absent":        func(r *reply) { r.Native = false },
	} {
		stale := r
		mutate(&stale)
		if stale.route(now).Code == "" {
			t.Errorf("approved %s", name)
		}
	}
	r.Decision, r.Native = "deny", false
	if r.route(now).Route != "deny" {
		t.Fatal("cannot deny without dialog")
	}
}

func TestCheckpoint(t *testing.T) {
	c := checkpoint{Action: "continue", Node: "n", Workflow: "paused_for_human", Generation: 2, ExpectedGeneration: 2,
		Attempt: 1, ExpectedAttempt: 1, Nodes: map[string]node{
			"n":       {Kind: "review", Review: "plan", Status: "awaiting_human", Children: []string{"middle"}},
			"middle":  {Kind: "plan", Children: []string{"write"}},
			"write":   {Kind: "execute", Mode: "modify_code", Status: "completed", Children: []string{"n", "sibling"}},
			"sibling": {Status: "pending"},
		}}
	if c.route().Code != "PLAN_APPROVAL_REQUIRED" {
		t.Fatal("unapproved plan bypassed")
	}
	c.Failure = "REVIEW_TIMEOUT"
	if got := c.route(); got.Route != "retry_review" || got.Evidence {
		t.Fatal(got)
	}
	c.Nodes["n"] = node{Kind: "review", Review: "candidate_diff", Status: "awaiting_human"}
	if got := c.route(); got.Route != "retry_review" || !got.Evidence {
		t.Fatal(got)
	}
	c.Failure = ""
	if c.route().Code != "CANDIDATE_REVIEW_NOT_APPROVED" {
		t.Fatal("candidate bypassed review")
	}
	c.Action, c.CandidateNode = "rework", "write"
	if got := c.route(); got.Route != "rework" || got.Target != "write" {
		t.Fatal(got)
	}
	c.Nodes["sibling"] = node{Status: "running"}
	if c.route().Code != "REVIEW_REWORK_BLOCKED_BY_PARALLEL_BRANCH" {
		t.Fatal("branch lost")
	}
	c.Action = "abort"
	c.Attempt++
	if c.route().Code != "STALE_NODE_ATTEMPT" {
		t.Fatal("stale cancellation")
	}
	c.ExpectedAttempt++
	if c.route().Route != "abort" {
		t.Fatal("abort rejected")
	}
	c.Nodes["n"] = node{Kind: "execute", Status: "awaiting_human"}
	c.Action = "continue"
	c.Failure = "PROVIDER_QUOTA_EXHAUSTED"
	if c.route().Code != "QUOTA_RESUME_ACTION_REQUIRED" {
		t.Fatal("quota bypass")
	}
	c.Failure = "QUALITY_GATE_CODE_FAILURE"
	if !c.route().Evidence {
		t.Fatal("gate bypass")
	}
	c.Failure = "MODEL_TRANSPORT_INTERRUPTED"
	if c.route().Route != "retry_model" {
		t.Fatal("model bypass")
	}
}

func TestMergeEvidence(t *testing.T) {
	m := merge{Manual: true, Native: true, Expected: map[string]string{}, Live: map[string]string{}}
	for _, k := range strings.Fields("receipt_id binding_snapshot_sha256 target_base_commit_sha candidate_ref reviewed_candidate_sha target_ref old_target_sha diff_sha256 gate_receipt_ids_sha256") {
		m.Expected[k], m.Live[k] = k, k
	}
	if m.route().Route != "merge" {
		t.Fatal(m.route())
	}
	for k := range m.Live {
		m.Expected[k] = "moved"
		if m.route().Code != "MERGE_CONFIRMATION_SNAPSHOT_MISMATCH" {
			t.Fatal(k)
		}
		delete(m.Expected, k)
		if m.route().Code != "MERGE_SNAPSHOT_REQUIRED" {
			t.Fatal(k)
		}
		m.Expected[k] = k
	}
	m.Policy = true
	if m.route().Code != "NATIVE_AUTH_REQUIRED" {
		t.Fatal("policy cannot replace consent")
	}
}

func TestMalformedConsent(t *testing.T) {
	for _, bad := range []string{`{"approve":"false"}`, `{"approved":true}`, `{"approve":null}`, `{}`} {
		out, err := Decide("consent.protected", json.RawMessage(bad))
		if err == nil && out.(decision).Code == "" {
			t.Fatal(bad)
		}
	}
}
