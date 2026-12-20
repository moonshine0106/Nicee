// Package consent decides which operation a human answer can unlock.
// It receives a fresh snapshot under the worker's lock, never a cached UI DTO.
// Persistence still uses generation/attempt fences inside the write transaction.
package consent

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

type decision struct {
	Route    string `json:"route,omitempty"`
	Target   string `json:"target,omitempty"`
	Evidence bool   `json:"evidence,omitempty"`
	Code     string `json:"code,omitempty"`
}

func refuse(code string) decision { return decision{Code: code} }

// No "allow by default" for an absent field or a new capability.
func Decide(op string, raw json.RawMessage) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	switch op {
	case "consent.checkpoint":
		var c checkpoint
		if err := dec.Decode(&c); err != nil {
			return nil, err
		}
		return c.route(), nil
	case "consent.reply":
		var r reply
		if err := dec.Decode(&r); err != nil {
			return nil, err
		}
		return r.route(time.Now()), nil
	case "consent.merge":
		var m merge
		if err := dec.Decode(&m); err != nil {
			return nil, err
		}
		return m.route(), nil
	case "consent.protected":
		var p protected
		if err := dec.Decode(&p); err != nil {
			return nil, err
		}
		return p.route(), nil
	}
	return nil, errors.New("unknown consent operation")
}

type reply struct {
	Decision, Status, Kind, ExpectedHash, Hash, Deadline string
	Generation, ExpectedGeneration, ApprovalGeneration   int64
	Native                                               bool
}

func (r reply) route(now time.Time) decision {
	if r.Status != "pending" {
		return refuse("APPROVAL_NOT_ACTIVE")
	}
	if r.Generation < 1 || r.Generation != r.ExpectedGeneration || r.Generation != r.ApprovalGeneration {
		return refuse("STALE_MISSION_GENERATION")
	}
	if r.Deadline != "" {
		end, err := time.Parse(time.RFC3339Nano, r.Deadline)
		if err != nil || !now.Before(end) {
			return refuse("APPROVAL_EXPIRED")
		}
	}
	if r.ExpectedHash != r.Hash || len(r.Hash) != 64 || strings.Trim(r.Hash, "0123456789abcdefABCDEF") != "" {
		return refuse("NATIVE_AUTH_REQUIRED")
	}
	if r.Decision == "deny" {
		return decision{Route: "deny"}
	}
	if r.Decision == "approve" && r.Native {
		switch r.Kind {
		case "command_execution", "file_change", "permissions", "user_input", "model_escalation", "other":
			return decision{Route: "approve"}
		}
	}
	return refuse("NATIVE_AUTH_REQUIRED")
}

type protected struct {
	Approve                                *bool
	Native, Pending, Busy                  bool
	Head, Base, ExpectedHead, ExpectedBase string
}

func (p protected) route() decision {
	if p.Approve == nil || (*p.Approve && !p.Native) {
		return refuse("NATIVE_AUTH_REQUIRED")
	}
	if p.Head == "" || p.Base == "" || p.Head != p.ExpectedHead || p.Base != p.ExpectedBase {
		return refuse("HASH_MISMATCH")
	}
	if !p.Pending {
		return refuse("INVALID_RECOVERY_STATE")
	}
	if p.Busy {
		return refuse("UNRESOLVED_MERGE_AUTHORIZATION")
	}
	if *p.Approve {
		return decision{Route: "approve"}
	}
	return decision{Route: "deny"}
}

type merge struct {
	Expected, Live                  map[string]string
	Native, Manual, Policy, Limited bool
}

func (m merge) route() decision {
	if m.Manual && (!m.Native || m.Policy) {
		return refuse("NATIVE_AUTH_REQUIRED")
	}
	fields := []string{"receipt_id", "binding_snapshot_sha256", "target_base_commit_sha", "candidate_ref",
		"reviewed_candidate_sha", "target_ref", "old_target_sha", "diff_sha256", "gate_receipt_ids_sha256"}
	if len(m.Live) != len(fields) || len(m.Expected) > len(fields) {
		return refuse("MERGE_SNAPSHOT_REQUIRED")
	}
	for _, k := range fields {
		live, ok := m.Live[k]
		expected, confirmed := m.Expected[k]
		if !ok || ((m.Manual || m.Limited || m.Policy) && (!confirmed || strings.TrimSpace(expected) == "")) {
			return refuse("MERGE_SNAPSHOT_REQUIRED")
		}
		if confirmed && expected != live {
			return refuse("MERGE_CONFIRMATION_SNAPSHOT_MISMATCH")
		}
	}
	return decision{Route: "merge"}
}
