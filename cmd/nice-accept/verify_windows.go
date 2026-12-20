package main

import (
	"bufio"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"nice.studio/mygo/internal/providers"
	"nice.studio/mygo/internal/storedb"
)

func text(v any) string      { s, _ := v.(string); return s }
func object(v any) obj       { m, _ := v.(obj); return m }
func digest(s string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(s))) }
func cards(raw string, updated bool) bool {
	var m obj
	if json.Unmarshal([]byte(raw), &m) != nil || len(m) != 3 || m["subject"] != "optics" || m["done"] != updated {
		return false
	}
	if updated {
		return m["minutes"] == float64(27)
	}
	return m["minutes"] == float64(0)
}
func trace(path, mode string) (map[string]obj, error) {
	f, e := os.Open(path)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	rows := map[string]obj{}
	last := ""
	scan := bufio.NewScanner(f)
	scan.Buffer(nil, 1<<20)
	for scan.Scan() {
		var line struct {
			Step string
			Data obj
		}
		if json.Unmarshal(scan.Bytes(), &line) != nil || line.Step == "" || line.Step == "error" {
			return nil, errors.New("probe failure, inspect trace.jsonl")
		}
		last = line.Step
		rows[last] = line.Data
	}
	if scan.Err() != nil || last != "complete" || rows["loaded"]["mode"] != mode || text(rows["complete"]["id"]) == "" {
		return nil, errors.New("incomplete probe trace")
	}
	if mode == "inspect" {
		count := object(rows["ui"]["counts"])
		if count["current"] != float64(3) || count["lineage"] != float64(6) || count["project"] != float64(6) || count["tasks"] != float64(2) {
			return nil, errors.New("legacy UI counts changed")
		}
		return rows, nil
	}
	if rows["complete"]["runtime"] != "go" {
		return nil, errors.New("worker did not attest Go runtime")
	}
	if mode == "goPlan" {
		if rows["complete"]["checkpoint"] != true {
			return nil, errors.New("checkpoint missing")
		}
		return rows, nil
	}
	r := rows["recovered"]
	if r["id"] != rows["complete"]["id"] || r["modelCalls"] != float64(3) || r["totalCalls"] != float64(3) || r["inputs"] != true {
		return nil, errors.New("billing or input mismatch")
	}
	switch mode {
	case "goResume":
		if rows["reopened"]["status"] != "paused_for_human" || rows["checkpoint"]["stale"] != "STALE_MISSION_GENERATION" || r["ready"] != true {
			return nil, errors.New("resume verification failed")
		}
	case "goMerge":
		if rows["staleMerge"]["code"] != "STALE_MERGE_CONFIRMATION" || rows["merged"]["reported"] != true || rows["merged"]["status"] != "merged" {
			return nil, errors.New("merge verification failed")
		}
	case "goRead":
		if r["status"] != "merged" {
			return nil, errors.New("merged candidate not retained")
		}
	}
	return rows, nil
}
func rows(db *storedb.DB, query string) ([]obj, error) {
	r, e := db.Execute(query)
	if e != nil {
		return nil, e
	}
	a := []obj{}
	for _, values := range r.Rows {
		m := obj{}
		for i, col := range r.Columns {
			m[col] = values[i]
		}
		a = append(a, m)
	}
	return a, nil
}
func one(db *storedb.DB, key, query string) (obj, error) {
	a, e := rows(db, query)
	if e != nil {
		return nil, e
	}
	if len(a) != 1 {
		return nil, fmt.Errorf("expected one %s, found %d", key, len(a))
	}
	return a[0], nil
}
func (r run) database() (*storedb.DB, error) {
	paths, e := filepath.Glob(filepath.Join(r.profile, "live", "state", "*", "nice.db"))
	if e != nil {
		return nil, e
	}
	for _, path := range paths {
		if st, err := os.Stat(path + "-wal"); err == nil && st.Size() != 0 {
			return nil, errors.New("uncheckpointed SQLite WAL after exit")
		}
		db, e := storedb.OpenReadOnly(path, 3000, true)
		if e != nil {
			return nil, e
		}
		m, e := db.Execute("SELECT 1 FROM missions WHERE repo_root=? COLLATE NOCASE LIMIT 1", r.repo)
		if e == nil && len(m.Rows) > 0 {
			return db, nil
		}
		db.Close()
	}
	return nil, errors.New("validation database not found")
}

