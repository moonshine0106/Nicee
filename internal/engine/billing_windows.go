package engine

// SUM without COALESCE preserves the distinction between zero usage and an
// unavailable measurement. Keep observed and estimated calls separate.
func viewBilling(s viewQueries, mid string, bundle Obj, terminal bool) error {
	totals, err := s.one(`SELECT count(*) total_calls,count(*) FILTER (WHERE usage_observation='observed') observed_calls,
 count(*) FILTER (WHERE usage_observation='estimated') estimated_calls,count(*) FILTER (WHERE rate_limited=1) rate_limited_calls,
 round(coalesce(sum(duration_s),0),3) total_duration_s,sum(input_tokens) observed_input_tokens,
 sum(cached_input_tokens) observed_cached_input_tokens,sum(output_tokens) observed_output_tokens,
 sum(reasoning_tokens) observed_reasoning_tokens,sum(total_tokens) observed_total_tokens
 FROM node_telemetry WHERE mission_id=?`, mid)
	if err != nil {
		return err
	}
	calls, seen, est := num(totals["total_calls"]), num(totals["observed_calls"]), num(totals["estimated_calls"])
	totals["mission_id"] = mid
	totals["unknown_calls"] = calls - seen - est
	switch {
	case calls > 0 && seen == calls:
		totals["observation"] = "observed"
	case seen > 0:
		totals["observation"] = "partial"
	case est > 0:
		totals["observation"] = "estimated"
	default:
		totals["observation"] = "unknown"
	}
	providers, err := s.rows(`SELECT coalesce(nullif(provider,''),'unknown') provider,count(*) call_count,
 count(*) FILTER (WHERE usage_observation='observed') observed_call_count,
 count(*) FILTER (WHERE usage_observation='unknown') unknown_call_count,
 count(*) FILTER (WHERE duration_s>0) timed_call_count,count(*) FILTER (WHERE rate_limited=1) rate_limited_count,
 round(sum(duration_s),3) total_duration_s,sum(total_tokens) observed_total_tokens
 FROM node_telemetry WHERE mission_id=? GROUP BY 1`, mid)
	if err != nil {
		return err
	}
	totals["by_provider"] = viewEmpty(providers)
	if terminal {
		timing, e := s.one(`SELECT count(*) record_count,count(seconds) timed_count,sum(seconds) duration_s FROM (
      SELECT g.gate_id,max(CASE WHEN q.duration_s>0 THEN q.duration_s END) seconds FROM workflow_candidate_gates g
      JOIN workflow_candidates c USING(candidate_id,mission_id)
      LEFT JOIN quality_gates q ON q.gate_id=g.gate_id AND q.task_id='wfc_'||c.candidate_id
      AND q.commit_sha=g.candidate_head_sha AND q.commit_sha=c.candidate_head_sha
      WHERE g.mission_id=? GROUP BY g.gate_id)`, mid)
		if e != nil {
			return e
		}
		totals["gate_timing"] = timing
	}
	bundle["telemetry_summary"] = totals
	buckets, err := s.rows(`SELECT coalesce(nullif(provider,''),'unknown') provider,count(*) FILTER(WHERE status='reserved') reserved,
 count(*) FILTER(WHERE status='dispatched') dispatched,count(*) FILTER(WHERE status='settled') settled,
 count(*) FILTER(WHERE status='refunded') refunded,count(*) FILTER(WHERE status<>'refunded') effective_used
 FROM budget_reservations WHERE mission_id=? GROUP BY 1`, mid)
	if err != nil {
		return err
	}
	byProvider := Obj{}
	budget := Obj{"mission_id": mid, "by_provider": byProvider, "reserved_calls": 0, "dispatched_calls": 0, "settled_calls": 0, "refunded_calls": 0, "effective_used_calls": 0}
	for _, b := range buckets {
		byProvider[str(b["provider"])] = b
		delete(b, "provider")
		for k, v := range b {
			budget[k+"_calls"] = num(budget[k+"_calls"]) + num(v)
		}
	}
	bundle["budget_summary"] = budget
	quotas, err := s.rows(`SELECT provider,limit_id,plan_type,primary_used_percent,primary_window_mins,primary_resets_at,
 secondary_used_percent,secondary_window_mins,secondary_resets_at,ordinary_usage_allowed,rate_limit_reached_type,
 cooldown_until_epoch_s,observation,observed_at FROM (
 SELECT *,row_number() OVER (PARTITION BY provider,limit_id ORDER BY observed_at DESC,rowid DESC) rn
 FROM provider_quota_snapshots) WHERE rn=1 ORDER BY observed_at DESC LIMIT 200`)
	if err != nil {
		return err
	}
	for _, q := range quotas {
		if q["ordinary_usage_allowed"] != nil {
			viewBools(q, "ordinary_usage_allowed")
		}
	}
	bundle["provider_quotas"] = viewEmpty(quotas)
	return nil
}
