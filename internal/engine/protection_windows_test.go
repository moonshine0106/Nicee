package engine

import (
	"bytes"
	"testing"

	"nice.studio/mygo/internal/approval"
)

func firstFlowCandidate(d Obj) Obj { return obj(arr(obj(d["workflow_run"])["candidates"])[0]) }

func legacyCandidate(t *testing.T) (*Server, Obj, string, *bytes.Buffer) {
	t.Helper()
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	d, e := s.flow(t.Context(), "start_mission", Obj{"goal": "整理演示文件", "allow_write": true, "gate_source": "manual", "gate_commands": [][]string{{"nice:check-demo"}}})
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "completed")

	c := firstFlowCandidate(d)
	cid := str(c["candidate_id"])
	paths := []string{"config"}
	terms := Obj{"protected_paths": paths}
	for _, k := range []string{"candidate_id", "target_base_commit_sha", "mission_id", "candidate_head_sha"} {
		terms[k] = c[k]
	}
	old := digest(approval.CanonicalJSON(terms))
	if e = s.exec("UPDATE workflow_candidates SET protected_paths_touched_json=?,protected_auth_sha256=? WHERE candidate_id=?", jsonText(paths), old, cid); e != nil {
		t.Fatal(e)
	}
	d, e = s.detail(mid)
	if e != nil {
		t.Fatal(e)
	}
	c = firstFlowCandidate(d)
	if !legacyProtected(c) || c["gates_passed"] != false || c["ready_to_merge"] != false || c["protected_authorized"] != false || s.checkGates(mid, cid) == nil {
		t.Fatal("legacy binding must be historical only")
	}
	p := Obj{"approved": true, "expected_candidate_head_sha": c["candidate_head_sha"], "expected_target_base_sha": c["target_base_commit_sha"], "mission_id": mid, "owner_generation": obj(d["summary"])["owner_generation"], "candidate_id": cid, "expected_protected_paths": paths}
	s.jobs.Wait()
	var events bytes.Buffer
	s.out = &events
	return s, p, old, &events
}

func TestProtectedRejection(t *testing.T) {
	t.Parallel()
	s, p, old, events := legacyCandidate(t)
	mid, cid := str(p["mission_id"]), str(p["candidate_id"])

	p["approved"] = false
	d, e := s.candidateRPC(t.Context(), "authorize_workflow_candidate_protected_paths", p)
	if e != nil {
		t.Fatal(e)
	}
	got := firstFlowCandidate(d)
	row, e := s.candidateRow(mid, cid)
	if e != nil || got["status"] != "rejected" || got["protected_authorized"] != false || row["protected_auth_sha256"] != "" {
		t.Fatalf("rejected legacy candidate: status=%v authorized=%v digest=%v err=%v", got["status"], got["protected_authorized"], row["protected_auth_sha256"], e)
	}
	if !bytes.Contains(events.Bytes(), []byte(`"event":"mission_state_changed"`)) {
		t.Fatal("missing rejection notification")
	}
	if e = s.exec("UPDATE workflow_candidates SET protected_auth_sha256=? WHERE candidate_id=?", old, cid); e != nil {
		t.Fatal(e)
	}
	d, e = s.detail(mid)
	if e != nil || firstFlowCandidate(d)["protected_authorized"] != false {
		t.Fatal("historical rejection accepted", e)
	}
}

func TestProtectedGateFailure(t *testing.T) {
	t.Parallel()
	s, p, _, events := legacyCandidate(t)
	p["human_confirmed_native_dialog"] = true
	if err := s.exec("UPDATE workflow_candidates SET gate_commands_sha256=? WHERE candidate_id=?", digest("changed"), p["candidate_id"]); err != nil {
		t.Fatal(err)
	}
	_, err := s.candidateRPC(t.Context(), "authorize_workflow_candidate_protected_paths", p)
	if errorCode(err) != "HASH_MISMATCH" || !bytes.Contains(events.Bytes(), []byte(`"event":"mission_state_changed"`)) {
		t.Fatal("missing notification or gate error", err)
	}
}

