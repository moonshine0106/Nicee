package engine

import (
	"context"
	"errors"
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
	reply := Obj{"Decision": p["decision"], "Status": row["status"], "Kind": row["approval_type"], "Hash": row["operation_summary_sha256"],
		"ExpectedHash": p["operation_summary_sha256"], "Deadline": row["deadline_at"], "Generation": row["owner_generation"],
		"ExpectedGeneration": p["owner_generation"], "ApprovalGeneration": row["mission_generation"], "Native": p["human_confirmed_native_dialog"] == true}
	planned, err := consent.Decide("consent.reply", []byte(jsonText(reply)))
	if err != nil {
		return nil, fail("INVALID_PARAMS", "审批参数无效。")
	}
	s.count("consent.reply")
	d := decode(jsonText(planned))
	route := str(d["route"])
	if route != "approve" && route != "deny" {
		return nil, fail(str(d["code"]), "审批确认、操作摘要或任务代次校验失败。")
	}
	if wait.ctx.Err() != nil {
		return nil, stale
	}
	wait.submitted = true
	wait.answer <- route == "approve"
	return Obj{"resolved": true, "approved": route == "approve", "approval_id": aid}, nil
}

func (s *Server) approvalDecision(op string, snap Obj) (Obj, error) {
	d, e := approval.Decide("approval."+op, []byte(jsonText(snap)))
	if e != nil {
		return nil, e
	}
	s.count("approval." + op)
	return decode(jsonText(d)), nil
}
func (t *modelTurn) approvalSnapshot(facts Obj) (Obj, error) {
	dir := t.dir
	targets := []Obj{}
	for _, v := range arr(facts["target_paths"]) {
		resolved, ok := providers.ResolveTarget(dir, str(v), t.forbidden)
		if !ok {
			return nil, fail("APPROVAL_PATH_REFUSED", "授权目标已越界。")
		}
		targets = append(targets, Obj{"Raw": v, "Resolved": resolved})
	}
	protected := []string{"auth/", "security/", "migrations/", "payment/", "billing/", "crypto/", ".github/", ".env", ".env.*", "*.pem", "*.key", "nice/core/project_policy.py", "nice/core/workflow_merge.py"}
	if facts["cwd"] != dir || len(arr(facts["granted_scope"])) != 0 {
		return nil, fail("APPROVAL_SCOPE_REFUSED", "不能授予额外目录或网络权限。")
	}
	q := Obj{"Root": dir, "Category": facts["category"], "Method": facts["native_method"], "Command": str(facts["command"]), "Summary": facts["summary"],
		"Cwd": Obj{"Raw": dir, "Resolved": dir}, "Targets": targets, "Scopes": []Obj{}, "Effects": facts["project_file_paths"],
		"Protected": protected, "PolicyProtected": protected, "Forbidden": t.forbidden, "Mission": true,
		"ReadOnly": t.readOnly, "DenyOutside": true, "ACP": true, "AutoCommands": false}
	key := str(t.snapshot["project_policy_id"])
	if key != "" {
		p, e := t.s.one("SELECT * FROM project_policies WHERE policy_id=?", key)
		if e != nil {
			return nil, e
		}
		if p == nil {
			return nil, fail("PROJECT_POLICY_INACTIVE", "项目授权已失效。")
		}
		q["PolicyID"] = key
		q["Policy"] = Obj{"ID": key, "Repo": p["repo_common_dir_sha256"], "Version": p["policy_version_sha256"], "Branch": p["target_branch"],
			"Globs": p["allowed_write_globs_json"], "Prefixes": p["allowed_command_prefixes_json"], "Gates": p["frozen_gate_commands_json"], "GateSHA": p["frozen_gate_commands_sha256"],
			"MaxCalls": p["max_calls_per_mission"], "MaxConcurrency": p["max_concurrency"], "Signed": num(p["signed_by_human"]) == 1, "Network": num(p["allow_network"]) != 0,
			"AutoMerge": num(p["auto_merge_local"]) == 1, "Expires": p["expires_at"], "Revoked": str(p["revoked_at"])}
		q["Expected"] = Obj{"Version": t.snapshot["project_policy_version_sha256"], "Repo": digest(t.s.common), "Branch": t.s.branch, "Now": now()}
	}
	return q, nil
}