func (r run) verify() error {
	if e := r.clean(); e != nil {
		return e
	}
	phases, e := trace(filepath.Join(r.out, "trace.jsonl"), r.mode)
	if e != nil {
		return e
	}
	db, e := r.database()
	if e != nil {
		return e
	}
	defer db.Close()
	owners, e := rows(db, `SELECT mission_id,status,owner_generation,job_tree_cleaned,supervisor_pid,worker_pid,supervisor_create_time_ns,worker_create_time_ns FROM missions WHERE status!='planner_scope' ORDER BY created_at`)
	if e != nil {
		return e
	}
	calls, e := rows(db, `SELECT mission_id,node_id,provider,native_model,duration_s,usage_observation,input_tokens,output_tokens,total_tokens,error_category FROM node_telemetry ORDER BY created_at,rowid`)
	if e != nil {
		return e
	}
	if e = r.write("owner.json", obj{"missions": owners, "telemetry": calls}); e != nil {
		return e
	}
	if r.mode == "inspect" {
		return r.write("acceptance.json", obj{"mode": r.mode, "ui": phases["ui"], "legacy": true})
	}
	complete := phases["complete"]
	mid := complete["id"]
	if len(owners) != 1 || owners[0]["mission_id"] != mid || owners[0]["job_tree_cleaned"] != int64(1) {
		return errors.New("mission ownership or cleanup mismatch")
	}
	owner := owners[0]
	expected := []string{"node_plan", "node_implement", "node_final_review"}
	if r.mode == "goPlan" {
		expected = expected[:1]
	}
	if len(calls) != len(expected) {
		return fmt.Errorf("unexpected model call count %d", len(calls))
	}
	for i, c := range calls {
		if c["mission_id"] != mid || c["provider"] != "deepseek_harness" || c["native_model"] != providers.OpenKodo || c["node_id"] != expected[i] || text(c["error_category"]) != "" {
			return fmt.Errorf("invalid model telemetry row %d", i)
		}
	}
	workflow, e := one(db, "workflow", "SELECT status,snapshot_json,snapshot_sha256 FROM workflow_runs")
	if e != nil {
		return e
	}
	raw := text(workflow["snapshot_json"])
	var snap obj
	if digest(raw) != workflow["snapshot_sha256"] || json.Unmarshal([]byte(raw), &snap) != nil || snap["mock_mode"] != false || snap["auto_delivery"] == true || object(snap["workflow"])["delivery_mode"] != "confirm" {
		return errors.New("unexpected workflow snapshot")
	}
	files, _ := object(snap["inputs"])["files"].([]any)
	if len(files) != 1 || object(files[0])["sha256"] != digest("Set minutes to the number 27. Set done to the boolean true.") {
		return errors.New("input manifest changed")
	}
	result := obj{"mode": r.mode, "mission_id": mid, "model": providers.OpenKodo, "calls": calls, "engine": complete["engine"]}
	if r.mode == "goPlan" {
		if workflow["status"] != "paused_for_human" || owner["status"] != "paused_for_human" || owner["owner_generation"] != int64(1) {
			return errors.New("missing persisted plan checkpoint")
		}
		return r.write("acceptance.json", result)
	}
	if workflow["status"] != "completed" || owner["status"] != "completed" || owner["owner_generation"] != int64(2) {
		return errors.New("workflow completion or generation mismatch")
	}
	if r.mode == "goResume" && phases["reopened"]["gen"] != float64(1) {
		return errors.New("checkpoint owner mismatch")
	}
	gate, e := one(db, "valid gate", `SELECT candidate_head_sha,gate_evidence_id,passed,exit_code,worktree_clean_after FROM workflow_candidate_gates WHERE status='valid'`)
	if e != nil {
		return e
	}
	if gate["passed"] != int64(1) || gate["exit_code"] != int64(0) || gate["worktree_clean_after"] != int64(1) || gate["candidate_head_sha"] != complete["head"] {
		return errors.New("gate evidence mismatch")
	}
	ids, _ := json.Marshal([]any{gate["gate_evidence_id"]})
	review, e := one(db, "approved review", `SELECT r.receipt_id,r.candidate_head_sha,r.gate_receipt_ids_sha256,r.binding_snapshot_sha256
 FROM workflow_candidate_reviews r JOIN review_receipts x USING(receipt_id)
 WHERE r.verdict='approved' AND r.full_diff_reviewed=1 AND x.full_diff_reviewed=1 AND x.diff_complete=1 AND x.diff_truncated=0
 AND r.candidate_head_sha=x.candidate_head_sha AND r.diff_sha256=x.diff_sha256 AND r.status='valid'`)
	if e != nil {
		return e
	}
	if review["candidate_head_sha"] != complete["head"] || review["gate_receipt_ids_sha256"] != digest(string(ids)) {
		return errors.New("review evidence mismatch")
	}
	result["gate"] = gate
	result["review"] = review
	if r.mode == "goResume" {
		if !cards(r.git("show", "main:cards.json"), false) {
			return errors.New("unexpected early merge")
		}
		return r.write("acceptance.json", result)
	}
	merge, e := one(db, "merge receipt", `SELECT receipt_id,old_target_sha,merged_commit_sha,expected_merge_commit_oid,reviewed_candidate_sha,
 gate_receipt_ids_sha256,binding_snapshot_sha256,worktree_sync_status,status FROM workflow_merge_authorizations WHERE status='merged'`)
	if e != nil {
		return e
	}
	for _, k := range []string{"receipt_id", "gate_receipt_ids_sha256", "binding_snapshot_sha256"} {
		if merge[k] != review[k] {
			return errors.New("merge binding changed")
		}
	}
	if merge["worktree_sync_status"] != "synced" || merge["reviewed_candidate_sha"] != complete["head"] || merge["expected_merge_commit_oid"] != merge["merged_commit_sha"] || r.git("rev-parse", "main") != merge["merged_commit_sha"] ||
		r.git("show", "-s", "--format=%P", "main") != text(merge["old_target_sha"])+" "+text(merge["reviewed_candidate_sha"]) ||
		r.git("diff", "--check", "main^1", "main") != "" || r.git("diff", "--name-only", "main^1", "main") != "cards.json" || !cards(r.git("show", "main:cards.json"), true) {
		return errors.New("merge tree, parent or content mismatch")
	}
	result["merge"] = merge
	return r.write("acceptance.json", result)
}
