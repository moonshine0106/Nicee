package engine

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/approvaldb"
	"nice.studio/mygo/internal/consent"
	"nice.studio/mygo/internal/providers"
	"nice.studio/mygo/internal/storedb"
)

type prompt struct {
	ctx       context.Context
	dto       Obj
	answer    chan bool
	submitted bool
}

func (s *Server) pending(mid string) Obj {
	s.promptMu.Lock()
	defer s.promptMu.Unlock()
	var first Obj
	for _, p := range s.prompts {
		if p.submitted || p.ctx.Err() != nil || p.dto["mission_id"] != mid {
			continue
		}
		if first == nil || str(p.dto["created_at"]) < str(first["created_at"]) {
			first = p.dto
		}
	}
	return first
}
func (s *Server) resolve(p Obj) (Obj, error) {
	aid, mid := str(p["approval_id"]), str(p["mission_id"])
	s.promptMu.Lock()
	defer s.promptMu.Unlock()
	wait := s.prompts[aid]
	stale := fail("APPROVAL_NOT_ACTIVE", "审批已过期、已完成或已失效。")
	if wait == nil || wait.dto["mission_id"] != mid || wait.submitted || wait.ctx.Err() != nil {
		return nil, stale
	}
	row, e := s.one(`SELECT a.*,m.owner_generation FROM approvals a JOIN missions m USING(mission_id)
 WHERE a.id=? AND a.mission_id=? AND a.dispatch_state='pending' AND a.revoked_reason IS NULL
 AND m.repo_root=? AND m.status='running'`, aid, mid, s.repo)
	if e != nil {
		return nil, e
	}
	if row == nil || row["operation_summary_sha256"] != wait.dto["operation_summary_sha256"] || row["approval_type"] != wait.dto["operation_kind"] {
		return nil, stale
	}
	choice, _ := p["decision"].(string)
	expected, _ := p["operation_summary_sha256"].(string)
	generation, _ := row["owner_generation"].(int64)
	approvalGen, _ := row["mission_generation"].(int64)
	switch n := p["owner_generation"].(type) {
	case int, int64:
	case float64:
		if n != float64(int64(n)) {
			return nil, fail("INVALID_PARAMS", "审批参数无效。")
		}
	default:
		return nil, fail("INVALID_PARAMS", "审批参数无效。")
	}
	planned := (consent.Reply{
		Decision: choice, Status: str(row["status"]), Kind: str(row["approval_type"]),
		Hash: str(row["operation_summary_sha256"]), ExpectedHash: expected, Deadline: str(row["deadline_at"]),
		Generation: generation, ExpectedGeneration: int64(num(p["owner_generation"])), ApprovalGeneration: approvalGen,
		Native: p["human_confirmed_native_dialog"] == true,
	}).Route(time.Now())
	s.count("consent.reply")
	route := planned.Route
	if route != "approve" && route != "deny" {
		return nil, fail(planned.Code, "审批确认、操作摘要或任务代次校验失败。")
	}
	if wait.ctx.Err() != nil {
		return nil, stale
	}
	wait.submitted = true
	wait.answer <- route == "approve"
	return Obj{"resolved": true, "approved": route == "approve", "approval_id": aid}, nil
}

func (t *modelTurn) approvalSnapshot(facts Obj) (*approval.Snapshot, error) {
	dir := t.dir
	paths, ok := facts["target_paths"].([]string)
	effects, valid := facts["project_file_paths"].([]string)
	scopes, scoped := facts["granted_scope"].([]string)
	if !ok || !valid || !scoped || len(scopes) != 0 || facts["cwd"] != dir || t.forbidden == nil {
		return nil, fail("APPROVAL_SCOPE_REFUSED", "不能授予额外目录或网络权限。")
	}
	targets := make([]approval.PathFact, len(paths))
	for i, path := range paths {
		resolved, ok := providers.ResolveTarget(dir, path, t.forbidden)
		if !ok {
			return nil, fail("APPROVAL_PATH_REFUSED", "授权目标已越界。")
		}
		targets[i] = approval.PathFact{Raw: path, Resolved: resolved}
	}
	protected := []string{"auth/", "security/", "migrations/", "payment/", "billing/", "crypto/", ".github/", ".env", ".env.*", "*.pem", "*.key", "nice/core/project_policy.py", "nice/core/workflow_merge.py"}
	q := &approval.Snapshot{Root: dir, Category: str(facts["category"]), Method: str(facts["native_method"]), Command: str(facts["command"]), Summary: str(facts["summary"]),
		Cwd: approval.PathFact{Raw: dir, Resolved: dir}, Targets: targets, Scopes: []approval.PathFact{}, Effects: effects,
		Protected: protected, PolicyProtected: protected, Forbidden: t.forbidden, Mission: true,
		ReadOnly: new(t.readOnly), DenyOutside: new(true), ACP: true}
	key := str(t.snapshot["project_policy_id"])
	if key != "" {
		p, e := t.s.one("SELECT * FROM project_policies WHERE policy_id=?", key)
		if e != nil {
			return nil, e
		}
		if p == nil {
			return nil, fail("PROJECT_POLICY_INACTIVE", "项目授权已失效。")
		}
		q.PolicyID = key
		q.Policy = &approval.Policy{ID: key, Repo: str(p["repo_common_dir_sha256"]), Version: str(p["policy_version_sha256"]), Branch: str(p["target_branch"]),
			Globs: str(p["allowed_write_globs_json"]), Prefixes: str(p["allowed_command_prefixes_json"]), Gates: str(p["frozen_gate_commands_json"]), GateSHA: str(p["frozen_gate_commands_sha256"]),
			MaxCalls: num(p["max_calls_per_mission"]), MaxConcurrency: num(p["max_concurrency"]), Signed: num(p["signed_by_human"]) == 1, Network: num(p["allow_network"]) != 0,
			AutoMerge: num(p["auto_merge_local"]) == 1, Expires: str(p["expires_at"]), Revoked: str(p["revoked_at"])}
		q.Expected = approval.Expectations{Version: new(str(t.snapshot["project_policy_version_sha256"])), Repo: new(digest(t.s.common)), Branch: new(t.s.branch), Now: now()}
	}
	return q, nil
}

