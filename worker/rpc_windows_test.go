package worker

import "testing"

func TestSubmittedWorkflowCannotRequestAutomaticDelivery(t *testing.T) {
	for _, mode := range []string{"auto_merge", "confirm", "", "competition"} {
		t.Run(mode, func(t *testing.T) {
			graph := object{"delivery_mode": mode}
			request := object{
				"workflow": graph, "workflow_source": "generated", "auto_route_mode": "template",
			}
			payload := object{}
			if err := (&Client{}).prepareDemoWorkflow(request, payload); err != nil {
				t.Fatal(err)
			}
			expected := "candidate"
			if mode == "competition" {
				expected = mode
			}
			if got := asObject(payload["workflow"])["delivery_mode"]; got != expected {
				t.Fatalf("delivery_mode = %q, want %q", got, expected)
			}
			if _, forwarded := payload["auto_route_mode"]; forwarded {
				t.Fatal("worker-side automatic routing must stay disabled")
			}
			if graph["delivery_mode"] != mode {
				t.Fatal("modified the renderer's workflow graph")
			}
		})
	}
}
