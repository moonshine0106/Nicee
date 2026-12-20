package missiondb

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"path/filepath"
	"strings"
)

type record = map[string]any
type totals struct {
	calls, timed, measured, estimated int64
	duration                          float64
	observed, estimate                int64
}

func (b *totals) add(r []any) {
	calls := r[4].(int64)
	b.calls += calls
	b.timed += r[5].(int64)
	b.duration += r[6].(float64)
	if v, ok := r[7].(int64); ok {
		b.measured += calls
		b.observed += v
	}
	if v, ok := r[8].(int64); ok {
		b.estimated += calls
		b.estimate += v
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
SELECT m.mission_id, m.status IS 'planner_scope', coalesce(m.mission_id IN (SELECT mid FROM lineage),0), t.provider,
       count(t.id),count(CASE WHEN t.duration_s>0 THEN 1 END),
       CAST(sum(CASE WHEN t.duration_s>0 THEN t.duration_s ELSE 0 END) AS REAL),
       CAST(sum(CASE WHEN t.usage_observation='observed' THEN t.total_tokens END) AS INTEGER),
       CAST(sum(CASE WHEN t.usage_observation='estimated' THEN t.total_tokens END) AS INTEGER)
FROM selected s JOIN missions m ON m.repo_common_dir=s.common
LEFT JOIN node_telemetry t ON t.mission_id=m.mission_id
GROUP BY m.mission_id,t.provider,t.usage_observation,t.total_tokens IS NULL
ORDER BY m.mission_id,t.provider`

func Bill(root, repo, common, hash, id string) (record, error) {
	sum := sha256.Sum256([]byte(common))
	if common == "" || repo == "" || hash != hex.EncodeToString(sum[:]) || strings.TrimSpace(id) == "" || strings.ContainsRune(id, 0) {
		return nil, errors.New("invalid bound workspace")
	}
	db, err := open(root, filepath.Join(root, hash[:24], "nice.db"), false, 1200)
	if err != nil {
		return nil, err
	}
	defer db.Close()
	var current, project, chain totals
	providers := map[string]*totals{}
	order := []string{}
	var planning int64
	var tasks, parents, covered, parentsCovered int
	var prev string
	var seen, found bool
	err = db.Each(billQuery, func(r []any) error {
		mid, _ := r[0].(string)
		provider, _ := r[3].(string)
		if len(mid) > 1<<20 || len(provider) > 1<<20 {
			return errors.New("invalid billing identifiers")
		}
		project.add(r)
		if r[4].(int64) > 0 {
			if providers[provider] == nil {
				providers[provider] = new(totals)
				order = append(order, provider)
			}
			providers[provider].add(r)
		}
		if r[1].(int64) != 0 {
			planning += r[4].(int64)
			return nil
		}
		related := r[2].(int64) != 0
		if mid != prev {
			tasks++
			if related {
				parents++
			}
			prev, seen = mid, false
		}
		if !seen && r[4].(int64) > 0 {
			covered++
			if related {
				parentsCovered++
			}
			seen = true
		}
		if mid == id {
			found = true
			current.add(r)
		}
		if related {
			chain.add(r)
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