func TestProtectedReconfirmation(t *testing.T) {
	t.Parallel()
	s, p, _, events := legacyCandidate(t)
	mid, cid := str(p["mission_id"]), str(p["candidate_id"])
	decide := func() error {
		_, err := s.candidateRPC(t.Context(), "authorize_workflow_candidate_protected_paths", p)
		return err
	}
	for _, bad := range []any{nil, "false", 0} {
		p["approved"] = bad
		if decide() == nil {
			t.Fatal("malformed decision accepted", bad)
		}
	}
	p["approved"] = true
	if decide() == nil {
		t.Fatal("missing native confirmation")
	}
	p["human_confirmed_native_dialog"] = true
	for k, bad := range (Obj{"expected_candidate_head_sha": "stale", "expected_target_base_sha": "stale", "expected_protected_paths": []string{"other"}, "owner_generation": -1}) {
		v := p[k]
		p[k] = bad
		if decide() == nil {
			t.Fatalf("accepted stale %s", k)
		}
		p[k] = v
	}
	if e := decide(); e != nil {
		t.Fatal(e)
	}
	row, e := s.candidateRow(mid, cid)
	if e != nil || !protectedAuthorized(row) || decide() == nil {
		t.Fatalf("binding not saved or replay allowed: %v", e)
	}
	if !bytes.Contains(events.Bytes(), []byte(`"event":"mission_state_changed"`)) {
		t.Fatal("missing approval notification")
	}
	row["candidate_head_sha"] = "changed"
	if protectedAuthorized(row) {
		t.Fatal("old head still authorized")
	}
	row["protected_auth_sha256"] = ""
	if !pendingProtection(row, p) {
		t.Fatal("missing initial authorization")
	}
	row["protected_paths_touched_json"] = "[]"
	if !protectedAuthorized(row) || pendingProtection(row, p) {
		t.Fatal("unprotected candidate")
	}
}

func TestGraphAncestorSelection(t *testing.T) {
	g := flowTemplate("deep", []Obj{{"provider": "mock", "native_model": "test"}}, false)
	nodes := arr(g["nodes"])
	n := obj(nodes[2])
	n["candidate_source_policy"] = "explicit"
	n["selected_source_node_ids"] = []any{"node_plan"}
	obj(nodes[3])["rework_target_node_id"] = "node_plan"
	if _, err := parseFlowGraph(decode(jsonText(g)), true, true); err != nil {
		t.Fatal(err)
	}
	n["selected_source_node_ids"] = []any{"node_final_review"}
	if _, err := parseFlowGraph(g, true, true); err == nil {
		t.Fatal("downstream candidate accepted")
	}
}

func TestPolicyEmptyCommit(t *testing.T) {
	t.Parallel()
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	ctx := t.Context()
	policy, e := s.policyTerms(Obj{"target_branch": s.branch, "allowed_write_globs": []string{"src/**"}, "gate_commands": []any{[]string{"nice:check-demo"}}, "expires_at": "2099-01-01T00:00:00Z"})
	if e != nil {
		t.Fatal(e)
	}
	if e = s.savePolicy(policy); e != nil {
		t.Fatal(e)
	}
	d, e := s.flow(ctx, "start_mission", Obj{"goal": "整理演示文件", "allow_write": true, "pause_after_plan_approved": true, "project_policy_id": policy["policy_id"]})
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	awaitFlow(t, s, mid, "paused_for_human")
	if e = s.verifyPolicy(mid); e != nil {
		t.Fatal(e)
	}
	if e = s.checkScope(mid, []string{"outside.txt"}); errorCode(e) != "POLICY_PATH_OUT_OF_SCOPE" {
		t.Fatal("scope guard inactive", e)
	}
	dir, cleanup, e := s.nodeDir(ctx, mid, "node_implement", 1, true, "")
	if e != nil {
		t.Fatal(e)
	}
	defer cleanup()
	if _, e = s.git(ctx, dir, "-c", "user.name=Test", "-c", "user.email=test@local.invalid", "commit", "--allow-empty", "--no-verify", "-m", "empty"); e != nil {
		t.Fatal(e)
	}
	if _, e = s.commitChanges(ctx, mid, "node_implement", 1, dir); errorCode(e) != "NO_FILE_CHANGES" {
		t.Fatal("empty diff", e)
	}
}

func TestEmptyRebase(t *testing.T) {
	t.Parallel()
	s := flowFixture(t, t.TempDir(), t.TempDir(), 1)
	ctx := t.Context()
	d, e := s.flow(ctx, "start_mission", Obj{"goal": "整理演示文件", "allow_write": true})
	if e != nil {
		t.Fatal(e)
	}
	mid := str(obj(d["summary"])["mission_id"])
	d = awaitFlow(t, s, mid, "completed")
	cid := str(obj(arr(obj(d["workflow_run"])["candidates"])[0])["candidate_id"])
	c, e := s.candidateRow(mid, cid)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = s.git(ctx, s.repo, "merge", "--ff-only", str(c["candidate_head_sha"])); e != nil {
		t.Fatal(e)
	}
	if e = s.rebase(ctx, c); errorCode(e) != "NO_FILE_CHANGES" {
		t.Fatal(e)
	}
	row, e := s.candidateRow(mid, cid)
	if e != nil || row["candidate_head_sha"] != row["target_base_commit_sha"] || row["status"] != "superseded" || num(row["has_code_changes"]) != 0 || s.checkGates(mid, cid) == nil || s.mergeSnapshot(mid, cid) != nil {
		t.Fatal("empty rebase kept stale evidence", e)
	}
}
