package worker

import "testing"

func TestSubmittedWorkflowCannotRequestAutomaticDelivery(t *testing.T) {
	for _, mode := range []string{"auto_merge", "confirm", "", "competition"} {
		t.Run(mode, func(t *testing.T) {
			graph := object{"delivery_mode": mode}
			setLiveDelivery(graph)
			expected := "candidate"
			if mode == "competition" {
				expected = mode
			}
			if got := graph["delivery_mode"]; got != expected {
				t.Fatalf("delivery_mode = %q, want %q", got, expected)
			}
		})
	}
	graph := object{"delivery_mode": "auto_merge", "nodes": []any{object{"kind": "execute", "execution_mode": "modify_code"}, object{"kind": "review", "review_target": "candidate_diff"}}}
	setLiveDelivery(graph)
	if graph["delivery_mode"] != "confirm" {
		t.Fatal("reviewed changes require explicit confirmation")
	}
}