func (t *modelTurn) authorize(ctx context.Context, facts Obj) bool {
	if t.readOnly || t.verify(ctx) != nil {
		return false
	}
	s := t.s
	ctx, cancel := context.WithTimeout(ctx, 120*time.Second)
	defer cancel()
	end, _ := ctx.Deadline()
	deadline := end.UTC().Format("2006-01-02T15:04:05.000000+00:00")
	original, e := t.approvalSnapshot(facts)
	if e != nil {
		return false
	}
	risk, route := original.Route()
	if risk.Level == "" {
		return false
	}
	s.count("approval.risk")
	s.count("approval.route")
	aid, created := id("apr_"), now()
	facts["node_id"], facts["node_title"], facts["node_kind"] = t.nid, t.title, t.kind
	facts["risk_reasons"] = risk.Reasons
	hash := digest(jsonText([]any{t.mid, t.gen, t.nid, facts, original.Targets}))
	record := Obj{"id": aid, "task_id": "wf_" + t.mid + "_" + t.nid, "run_id": nil, "approval_type": facts["category"], "risk_level": risk.Level,
		"summary": facts["summary"], "request_json": jsonText(facts), "status": "pending", "decided_by": nil, "comment": "", "mission_id": t.mid,
		"mission_generation": t.gen, "operation_summary_sha256": hash, "deadline_at": deadline, "dispatch_state": "pending", "revoked_reason": nil, "created_at": created, "decided_at": nil}
	if e = s.tx(func(db *storedb.DB) error {
		return approvaldb.Create(db, record)
	}); e != nil {
		return false
	}
	s.count("approvaldb.create")
	scope := approvaldb.Request{ID: aid, Mission: t.mid, Generation: int64(t.gen), Summary: hash}
	closed := false
	defer func() {
		if !closed {
			_ = s.tx(func(db *storedb.DB) error {
				status := "cancelled"
				if !time.Now().Before(end) {
					status = "timeout"
				}
				scope.Now, scope.Reason = now(), "审批已取消或超时。"
				err := scope.Close(db, status)
				if err == nil {
					s.count("approvaldb.close")
				}
				return err
			})
		}
	}()
	actor, reason := route.By, route.Reason
	approved := route.Action == "allow"
	switch route.Action {
	case "prompt_human":
		dto := Obj{"mission_handle": t.mid, "mission_id": t.mid, "owner_generation": t.gen, "approval_handle": aid, "approval_id": aid,
			"operation_kind": facts["category"], "operation_summary": facts["summary"], "operation_summary_sha256": hash,
			"command_preview": facts["command"], "risk_level": risk.Level, "created_at": created, "deadline_at": deadline, "stage_id": t.kind}
		for _, k := range []string{"provider", "native_model", "cwd", "node_id", "node_kind", "node_title", "target_paths", "granted_scope"} {
			dto[k] = facts[k]
		}
		wait := &prompt{ctx: ctx, dto: dto, answer: make(chan bool, 1)}
		s.promptMu.Lock()
		s.prompts[aid] = wait
		s.promptMu.Unlock()
		s.notify(t.mid)
		select {
		case approved = <-wait.answer:
		case <-ctx.Done():
			approved = false
		}
		s.promptMu.Lock()
		delete(s.prompts, aid)
		s.promptMu.Unlock()
		defer s.notify(t.mid)
		actor, reason = "human", "人工拒绝"
		if approved {
			reason = "人工确认"
		}
	case "allow", "deny":
		if actor == "" {
			return false
		}
	default:
		return false
	}
	if ctx.Err() != nil {
		return false
	}
	if approved {
		if t.verify(ctx) != nil {
			return false
		}
		snapshot, e := t.approvalSnapshot(facts)
		if e != nil {
			return false
		}
		snapshot.Origin = actor
		snapshot.Changed = !slices.Equal(snapshot.Targets, original.Targets)
		dispatch := snapshot.Dispatch()
		s.count("approval.dispatch")
		if dispatch.Action != "allow" {
			return false
		}
	}
	sent := false
	e = s.tx(func(db *storedb.DB) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		p := scope
		p.Now = now()
		guard := (approval.Snapshot{Approved: &approved, Origin: actor, Now: p.Now, Deadline: deadline, Defer: true}).Commit()
		s.count("approval.commit")
		if guard.Action != "defer" && guard.Action != "deny" {
			return errors.New("approval expired")
		}
		p.Actor, p.Reason, p.Approved = actor, reason, approved
		if approved && strings.HasPrefix(actor, "project_policy:") {
			p.Policy, _ = t.snapshot["project_policy_id"].(string)
			p.Version, _ = t.snapshot["project_policy_version_sha256"].(string)
		}
		decision, err := p.Decide(db)
		if err != nil {
			return err
		}
		s.count("approvaldb.decide")
		if decision == nil {
			return errors.New("approval invalidated")
		}
		if !approved {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		sent, err = decision.Dispatch(db, now())
		if err == nil {
			s.count("approvaldb.dispatch")
		}
		return err
	})
	closed = e == nil
	return closed && sent && ctx.Err() == nil
}
