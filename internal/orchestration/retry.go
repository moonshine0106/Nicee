package orchestration

import "encoding/json"

// The caller first reconciles writes with uncertain side effects. Only a
// verified clean worktree or a read-only attempt may enter retry planning.
type retry struct {
	Cause          string   `json:"cause"`
	Count          int      `json:"count"`
	Limit          int      `json:"limit"`
	Delay          *float64 `json:"delay"`
	MaxWait        float64  `json:"max_wait"`
	Blocked        bool     `json:"blocked"`
	Recovered      bool     `json:"recovered"`
	Review         bool     `json:"review"`
	QuotaExhausted bool     `json:"quota_exhausted"`
}

func decideRetry(raw json.RawMessage) (any, error) {
	var r retry
	if err := json.Unmarshal(raw, &r); err != nil {
		return nil, err
	}
	if r.Count < 0 {
		return nil, invalid
	}
	effect := "pause"
	switch r.Cause {
	case "interruption":
		if r.Count == 0 && !r.Recovered && !r.Blocked {
			effect = "retry"
		}
	case "cooldown", "rate_limit":
		// An existing reservation may wait at the limit. Starting a new
		// backoff consumes an additional retry and requires a spare slot.
		canWait := r.Delay != nil && *r.Delay >= 0 && *r.Delay <= r.MaxWait
		if r.Cause == "cooldown" {
			if !r.Blocked && canWait && r.Count <= r.Limit {
				effect = "wait"
			}
		} else if r.Review && r.QuotaExhausted {
			effect = "quota"
		} else if !r.Recovered && canWait && r.Count < r.Limit {
			effect = "wait"
		}
	default:
		return nil, invalid
	}
	return map[string]string{"action": effect}, nil
}