func (s *Server) approvalDB(db *storedb.DB, op string, data Obj) (any, error) {
	result, e := approvaldb.Handle(db, "approval."+op, []byte(jsonText(data)))
	if e == nil {
		s.count("approvaldb." + op)
	}
	return result, e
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
	risk, e := s.approvalDecision("risk", original)
	if e != nil {
		return false
	}
	route, e := s.approvalDecision("route", original)
	if e != nil {
		return false
	}
	aid, created := id("apr_"), now()
	facts["node_id"], facts["node_title"], facts["node_kind"] = t.nid, t.title, t.kind
	facts["risk_reasons"] = risk["reasons"]
	hash := digest(jsonText([]any{t.mid, t.gen, t.nid, facts, original["Targets"]}))
	record := Obj{"id": aid, "task_id": "wf_" + t.mid + "_" + t.nid, "run_id": nil, "approval_type": facts["category"], "risk_level": risk["level"],
		"summary": facts["summary"], "request_json": jsonText(facts), "status": "pending", "decided_by": nil, "comment": "", "mission_id": t.mid,
		"mission_generation": t.gen, "operation_summary_sha256": hash, "deadline_at": deadline, "dispatch_state": "pending", "revoked_reason": nil, "created_at": created, "decided_at": nil}
	if e = s.tx(func(db *storedb.DB) error {
		_, err := s.approvalDB(db, "create", Obj{"record": record})
		return err
	}); e != nil {
		return false
	}
	scope := func() Obj {
		return Obj{"id": aid, "mission_id": t.mid, "generation": t.gen, "summary_sha256": hash, "now": now()}
	}
	closed := false
	defer func() {
		if !closed {
			_ = s.tx(func(db *storedb.DB) error {
				p := scope()
				p["status"] = "cancelled"
				if !time.Now().Before(end) {
					p["status"] = "timeout"
				}
				p["reason"] = "审批已取消或超时。"
				_, err := s.approvalDB(db, "close", p)
				return err
			})
		}
	}()
	actor, reason := str(route["by"]), str(route["reason"])
	approved := route["action"] == "allow"
	switch route["action"] {
	case "prompt_human":
		dto := Obj{"mission_handle": t.mid, "mission_id": t.mid, "owner_generation": t.gen, "approval_handle": aid, "approval_id": aid,
			"operation_kind": facts["category"], "operation_summary": facts["summary"], "operation_summary_sha256": hash,
			"command_preview": facts["command"], "risk_level": risk["level"], "created_at": created, "deadline_at": deadline, "stage_id": t.kind}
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
		snapshot["Origin"] = actor
		snapshot["Changed"] = jsonText(snapshot["Targets"]) != jsonText(original["Targets"])
		dispatch, e := s.approvalDecision("dispatch", snapshot)
		if e != nil || dispatch["action"] != "allow" {
			return false
		}
	}
	sent := false
	e = s.tx(func(db *storedb.DB) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		p := scope()
		guard, err := s.approvalDecision("commit", Obj{"Approved": approved, "Origin": actor, "Now": p["now"], "Deadline": deadline, "Defer": true})
		if err != nil || guard["action"] != "defer" && guard["action"] != "deny" {
			return errors.New("approval expired")
		}
		p["actor"], p["reason"], p["approved"] = actor, reason, approved
		if approved && strings.HasPrefix(actor, "project_policy:") {
			p["policy_id"] = t.snapshot["project_policy_id"]
			p["policy_version"] = t.snapshot["project_policy_version_sha256"]
		}
		v, err := s.approvalDB(db, "decide", p)
		if err != nil {
			return err
		}
		if len(v.(storedb.Result).Rows) != 1 {
			return errors.New("approval invalidated")
		}
		if !approved {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		p["now"] = now()
		ok, err := s.approvalDB(db, "dispatch", p)
		sent = ok == true
		return err
	})
	closed = e == nil
	return closed && sent && ctx.Err() == nil
}
