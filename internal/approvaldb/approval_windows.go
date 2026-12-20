// Package approvaldb owns the approval state machine on the private nice-store connection.
package approvaldb

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

type request struct {
	ID              string        `json:"id"`
	Mission         string        `json:"mission_id"`
	Generation      *int64        `json:"generation"`
	Summary         *string       `json:"summary_sha256"`
	Policy          *string       `json:"policy_id"`
	Version         *string       `json:"policy_version"`
	Now             string        `json:"now"`
	Status          string        `json:"status"`
	Actor           string        `json:"actor"`
	Reason          string        `json:"reason"`
	Approved        bool          `json:"approved"`
	PendingOnly     bool          `json:"pending_only"`
	Task            *string       `json:"task_id"`
	Limit           int64         `json:"limit"`
	Record          storedb.Named `json:"record"`
	Candidate       *string       `json:"candidate_id"`
	Statuses        []string      `json:"statuses"`
	EvidenceChecked bool          `json:"evidence_checked"`
}

func optional[T any](p *T) any {
	if p == nil {
		return nil
	}
	return *p
}

func (r request) bound() bool { return r.Policy != nil || r.Version != nil }

// Each single statement is atomic in SQLite. For multi-statement decisions the
// caller acquires BEGIN IMMEDIATE before sampling Now, holding the store lock
// until commit. Never open a second connection or commit the caller's transaction.
func Handle(db *storedb.DB, op string, raw json.RawMessage) (any, error) {
	var r request
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	dec.DisallowUnknownFields()
	if err := dec.Decode(&r); err != nil {
		return nil, err
	}
	switch op {
	case "approval.merge_create", "approval.merge_get", "approval.merge_list", "approval.merge_revoke", "approval.merge_transition":
		return r.merge(db, op)
	case "approval.create":
		return db.Execute(`INSERT INTO approvals (
            id, task_id, run_id, approval_type, risk_level, summary, request_json, status, decided_by, comment,
            mission_id, mission_generation, operation_summary_sha256, deadline_at, dispatch_state, revoked_reason,
            created_at, decided_at) VALUES (
            :id,:task_id,:run_id,:approval_type,:risk_level,:summary,:request_json,:status,:decided_by,:comment,
            :mission_id,:mission_generation,:operation_summary_sha256,:deadline_at,:dispatch_state,:revoked_reason,
            :created_at,:decided_at)`, r.Record)
	case "approval.resolve":
		return db.Execute(`UPDATE approvals SET status=?,decided_by=?,comment=?,decided_at=?
            WHERE id=? AND status='pending' AND mission_generation IS NULL`, r.Status, r.Actor, r.Reason, r.Now, r.ID)
	case "approval.list":
		if r.Task != nil {
			return db.Execute("SELECT * FROM approvals WHERE task_id=? ORDER BY created_at DESC LIMIT ?", *r.Task, r.Limit)
		}
		return db.Execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?", r.Limit)
	case "approval.list_mission":
		q := "SELECT * FROM approvals WHERE mission_id=?"
		if r.PendingOnly {
			q += " AND status='pending'"
		}
		return db.Execute(q+" ORDER BY created_at DESC", r.Mission)
	case "approval.prompts":
		return db.Execute(`SELECT * FROM approvals WHERE mission_id=? AND mission_generation=?
          AND (status IN ('pending','timeout','expired') OR (status='cancelled' AND decided_by='cancellation_guard'))
          ORDER BY created_at DESC,rowid DESC`, r.Mission, optional(r.Generation))
	case "approval.close":
		guard := "timeout_guard"
		if r.Status == "cancelled" {
			guard = "cancellation_guard"
		} else if r.Status != "timeout" {
			return nil, errors.New("invalid unanswered approval status")
		}
		return db.Execute(`UPDATE approvals SET status=?,dispatch_state='denied',decided_by=?,comment=?,decided_at=?
          WHERE id=? AND mission_id=? AND mission_generation=? AND operation_summary_sha256=?
          AND status='pending' AND dispatch_state='pending' AND revoked_reason IS NULL
          AND EXISTS (SELECT 1 FROM missions m WHERE m.mission_id=approvals.mission_id
             AND m.owner_generation=approvals.mission_generation)`,
			r.Status, guard, r.Reason, r.Now, r.ID, r.Mission, optional(r.Generation), optional(r.Summary))
	case "approval.revoke":
		return r.revoke(db, r.Reason)
	case "approval.revoke_pending":
		return db.Execute(`UPDATE approvals SET status='cancelled',dispatch_state='revoked',revoked_reason=:reason,
          decided_by=CASE WHEN :reason='MISSION_CANCELLED' AND status='pending'
                          THEN COALESCE(decided_by,'cancellation_guard') ELSE decided_by END,
          decided_at=COALESCE(decided_at,:now)
          WHERE mission_id=:mission AND (status='pending' OR dispatch_state='approved_decided')
            AND (:gen IS NULL OR (mission_generation=:gen AND EXISTS (
               SELECT 1 FROM missions WHERE mission_id=:mission AND owner_generation=:gen)))`,
			storedb.Named{"reason": r.Reason, "now": r.Now, "mission": r.Mission, "gen": optional(r.Generation)})
	case "approval.decide", "approval.dispatch", "approval.revoke_policy":
		if !db.InTransaction() || r.Now == "" {
			return nil, errors.New("approval requires a transaction and clock")
		}
		if op == "approval.revoke_policy" {
			if r.Policy == nil || *r.Policy == "" {
				return nil, errors.New("missing policy id")
			}
			return r.revokePolicy(db)
		}
		if r.Generation == nil {
			return nil, errors.New("missing mission generation")
		}
		if op == "approval.decide" {
			return r.decide(db)
		}
		return r.dispatch(db)
	default:
		return nil, errors.New("unknown approval operation")
	}
}

