package engine

import (
	"slices"
	"sort"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/queue"
)

func viewArrays(row Obj, keys ...string) {
	for _, key := range keys {
		row[key] = viewArray(row[key+"_json"])
		delete(row, key+"_json")
	}
}
func viewBools(row Obj, keys ...string) {
	for _, key := range keys {
		row[key] = viewFlag(row[key])
	}
}
func (d *detailSnapshot) viewRun(m, run, snap Obj) error {
	mid := str(m["mission_id"])
	nodes := d.nodes
	delete(run, "snapshot_json")
	graph := obj(snap["workflow"])
	run["snapshot"] = graph
	run["delivery_mode"] = graph["delivery_mode"]
	run["target_branch"] = m["target_branch"]
	run["base_commit_sha"] = m["base_commit_sha"]
	for _, k := range []string{"parent_mission_id", "inputs", "iteration", "dependency"} {
		run[k] = snap[k]
	}
	if run["status"] == "queued" && str(snap["after"]) != "" {
		rows := d.queue
		q, e := queue.FromRows(rows)
		if e != nil {
			return e
		}
		q.ID = mid
		run["dependency"], e = q.Dependency()
		if e != nil {
			return e
		}
	}
	delete(obj(run["iteration"]), "template")
	run["change_targets"] = viewArray(snap["change_targets"])
	run["gate_mode"] = viewText(snap["gate_mode"], "local")
	run["gate_source"] = viewText(snap["gate_source"], "manual")
	viewArrays(run, "gate_commands")
	req := d.requirements
	run["requirements"] = viewEmpty(req)
	caps := obj(snap["rework_limits"])
	if len(caps) == 0 {
		caps = Obj{"review": 2, "candidate": 2, "test": 2, "total": 3}
	}
	book := Obj{"review": 0, "test": 0, "manual": 0, "bootstrap": 0, "timeout": 0, "limits": caps}
	entries := []Obj{}
	inputs := obj(run["inputs"])
	for _, n := range nodes {
		text := str(n["output_text"])
		count := utf8.RuneCountInString(text)
		limit := max(512, min(8000, 180000/max(1, len(nodes))))
		n["output_char_count"] = count
		n["output_truncated"] = count > limit
		n["output_text"] = viewClip(text, limit)
		n["conflict_info"] = decode(str(n["conflict_info_json"]))
		delete(n, "conflict_info_json")
		if obj(n["conflict_info"])["review_timeout_retry"] == true {
			book["timeout"] = num(book["timeout"]) + 1
		}
		output := decode(str(n["output_json"]))
		if n["node_id"] == inputs["reader"] {
			if n["status"] == "completed" {
				inputs["summary"] = viewClip(viewText(output["attachment_summary"], viewText(decode(text)["attachment_summary"], viewText(output["summary"], text))), 1800)
			} else if n["error_message"] != nil {
				inputs["error"] = n["error_message"]
			}
		}
		if len(str(n["output_json"])) > 8192 {
			output = clipNodeOutput(n, output, 512, true)
		}
		n["output_json"] = output
		viewArrays(n, "input_sources", "parent_candidate_ids")
		sources := viewArray(n["input_sources"])
		for _, source := range sources {
			src := obj(source)
			if src == nil {
				continue
			}
			delete(src, "planned_requirements")
			if content := str(src["output_text"]); content != "" {
				src["output_char_count"] = utf8.RuneCountInString(content)
				src["output_truncated"] = true
			}
			delete(src, "output_text")
		}
		info := obj(n["conflict_info"])
		if kind := str(info["dispatch_kind"]); (kind == "test" || kind == "review" || kind == "manual") && num(n["attempt_no"]) > 1 && n["started_at"] != nil {
			book[kind] = num(book[kind]) + 1
			entries = append(entries, Obj{"id": n["id"], "kind": kind, "reason": viewClip(str(info["feedback"]), 400)})
		} else if len(sources) > 0 && num(n["attempt_no"]) > 1 {
			src := obj(sources[len(sources)-1])
			kind := str(src["dispatch_kind"])
			if kind == "" {
				switch src["kind"] {
				case "review_feedback":
					kind = "review"
				case "gate_failure", "review_evidence":
					kind = "test"
				}
			} else if src["dispatched"] != true || num(src["dispatch_attempt"]) != num(n["attempt_no"]) {
				continue
			}
			switch kind {
			case "review", "test", "bootstrap", "manual":
				book[kind] = num(book[kind]) + 1
				entries = append(entries, Obj{"id": n["id"], "kind": kind, "reason": viewClip(str(src["summary"]), 400), "source": src["source_node_id"]})
			}
		}
	}
	book["total"] = num(book["review"]) + num(book["test"])
	book["entries"] = entries
	run["rework"] = book
	run["nodes"] = viewEmpty(nodes)
	candidates := d.candidates
	eligible := []string{}
	for _, n := range nodes {
		if provider := str(n["provider"]); n["kind"] == "review" && provider != "" && !slices.Contains(eligible, provider) {
			eligible = append(eligible, provider)
		}
	}
	for _, c := range candidates {
		c["eligible_reviewer_providers"] = eligible
		d.evidence[str(c["candidate_id"])].viewCandidate(c, run, snap, m, nodes, req)
	}
	run["candidates"] = viewEmpty(candidates)
	return nil
}

