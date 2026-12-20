package engine

import "strings"

func viewRequirement(text string) string {
	text = strings.Join(strings.Fields(text), " ")
	if len([]rune(text)) > 480 {
		text = viewClip(text, 458) + "… [" + digest(text)[:16] + "]"
	}
	return text
}

func viewAcceptance(snap, m Obj, nodes, req []Obj, evidence, web Obj) []Obj {
	rows := []Obj{}
	byName := map[string]Obj{}
	add := func(text, source string) Obj {
		text = viewRequirement(text)
		if text == "" {
			return nil
		}
		if row := byName[text]; row != nil {
			return row
		}
		row := Obj{"id": "acceptance-" + digest(text)[:16], "requirement": text, "status": "unverified", "source": source, "evidence": "", "verification": ""}
		rows = append(rows, row)
		byName[text] = row
		return row
	}
	for _, n := range nodes {
		if n["kind"] != "plan" {
			continue
		}
		for _, c := range viewArray(obj(n["output_json"])["acceptance_criteria"]) {
			if item := obj(c); item != nil {
				c = item["requirement"]
			}
			add(str(c), "plan")
		}
	}
	iteration := obj(snap["iteration"])
	for _, item := range viewArray(iteration["new_requirements"]) {
		add(str(obj(item)["requirement"]), "user")
	}
	if len(rows) == 0 {
		add(viewText(snap["wish_text"], str(m["goal"])), "user")
	}
	for _, r := range req {
		add(str(r["request"]), "user")
	}
	for _, raw := range viewArray(iteration["requirements"]) {
		prev := obj(raw)
		if r := add(str(prev["requirement"]), "user"); r != nil {
			r["policy"] = prev["policy"]
			r["previous_status"] = prev["previous_status"]
		}
	}
	for _, raw := range viewArray(evidence["acceptance_results"]) {
		item := obj(raw)
		r := byName[viewRequirement(str(item["requirement"]))]
		if r == nil || r["policy"] == "retired" {
			continue
		}
		status := item["status"]
		if status != "passed" && status != "failed" && status != "unverified" {
			continue
		}
		if status == "passed" && (str(item["evidence"]) == "" || str(item["verification"]) == "") {
			status = "unverified"
		}
		if r["status"] == "failed" {
			continue
		}
		r["source"] = "review"
		r["status"] = status
		r["evidence"] = viewClip(str(item["evidence"]), 600)
		r["verification"] = viewClip(str(item["verification"]), 400)
	}
	for _, raw := range viewArray(evidence["blocking_issues"]) {
		issue := obj(raw)
		text := str(raw)
		if issue != nil {
			text = viewText(issue["requirement"], str(issue["title"]))
		}
		if r := add(text, "review"); r != nil && r["policy"] != "retired" {
			r["status"] = "failed"
			r["source"] = "review"
			r["evidence"] = str(issue["evidence"])
			r["verification"] = str(issue["verification"])
		}
	}
	for _, raw := range viewArray(web["steps"]) {
		step := obj(raw)
		text := viewText(step["label"], str(step["description"]))
		if text == "" {
			continue
		}
		r := add(text, "web")
		if r == nil || r["status"] == "failed" || r["policy"] == "retired" {
			continue
		}
		if step["status"] == "passed" || step["status"] == "failed" {
			r["source"] = "web"
			r["status"] = step["status"]
			r["verification"] = text
			r["evidence"] = viewText(step["detail"], str(step["error"]))
		}
	}
	for _, r := range rows {
		if r["policy"] != nil {
			r["regression"] = r["policy"] == "keep" && r["previous_status"] == "passed" && r["status"] == "failed"
		}
	}
	return rows
}

func (s *Server) iterationHistory(m, snap, source, policies Obj) ([]Obj, error) {
	mid := str(m["mission_id"])
	nodes, err := s.rows("SELECT kind,output_json FROM workflow_node_runs WHERE mission_id=? AND kind='plan' ORDER BY rowid", mid)
	if err != nil {
		return nil, err
	}
	for _, n := range nodes {
		n["output_json"] = decode(str(n["output_json"]))
	}
	req, err := s.rows("SELECT request FROM workflow_requirements WHERE mission_id=? ORDER BY seq", mid)
	if err != nil {
		return nil, err
	}
	var review Obj
	receipt, err := s.one(`SELECT r.verdict_raw FROM workflow_candidates c JOIN workflow_candidate_reviews e USING(mission_id,candidate_id)
 JOIN review_receipts r USING(receipt_id) WHERE c.mission_id=? AND ((?='' AND c.status='merged') OR c.candidate_id=?)
 AND e.status='valid' AND e.candidate_head_sha=c.candidate_head_sha AND e.diff_sha256=c.diff_sha256
 AND r.candidate_head_sha=c.candidate_head_sha AND r.diff_sha256=c.diff_sha256 ORDER BY e.created_at DESC,e.rowid DESC LIMIT 1`,
		mid, str(source["candidate_id"]), str(source["candidate_id"]))
	if err != nil {
		return nil, err
	}
	if receipt != nil {
		review = decode(str(receipt["verdict_raw"]))
	}
	history := []Obj{}
	matched := 0
	for _, r := range viewAcceptance(snap, m, nodes, req, review, nil) {
		key := str(r["id"])
		policy := viewText(r["policy"], "keep")
		reason := "保留上一版要求。"
		kind := "keep"
		if policy == "retired" {
			kind = "retire"
			reason = "沿用上一版的废弃设置。"
		} else if policy == "flexible" {
			reason = "沿用上一版的可调整设置。"
		}
		item := Obj{"id": key, "requirement": r["requirement"], "policy": policy, "previous_status": r["status"], "recommendation": Obj{"kind": kind, "policy": policy, "reason": reason}}
		if chosen, ok := policies[key]; ok {
			if chosen != "keep" && chosen != "retired" && chosen != "flexible" {
				return nil, fail("INVALID_ARGS", "历史要求选择无效。")
			}
			matched++
			item["policy"] = chosen
		}
		history = append(history, item)
	}
	if matched != len(policies) {
		return nil, fail("ITERATION_CHANGED", "历史要求已更新，请重新选择。")
	}
	return history, nil
}
