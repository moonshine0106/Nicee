// Package approvaldb owns the approval state machine on the private nice-store connection.
package approvaldb

import (
	"encoding/json"
	"errors"
	"reflect"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

type Request struct {
	ID, Mission, Summary, Now      string
	Generation                     int64
	Actor, Reason, Policy, Version string
	Approved                       bool
}

type Decision struct {
	request Request
	policy  map[string]any
}

func Create(db *storedb.DB, record storedb.Named) error {
	_, err := db.Execute(`INSERT INTO approvals (
            id, task_id, run_id, approval_type, risk_level, summary, request_json, status, decided_by, comment,
            mission_id, mission_generation, operation_summary_sha256, deadline_at, dispatch_state, revoked_reason,
            created_at, decided_at) VALUES (
            :id,:task_id,:run_id,:approval_type,:risk_level,:summary,:request_json,:status,:decided_by,:comment,
            :mission_id,:mission_generation,:operation_summary_sha256,:deadline_at,:dispatch_state,:revoked_reason,
            :created_at,:decided_at)`, record)
	return err
}

func (r Request) Close(db *storedb.DB, status string) error {
	guard := "timeout_guard"
	if status == "cancelled" {
		guard = "cancellation_guard"
	} else if status != "timeout" {
		return errors.New("invalid unanswered approval status")
	}
	_, err := db.Execute(`UPDATE approvals SET status=?,dispatch_state='denied',decided_by=?,comment=?,decided_at=?
          WHERE id=? AND mission_id=? AND mission_generation=? AND operation_summary_sha256=?
          AND status='pending' AND dispatch_state='pending' AND revoked_reason IS NULL
          AND EXISTS (SELECT 1 FROM missions m WHERE m.mission_id=approvals.mission_id
             AND m.owner_generation=approvals.mission_generation)`,
		status, guard, r.Reason, r.Now, r.ID, r.Mission, r.Generation, r.Summary)
	return err
}

const liveMission = ` AND revoked_reason IS NULL
    AND operation_summary_sha256=:summary
    AND (deadline_at IS NULL OR deadline_at>=:now)
    AND EXISTS (SELECT 1 FROM missions m WHERE m.mission_id=approvals.mission_id
        AND m.owner_generation=approvals.mission_generation AND m.status NOT IN ('cancelled','failed','completed'))`

func (r Request) scope() storedb.Named {
	return storedb.Named{"id": r.ID, "mission": r.Mission, "gen": r.Generation, "now": r.Now, "summary": r.Summary}
}

// Decide and Dispatch run in the caller's write transaction. Only the exact
// decision produced here may reuse its validated policy contents.
func (r Request) Decide(db *storedb.DB) (*Decision, error) {
	if !db.InTransaction() || r.Now == "" || r.ID == "" || r.Mission == "" || r.Generation < 1 || r.Summary == "" {
		return nil, errors.New("approval requires a transaction, identity, summary and clock")
	}
	d := &Decision{request: r}
	args := r.scope()
	args["actor"], args["reason"] = r.Actor, r.Reason
	args["status"], args["state"] = "denied", "denied"
	binding := ""
	if r.Approved {
		args["status"], args["state"] = "approved", "approved_decided"
		if r.Policy != "" || r.Version != "" || strings.HasPrefix(r.Actor, "project_policy:") {
			fields, err := r.livePolicy(db)
			if err != nil || fields == nil || !r.verifyPolicy(fields) {
				return nil, err
			}
			d.policy = fields
			binding = `,request_json=json_set(request_json,'$._dispatch_policy_id',:policy,'$._dispatch_policy_version',:version)`
			args["policy"], args["version"] = r.Policy, r.Version
		}
	}
	res, err := db.Execute(`UPDATE approvals SET status=:status,decided_by=:actor,comment=:reason,
      dispatch_state=:state,decided_at=:now`+binding+` WHERE id=:id AND mission_id=:mission
      AND mission_generation=:gen AND status='pending'`+liveMission, args)
	if err != nil || res.RowCount != 1 {
		return nil, err
	}
	return d, nil
}

func (r Request) revoke(db *storedb.DB, reason string) (bool, error) {
	_, err := db.Execute(`UPDATE approvals SET status='cancelled',dispatch_state='revoked',revoked_reason=?
 WHERE id=? AND mission_id=? AND mission_generation=? AND dispatch_state='approved_decided'`,
		reason, r.ID, r.Mission, r.Generation)
	return false, err
}

func (d *Decision) Dispatch(db *storedb.DB, at string) (bool, error) {
	if d == nil || !db.InTransaction() || at == "" || !d.request.Approved {
		return false, errors.New("dispatch requires an approved transaction and clock")
	}
	r := d.request
	r.Now = at
	decision, err := db.Execute(`SELECT request_json,decided_by FROM approvals WHERE id=? AND mission_id=?
        AND mission_generation=? AND dispatch_state='approved_decided'`, r.ID, r.Mission, r.Generation)
	if err != nil || len(decision.Rows) == 0 {
		return false, err
	}
	raw, _ := decision.Rows[0][0].(string)
	actor, _ := decision.Rows[0][1].(string)
	var payload map[string]any
	if err = json.Unmarshal([]byte(raw), &payload); err != nil || payload == nil {
		return false, errors.New("invalid approval payload")
	}
	id, version := payload["_dispatch_policy_id"], payload["_dispatch_policy_version"]
	if d.policy != nil || id != nil || version != nil || strings.HasPrefix(actor, "project_policy:") {
		live, err := r.livePolicy(db)
		if err != nil {
			return false, err
		}
		if live == nil || id != r.Policy || version != r.Version || actor != r.Actor || !reflect.DeepEqual(live, d.policy) {
			return r.revoke(db, "POLICY_INVALIDATED_BEFORE_DISPATCH")
		}
	}
	res, err := db.Execute(`UPDATE approvals SET dispatch_state='reply_dispatched' WHERE id=:id
      AND mission_id=:mission AND mission_generation=:gen AND dispatch_state='approved_decided'`+liveMission, r.scope())
	if err == nil && res.RowCount != 1 {
		return r.revoke(db, "APPROVAL_INVALIDATED_BEFORE_DISPATCH")
	}
	return res.RowCount == 1, err
}
