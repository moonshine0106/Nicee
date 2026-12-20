package approvaldb

import (
	"encoding/json"
	"errors"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

func (r request) merge(db *storedb.DB, op string) (any, error) {
	switch op {
	case "approval.merge_create":
		return db.Execute(`INSERT INTO workflow_merge_authorizations (
            approval_id,mission_id,candidate_id,owner_generation,receipt_id,
            binding_snapshot_sha256,target_base_commit_sha,candidate_ref,
            reviewed_candidate_sha,target_ref,old_target_sha,diff_sha256,
            gate_receipt_ids_sha256,expected_merge_commit_oid,status,
            cas_failed_explicitly,worktree_sync_status,merged_commit_sha,
            revoked_reason,policy_id,policy_version_sha256,created_at,updated_at
        ) VALUES (
            :approval_id,:mission_id,:candidate_id,:owner_generation,:receipt_id,
            :binding_snapshot_sha256,:target_base_commit_sha,:candidate_ref,
            :reviewed_candidate_sha,:target_ref,:old_target_sha,:diff_sha256,
            :gate_receipt_ids_sha256,:expected_merge_commit_oid,:status,
            :cas_failed_explicitly,:worktree_sync_status,:merged_commit_sha,
            :revoked_reason,:policy_id,:policy_version_sha256,:created_at,:updated_at)`, r.Record)
	case "approval.merge_get":
		return db.Execute("SELECT * FROM workflow_merge_authorizations WHERE approval_id=?", r.ID)
	case "approval.merge_list":
		if r.Candidate != nil {
			return db.Execute(`SELECT * FROM workflow_merge_authorizations WHERE mission_id=?
                AND candidate_id=? ORDER BY created_at ASC`, r.Mission, *r.Candidate)
		}
		return db.Execute("SELECT * FROM workflow_merge_authorizations WHERE mission_id=? ORDER BY created_at ASC", r.Mission)
	case "approval.merge_revoke":
		return db.Execute(`UPDATE workflow_merge_authorizations SET status='revoked',revoked_reason=?,updated_at=?
            WHERE candidate_id=? AND status='authorized'`, r.Reason, r.Now, optional(r.Candidate))
	case "approval.merge_transition":
		if !db.InTransaction() || r.Now == "" {
			return nil, errors.New("merge transition requires a transaction and clock")
		}
		return r.transition(db)
	default:
		return nil, errors.New("unknown merge operation")
	}
}

// A policy-bound transition into Git requires both the caller's live review
// check and the database guards. A manual call cannot strip that binding.
func (r request) transition(db *storedb.DB) (int64, error) {
	entersGit := r.Record["status"] == "executing_git"
	if len(r.Record) == 0 || (r.Statuses != nil && len(r.Statuses) == 0) {
		return 0, nil
	}
	sets := []string{"updated_at=?"}
	args := []any{r.Now}
	for key, v := range r.Record {
		switch key {
		case "status", "expected_merge_commit_oid", "cas_failed_explicitly", "worktree_sync_status", "merged_commit_sha", "revoked_reason":
			sets = append(sets, key+"=?")
			args = append(args, v)
		default:
			return 0, errors.New("unknown authorization field")
		}
	}
	guard := "approval_id=?"
	args = append(args, r.ID)
	if r.Statuses != nil {
		guard += " AND status IN (?" + strings.Repeat(",?", len(r.Statuses)-1) + ")"
		for _, status := range r.Statuses {
			args = append(args, status)
		}
	}
	if r.bound() {
		if entersGit && !r.EvidenceChecked {
			return 0, nil
		}
		if ok, err := r.validMergePolicy(db, entersGit); err != nil || !ok {
			return 0, err
		}
		guard += " AND policy_id=? AND policy_version_sha256=?"
		args = append(args, *r.Policy, *r.Version)
		if entersGit {
			guard += " AND status='authorized'"
		}
	} else if entersGit {
		guard += " AND COALESCE(policy_id,'')='' AND COALESCE(policy_version_sha256,'')=''"
	}
	res, err := db.Execute("UPDATE workflow_merge_authorizations SET "+strings.Join(sets, ",")+" WHERE "+guard, args...)
	return res.RowCount, err
}

func (r request) validMergePolicy(db *storedb.DB, entersGit bool) (bool, error) {
	if r.Policy == nil || *r.Policy == "" || r.Version == nil || *r.Version == "" {
		return false, nil
	}
	res, err := db.Execute(`SELECT w.snapshot_json,m.repo_common_dir,p.*
        FROM workflow_merge_authorizations a
        JOIN missions m ON a.mission_id=m.mission_id AND a.owner_generation=m.owner_generation
        JOIN workflow_runs w ON w.mission_id=m.mission_id
        JOIN project_policies p ON p.policy_id=a.policy_id AND p.policy_version_sha256=a.policy_version_sha256
        WHERE a.approval_id=:id AND a.policy_id=:policy AND a.policy_version_sha256=:version
          AND (:gen IS NULL OR m.owner_generation=:gen)
          AND m.status NOT IN ('cancelled','failed') AND p.target_branch=m.target_branch
          AND (:enter=0 OR w.status NOT IN ('cancelled','failed','completed'))
          AND p.signed_by_human=1 AND p.allow_network=0 AND p.auto_merge_local=1
          AND (p.revoked_at IS NULL OR trim(p.revoked_at)='')
          AND p.frozen_gate_commands_sha256=w.gate_commands_sha256`,
		storedb.Named{"id": r.ID, "policy": *r.Policy, "version": *r.Version, "gen": optional(r.Generation), "enter": entersGit})
	if err != nil || len(res.Rows) != 1 {
		return false, err
	}
	var snapshot map[string]any
	raw, _ := res.Rows[0][0].(string)
	if err = json.Unmarshal([]byte(raw), &snapshot); err != nil {
		return false, err
	}
	return snapshot["project_policy_id"] == *r.Policy &&
		snapshot["project_policy_version_sha256"] == *r.Version &&
		snapshot["project_policy_auto_merge_local"] == true && r.verifyPolicy(res), nil
}
