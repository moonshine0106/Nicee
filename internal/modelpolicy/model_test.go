package modelpolicy

import (
	"strings"
	"testing"
)

func TestWorkflowModel(t *testing.T) {
	t.Setenv("NICE_MYGO_PROVIDERS", "all")
	for id, want := range map[string]bool{"_v1": true, OpenKodo: true, strings.Repeat("a", 128): true, strings.Repeat("a", 129): false, "-x": false, "a+b": false, "a@b": false} {
		if WorkflowID(id) != want {
			t.Errorf("wrong format decision for %q", id)
		}
	}
	if !Allowed(DSH, OpenKodo) || Allowed(DSH, "other") || Allowed("opencode", OpenKodo) || !Allowed("codex", "test") {
		t.Error("provider restrictions")
	}
	t.Setenv("NICE_MYGO_PROVIDERS", "")
	if Allowed("codex", "test") {
		t.Error("disabled provider")
	}
}