const liveMission = ` AND revoked_reason IS NULL
    AND (:summary IS NULL OR operation_summary_sha256=:summary)
    AND (deadline_at IS NULL OR deadline_at>=:now)
    AND EXISTS (SELECT 1 FROM missions m WHERE m.mission_id=approvals.mission_id
        AND m.owner_generation=approvals.mission_generation AND m.status NOT IN ('cancelled','failed','completed'))`

func (r request) scope() storedb.Named {
	return storedb.Named{"id": r.ID, "mission": r.Mission, "gen": *r.Generation, "now": r.Now, "summary": optional(r.Summary)}
}

func (r request) decide(db *storedb.DB) (storedb.Result, error) {
	args := r.scope()
	args["actor"], args["reason"] = r.Actor, r.Reason
	args["status"], args["state"] = "denied", "denied"
	binding := ""
	if r.Approved {
		args["status"], args["state"] = "approved", "approved_decided"
		if r.bound() {
			if valid, err := r.validPolicy(db); err != nil || !valid {
				return storedb.Result{}, err
			}
			binding = `,request_json=json_set(request_json,'$._dispatch_policy_id',:policy,'$._dispatch_policy_version',:version)`
			args["policy"], args["version"] = *r.Policy, *r.Version
		}
	}
	res, err := db.Execute(`UPDATE approvals SET status=:status,decided_by=:actor,comment=:reason,
      dispatch_state=:state,decided_at=:now`+binding+` WHERE id=:id AND mission_id=:mission
      AND mission_generation=:gen AND status='pending'`+liveMission, args)
	if err != nil || res.RowCount != 1 {
		return storedb.Result{}, err
	}
	return db.Execute("SELECT * FROM approvals WHERE id=?", r.ID)
}

func (r request) revoke(db *storedb.DB, reason string) (storedb.Result, error) {
	return db.Execute(`UPDATE approvals SET status='cancelled',dispatch_state='revoked',revoked_reason=?
       WHERE id=? AND mission_id=? AND mission_generation=? AND dispatch_state='approved_decided'`,
		reason, r.ID, r.Mission, optional(r.Generation))
}

func (r request) dispatch(db *storedb.DB) (bool, error) {
	decision, err := db.Execute(`SELECT request_json,decided_by FROM approvals WHERE id=? AND mission_id=?
        AND mission_generation=? AND dispatch_state='approved_decided'`, r.ID, r.Mission, *r.Generation)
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
	if r.bound() || id != nil || version != nil || strings.HasPrefix(actor, "project_policy:") {
		valid := false
		if r.Policy != nil && r.Version != nil && id == *r.Policy && version == *r.Version {
			valid, err = r.validPolicy(db)
			if err != nil {
				return false, err
			}
		}
		if !valid {
			_, err = r.revoke(db, "POLICY_INVALIDATED_BEFORE_DISPATCH")
			return false, err
		}
	}
	res, err := db.Execute(`UPDATE approvals SET dispatch_state='reply_dispatched' WHERE id=:id
      AND mission_id=:mission AND mission_generation=:gen AND dispatch_state='approved_decided'`+liveMission, r.scope())
	if err == nil && res.RowCount != 1 {
		_, err = r.revoke(db, "APPROVAL_INVALIDATED_BEFORE_DISPATCH")
	}
	return res.RowCount == 1, err
}