func legacyProtected(c Obj) bool {
	paths := map[string]bool{}
	for _, v := range viewArray(c["protected_paths_touched"]) {
		p := strings.ReplaceAll(str(v), "\\", "/")
		for strings.HasPrefix(p, "./") {
			p = p[2:]
		}
		paths[p] = true
	}
	if len(paths) == 0 {
		return true
	}
	names := make([]string, 0, len(paths))
	for k := range paths {
		names = append(names, k)
	}
	sort.Strings(names)
	terms := Obj{"protected_paths": names}
	for _, k := range []string{"mission_id", "candidate_id", "candidate_head_sha", "target_base_commit_sha"} {
		terms[k] = c[k]
	}
	return c["protected_auth_sha256"] == digest(approval.CanonicalJSON(terms))
}

func viewStripImages(v any) {
	switch x := v.(type) {
	case Obj:
		for k, value := range x {
			key := strings.ToLower(k)
			if (key == "screenshot" && value == true) || ((key == "image_sha256" || key == "before_image_sha256") && len(str(value)) == 64 && commitID.MatchString(str(value))) {
				continue
			}
			if strings.Contains(key, "image") || strings.Contains(key, "screenshot") || strings.Contains(key, "base64") || strings.HasPrefix(str(value), "data:image/") {
				delete(x, k)
			} else {
				viewStripImages(value)
			}
		}
	case []any:
		for _, item := range x {
			viewStripImages(item)
		}
	}
}

