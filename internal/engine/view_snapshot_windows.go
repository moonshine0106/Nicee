package engine

import (
	"fmt"
	"strings"

	"nice.studio/mygo/internal/storedb"
)

// Live commands use Server; a view reads through one SELECT-only transaction.
// Neither path caches evidence or reuses a renderer-provided decision.
type viewQueries interface {
	rows(string, ...any) ([]Obj, error)
	one(string, ...any) (Obj, error)
}

type snapshotQueries struct{ storedb.Reader }

func (q snapshotQueries) rows(sql string, args ...any) ([]Obj, error) {
	r, err := q.Query(sql, args...)
	if err != nil {
		return nil, err
	}
	return r.Maps(), nil
}
func (q snapshotQueries) one(sql string, args ...any) (Obj, error) {
	rows, err := q.rows(sql, args...)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	return rows[0], nil
}

// Do not call back into Server database methods, prompt locks or IPC here.
func (s *Server) readView(fn func(viewQueries) error) error {
	s.dbMu.Lock()
	defer s.dbMu.Unlock()
	return s.db.ReadTx(func(reader storedb.Reader) error { return fn(snapshotQueries{reader}) })
}

type candidateEvidence struct {
	gates, reviews, authorizations []Obj
	web, ready                     Obj
}

type detailSnapshot struct {
	seq                                                              string
	mission, run, notice, billing                                    Obj
	nodes, requirements, candidates, queue, events, approvals, steps []Obj
	evidence                                                         map[string]*candidateEvidence
}

func (s *Server) readDetail(q viewQueries, mid string, since, limit int, history bool) (detailSnapshot, error) {
	d := detailSnapshot{seq: fmt.Sprint(s.viewSeq.Add(1)), billing: Obj{}}
	var err error
	if d.mission, err = s.readMission(q, mid); err != nil {
		return d, err
	}
	if d.run, err = q.one("SELECT * FROM workflow_runs WHERE mission_id=?", mid); err != nil {
		return d, err
	}
	if d.run != nil {
		if d.nodes, err = q.rows("SELECT * FROM workflow_node_runs WHERE mission_id=? ORDER BY attempt_no,rowid", mid); err != nil {
			return d, err
		}
		if d.run["status"] == "queued" {
			if after := str(decode(str(d.run["snapshot_json"]))["after"]); after != "" {
				if d.queue, err = q.rows(queueSelect+" AND w.mission_id IN (?,?)", s.common, mid, after); err != nil {
					return d, err
				}
			}
		}
		if d.requirements, err = q.rows("SELECT seq,node_id,attempt_no,request FROM workflow_requirements WHERE mission_id=? ORDER BY seq", mid); err != nil {
			return d, err
		}
		if d.candidates, err = q.rows("SELECT * FROM workflow_candidates WHERE mission_id=? ORDER BY created_at,rowid", mid); err != nil {
			return d, err
		}
		if len(d.candidates) > 0 {
			if err = d.readEvidence(q, mid, s.branch); err != nil {
				return d, err
			}
		}
	} else {
		legacy, e := q.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mission_steps'")
		if e != nil {
			return d, e
		}
		if legacy != nil {
			d.steps, _ = q.rows("SELECT step_id,stage,round_no,provider,native_model,reasoning_level,status,started_at,ended_at FROM mission_steps WHERE mission_id=? ORDER BY rowid", mid)
		}
	}
	if d.events, err = q.rows("SELECT * FROM mission_events WHERE mission_id=? AND seq>? ORDER BY seq LIMIT ?", mid, since, limit); err != nil {
		return d, err
	}
	d.notice, err = q.one(`SELECT CASE WHEN status='pending' THEN 'expired' ELSE status END AS status,substr(summary,1,200) AS summary
 FROM approvals WHERE mission_id=? AND mission_generation=? AND (status IN ('timeout','expired')
 OR (status='pending' AND deadline_at<?) OR (status='cancelled' AND decided_by='cancellation_guard'))
 ORDER BY created_at DESC,rowid DESC LIMIT 1`, mid, d.mission["owner_generation"], now())
	if err != nil {
		return d, err
	}
	if history {
		if d.approvals, err = q.rows("SELECT * FROM approvals WHERE mission_id=? ORDER BY created_at DESC", mid); err != nil {
			return d, err
		}
	}
	err = viewBilling(q, mid, d.billing, viewTerminal(d.mission["status"]))
	return d, err
}

func (d *detailSnapshot) readEvidence(q viewQueries, mid, branch string) error {
	d.evidence = make(map[string]*candidateEvidence, len(d.candidates))
	ids := make([]any, len(d.candidates))
	for i, c := range d.candidates {
		cid := str(c["candidate_id"])
		ids[i] = cid
		d.evidence[cid] = &candidateEvidence{}
	}
	for _, query := range []struct {
		sql string
		add func(*candidateEvidence, Obj)
	}{
		{`SELECT * FROM workflow_candidate_gates WHERE mission_id=? AND candidate_id IN (%s) ORDER BY gate_index,created_at,rowid`,
			func(e *candidateEvidence, r Obj) { e.gates = append(e.gates, r) }},
		{`SELECT w.* FROM workflow_web_checks w JOIN workflow_candidates c USING(candidate_id)
    WHERE c.mission_id=? AND c.candidate_id IN (%s) AND w.head_sha=c.candidate_head_sha`,
			func(e *candidateEvidence, r Obj) { e.web = r }},
		{`SELECT r.*,t.verdict_raw,t.diff_truncated FROM workflow_candidate_reviews r LEFT JOIN review_receipts t USING(receipt_id)
    WHERE r.mission_id=? AND r.candidate_id IN (%s) ORDER BY r.created_at,r.rowid`,
			func(e *candidateEvidence, r Obj) { e.reviews = append(e.reviews, r) }},
		{`SELECT * FROM workflow_merge_authorizations WHERE mission_id=? AND candidate_id IN (%s) ORDER BY created_at,rowid`,
			func(e *candidateEvidence, r Obj) { e.authorizations = append(e.authorizations, r) }},
	} {
		// Keep SQLite limits intact. Retry large evidence batches at a smaller size.
		for start, size := 0, 32; start < len(ids); {
			batch := ids[start:min(start+size, len(ids))]
			sql := fmt.Sprintf(query.sql, strings.Repeat("?,", len(batch)-1)+"?")
			rows, err := q.rows(sql, append([]any{mid}, batch...)...)
			if err != nil {
				if len(batch) > 1 && storedb.IsTooLarge(err) {
					size = len(batch) / 2
					continue
				}
				return err
			}
			for _, row := range rows {
				query.add(d.evidence[str(row["candidate_id"])], row)
			}
			start += len(batch)
		}
	}
	// A merge receipt is usable only for a completed mission and workflow.
	// Keep the same check in the live authorization query.
	if d.mission["status"] != "completed" || d.run["status"] != "completed" {
		return nil
	}
	for _, c := range d.candidates {
		if protectedAuthorized(c) && (c["status"] == "active" || c["status"] == "ready_to_merge") {
			cid := str(c["candidate_id"])
			d.evidence[cid].ready = readMergeSnapshot(q, branch, mid, cid)
		}
	}
	return nil
}
