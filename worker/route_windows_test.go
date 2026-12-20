package worker

import "testing"

func TestLiveDiscoveryRequiresProviderOptInAndPrefersOpenKodo(t *testing.T) {
	for _, optIn := range []string{"", "all"} {
		t.Run("providers_"+optIn, func(t *testing.T) {
			t.Setenv("NICE_MYGO_PROVIDERS", optIn)
			out := object{"models_catalog": []any{
				object{"provider": "codex", "native_model": "codex-test-model", "available": true},
				object{"provider": liveProvider, "native_model": liveModel, "available": true},
				object{"provider": liveProvider, "native_model": "deepseek-official/other", "available": true},
				object{"provider": "codex", "native_model": "test+fast", "available": true},
				object{"provider": "unknown", "native_model": "unknown-model", "available": true},
			}}
			filterLiveDiscovery(out)
			entries := out["models_catalog"].([]any)
			want := 1
			if optIn == "all" {
				want = 2
			}
			if len(entries) != want || asObject(entries[0])["native_model"] != liveModel || !liveModelAvailable(out) {
				t.Fatalf("unexpected model options: %v", entries)
			}
		})
	}
}

func TestLiveCompetitionRequiresExplicitConfirmation(t *testing.T) {
	graph := object{"delivery_mode": "competition"}
	called := false
	c := &Client{live: &liveSession{confirm: func(action, summary string) bool {
		called = true
		return action == "launch_competition" && summary != ""
	}}}
	t.Setenv("NICE_MYGO_PROVIDERS", "")
	if err := c.confirmLiveCompetition(graph, true); err == nil || called {
		t.Fatalf("disabled providers reached confirmation: %v", err)
	}
	t.Setenv("NICE_MYGO_PROVIDERS", "all")
	if err := c.confirmLiveCompetition(graph, false); err == nil || called {
		t.Fatalf("implicit competition reached confirmation: %v", err)
	}
	if err := c.confirmLiveCompetition(graph, true); err != nil || !called {
		t.Fatalf("explicit competition failed: %v", err)
	}
}