func (e *candidateEvidence) viewCandidate(c, run, snap, m Obj, nodes, req []Obj) {
	authorized := protectedAuthorized(c)
	viewArrays(c, "files_changed", "protected_paths_touched", "contributing_providers", "parent_candidate_ids")
	viewBools(c, "has_code_changes", "is_high_risk")
	historical := c["status"] == "merged" || c["status"] == "superseded"
	c["protected_authorized"] = c["status"] != "rejected" && (authorized || historical && legacyProtected(c))
	gates := e.gates
	current := map[int]Obj{}
	expectedHash := viewText(c["gate_commands_sha256"], str(run["gate_commands_sha256"]))
	for _, g := range gates {
		viewBools(g, "passed", "worktree_clean_after", "sandbox_enforced", "network_isolated")
		viewArrays(g, "argv")
		if g["status"] == "valid" && g["candidate_head_sha"] == c["candidate_head_sha"] && g["gate_commands_sha256"] == expectedHash {
			current[num(g["gate_index"])] = g
		}
	}
	cmds := viewArray(run["gate_commands"])
	if expectedHash != run["gate_commands_sha256"] {
		cmds = viewArray(c["gate_commands_json"])
	}
	passed := len(current) == len(cmds) && len(cmds) > 0
	keys := []string{}
	idx := []int{}
	for index := range current {
		idx = append(idx, index)
	}
	sort.Ints(idx)
	for _, index := range idx {
		g := current[index]
		keys = append(keys, str(g["gate_evidence_id"]))
		if index < 0 || index >= len(cmds) || g["passed"] != true || g["worktree_clean_after"] != true || g["argv_sha256"] != obj(cmds[index])["argv_sha256"] {
			passed = false
			c["gate_failure"] = Obj{"error_code": "L2_GATE_FAILED", "category": "test_failure", "reason": "gate_failed", "summary": "此版本未通过自动验收。"}
		}
	}
	c["gates"] = viewEmpty(gates)
	c["gates_configured"] = len(cmds) > 0
	gateSHA := digest(jsonText(keys))
	var web Obj
	if e.web != nil && e.web["head_sha"] == c["candidate_head_sha"] && e.web["gates_sha"] == gateSHA {
		web = decode(str(e.web["report_json"]))
	}
	viewStripImages(web)
	if len(web) > 0 && web["status"] != "skip" {
		c["web"] = web
		if web["status"] != "passed" {
			passed = false
			c["gate_failure"] = Obj{"error_code": "WEB_ACCEPTANCE_FAILED", "category": "test_failure", "reason": "web_check", "summary": "网页验收未通过。"}
		}
		if len(cmds) == 0 && web["status"] == "passed" {
			passed = true
		}
	}
	c["gates_passed"] = passed && c["protected_authorized"] == true
	reviews := e.reviews
	providers := map[string]bool{}
	for _, v := range viewArray(c["contributing_providers"]) {
		providers[str(v)] = true
	}
	var evidence Obj
	for _, r := range reviews {
		raw := str(r["verdict_raw"])
		delete(r, "verdict_raw")
		rv := decode(raw)
		r["verdict_summary"] = viewClip(viewText(rv["summary"], raw), 600)
		viewBools(r, "diff_truncated", "full_diff_reviewed")
		r["same_provider_review"] = providers[str(r["reviewer_provider"])]
		for _, key := range []string{"blocking_issues", "suggestions", "unverified", "resolved_ids"} {
			list := []string{}
			for _, item := range viewArray(rv[key]) {
				value := str(item)
				if obj(item) != nil {
					issue := obj(item)
					value = viewText(issue["title"], viewText(issue["issue"], str(issue["requirement"])))
				}
				if value != "" {
					list = append(list, viewClip(value, 400))
				}
				if len(list) >= 20 {
					break
				}
			}
			r[key] = list
		}
		if r["status"] == "valid" && r["candidate_head_sha"] == c["candidate_head_sha"] && r["gate_receipt_ids_sha256"] == gateSHA && r["diff_sha256"] == c["diff_sha256"] {
			evidence = rv
			c["same_provider_review"] = r["same_provider_review"]
			c["diff_truncated"] = r["diff_truncated"]
		}
	}
	c["reviews"] = viewEmpty(reviews)
	c["acceptance"] = viewAcceptance(snap, m, nodes, req, evidence, web)
	auths := e.authorizations
	flight := false
	for _, a := range auths {
		viewBools(a, "cas_failed_explicitly")
		flight = flight || a["status"] == "executing_git" || a["status"] == "ref_landed"
	}
	c["merge_authorizations"] = viewEmpty(auths)
	c["has_inflight_merge"] = flight
	var ready Obj
	if authorized && !flight && (c["status"] == "active" || c["status"] == "ready_to_merge") {
		ready = e.ready
	}
	c["pending_merge_confirmation"] = ready
	c["ready_to_merge"] = len(ready) > 0
	if len(ready) > 0 {
		c["gates_passed"] = true
		delete(c, "gate_failure")
	}
}
