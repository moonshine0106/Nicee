package approvaldb

import (
	"errors"
	"strings"
	"time"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/storedb"
)

func (r Request) livePolicy(db *storedb.DB) (map[string]any, error) {
	if r.Policy == "" || r.Version == "" || r.Actor != "project_policy:"+r.Policy {
		return nil, nil
	}
	res, err := db.Execute(`SELECT p.*,m.repo_common_dir FROM project_policies p JOIN missions m
      ON p.target_branch=m.target_branch WHERE m.mission_id=? AND m.owner_generation=?
      AND m.status NOT IN ('cancelled','failed','completed') AND p.policy_id=? AND p.policy_version_sha256=?
      AND p.signed_by_human=1 AND p.allow_network=0 AND (p.revoked_at IS NULL OR trim(p.revoked_at)='')`,
		r.Mission, r.Generation, r.Policy, r.Version)
	if err != nil || len(res.Rows) != 1 {
		return nil, err
	}
	fields := res.Maps()[0]
	expires, _ := fields["expires_at"].(string)
	expiry, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(expires))
	if err != nil {
		return nil, nil
	}
	now, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(r.Now))
	if err != nil || !now.Before(expiry) {
		return nil, nil
	}
	return fields, nil
}

func (r Request) verifyPolicy(fields map[string]any) bool {
	repo, ok := fields["repo_common_dir"].(string)
	if !ok || approval.Digest(repo) != fields["repo_common_dir_sha256"] {
		return false
	}
	raw, _ := fields["frozen_gate_commands_json"].(string)
	sha, _ := fields["frozen_gate_commands_sha256"].(string)
	if !approval.ValidGates(raw, sha) {
		return false
	}
	return approval.PolicyVersion(fields) == r.Version
}

func RevokePolicy(db *storedb.DB, key, reason, at string) error {
	if !db.InTransaction() || at == "" || key == "" {
		return errors.New("revocation requires a transaction, policy id and clock")
	}
	_, err := db.Execute(`UPDATE approvals SET status='cancelled',dispatch_state='revoked',revoked_reason=?
      WHERE dispatch_state='approved_decided' AND (json_extract(request_json,'$._dispatch_policy_id')=? OR decided_by=?)`,
		reason, key, "project_policy:"+key)
	if err != nil {
		return err
	}
	_, err = db.Execute(`UPDATE workflow_merge_authorizations SET status='revoked',revoked_reason=?,updated_at=?
        WHERE policy_id=? AND status='authorized'`, reason, at, key)
	return err
}
