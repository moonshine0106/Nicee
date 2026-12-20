package missiondb

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"path/filepath"
	"strconv"
	"strings"
)

type record = map[string]any
type totals struct {
	calls, timed, measured, estimated int64
	duration                          float64
	observed, estimate                int64
}

func (b *totals) add(r row, seconds float64) {
	calls := r.integer(4)
	b.calls += calls
	b.timed += r.integer(5)
	b.duration += seconds
	if !r.isNull(7) {
		b.measured += calls
		b.observed += r.integer(7)
	}
	if !r.isNull(8) {
		b.estimated += calls
		b.estimate += r.integer(8)
	}
}

func (b *totals) export() record {
	view := record{"calls": b.calls, "timed": b.timed, "duration_s": b.duration,
		"measured": b.measured, "estimated": b.estimated, "measured_tokens": nil, "estimated_tokens": nil}
	if b.measured != 0 {
		view["measured_tokens"] = b.observed
	}
	if b.estimated != 0 {
		view["estimated_tokens"] = b.estimate
	}
	return view
}

// One snapshot covers the selected task and its parent chain, sibling branches,
// retries and standalone planning calls. UNION also stops a malformed parent cycle.
const billQuery = `
WITH RECURSIVE selected(id,common,branch) AS (
  SELECT mission_id,repo_common_dir,target_branch FROM missions
  WHERE mission_id=? AND repo_root=? AND repo_common_dir=? AND status!='planner_scope'
), lineage(mid) AS (
  SELECT id FROM selected
  UNION
  SELECT m.mission_id FROM lineage l JOIN workflow_runs w ON w.mission_id=l.mid
  JOIN missions m ON m.mission_id=CASE WHEN json_valid(w.snapshot_json)
                 THEN json_extract(w.snapshot_json,'$.parent_mission_id') END
  JOIN selected s ON m.repo_common_dir=s.common AND m.target_branch=s.branch
  WHERE m.status!='planner_scope'
)
SELECT m.mission_id, m.status='planner_scope', m.mission_id IN (SELECT mid FROM lineage), t.provider,
       count(t.id),count(CASE WHEN t.duration_s>0 THEN 1 END),
       CAST(sum(CASE WHEN t.duration_s>0 THEN t.duration_s ELSE 0 END) AS TEXT),
       sum(CASE WHEN t.usage_observation='observed' THEN t.total_tokens END),
       sum(CASE WHEN t.usage_observation='estimated' THEN t.total_tokens END)
FROM selected s JOIN missions m ON m.repo_common_dir=s.common
LEFT JOIN node_telemetry t ON t.mission_id=m.mission_id
GROUP BY m.mission_id,t.provider,t.usage_observation,t.total_tokens IS NULL
ORDER BY m.mission_id,t.provider`

func Bill(root, repo, common, hash, id string) (record, error) {
	sum := sha256.Sum256([]byte(common))
	if common == "" || repo == "" || hash != hex.EncodeToString(sum[:]) || strings.TrimSpace(id) == "" {
		return nil, errors.New("invalid bound workspace")
	}
	db, err := open(root, filepath.Join(root, hash[:24], "nice.db"), false, 1200)
	if err != nil {
		return nil, err
	}
	defer db.close()
	var current, project, chain totals
	providers := map[string]*totals{}
	order := []string{}
	var planning int64
	var tasks, parents, covered, parentsCovered int
	var prev string
	var seen, found bool
	err = db.query(billQuery, func(r row) error {
		mid, provider := r.text(0), r.text(3)
		seconds, err := strconv.ParseFloat(r.text(6), 64)
		if err != nil {
			return err
		}
		project.add(r, seconds)
		if r.integer(4) > 0 {
			if providers[provider] == nil {
				providers[provider] = new(totals)
				order = append(order, provider)
			}
			providers[provider].add(r, seconds)
		}
		if r.integer(1) != 0 {
			planning += r.integer(4)
			return nil
		}
		related := r.integer(2) != 0
		if mid != prev {
			tasks++
			if related {
				parents++
			}
			prev, seen = mid, false
		}
		if !seen && r.integer(4) > 0 {
			covered++
			if related {
				parentsCovered++
			}
			seen = true
		}
		if mid == id {
			found = true
			current.add(r, seconds)
		}
		if related {
			chain.add(r, seconds)
		}
		return nil
	}, id, repo, common)
	if err != nil {
		return nil, err
	}
	if !found {
		return nil, errors.New("mission not in bound workspace")
	}
	pv, lv := project.export(), chain.export()
	pv["tasks"], pv["covered"] = tasks, covered
	lv["tasks"], lv["covered"] = parents, parentsCovered
	rows := make([]record, 0, len(order))
	for _, name := range order {
		x := providers[name].export()
		x["provider"] = name
		rows = append(rows, x)
	}
	return record{"mission_id": id, "current": current.export(), "lineage": lv, "project": pv, "providers": rows, "planning_calls": planning}, nil
}
