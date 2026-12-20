// Package consent decides which operation a human answer can unlock.
// It receives a fresh snapshot under the worker's lock, never a cached UI DTO.
// Persistence still uses generation/attempt fences inside the write transaction.
package consent

import (
	"strings"
	"time"
)

type Decision struct {
	Route    string
	Target   string
	Evidence bool
	Code     string
}

func refuse(code string) Decision { return Decision{Code: code} }

type Reply struct {
	Decision, Status, Kind, ExpectedHash, Hash, Deadline string
	Generation, ExpectedGeneration, ApprovalGeneration   int64
	Native                                               bool
}

func (r Reply) Route(now time.Time) Decision {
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
		return Decision{Route: "deny"}
	}
	if r.Decision == "approve" && r.Native {
		switch r.Kind {
		case "command_execution", "file_change", "permissions", "user_input", "model_escalation", "other":
			return Decision{Route: "approve"}
		}
	}
	return refuse("NATIVE_AUTH_REQUIRED")
}

type Protected struct {
	Approve                                *bool
	Native, Pending, Busy                  bool
	Head, Base, ExpectedHead, ExpectedBase string
}

func (p Protected) Route() Decision {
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
		return Decision{Route: "approve"}
	}
	return Decision{Route: "deny"}
}

type Merge struct {
	Expected, Live                  map[string]string
	Native, Manual, Policy, Limited bool
}

// MergeEvidenceKeys returns a fresh list. The host and engine independently
// project these fields from their own snapshots before requesting consent.
func MergeEvidenceKeys() []string {
	return []string{"receipt_id", "binding_snapshot_sha256", "target_base_commit_sha", "candidate_ref",
		"reviewed_candidate_sha", "target_ref", "old_target_sha", "diff_sha256", "gate_receipt_ids_sha256"}
}

func (m Merge) Route() Decision {
	if m.Manual && (!m.Native || m.Policy) {
		return refuse("NATIVE_AUTH_REQUIRED")
	}
	fields := MergeEvidenceKeys()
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
	return Decision{Route: "merge"}
}
