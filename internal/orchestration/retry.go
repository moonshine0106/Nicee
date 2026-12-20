package orchestration

// The caller first reconciles writes with uncertain side effects. Only a
// verified clean worktree or a read-only attempt may enter retry planning.
type Retry struct {
	Cause                                      string
	Count, Limit                               int
	Delay                                      *float64
	MaxWait                                    float64
	Blocked, Recovered, Review, QuotaExhausted bool
}

func (r Retry) Action() (string, error) {
	if r.Count < 0 {
		return "", invalid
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
		return "", invalid
	}
	return effect, nil
}
