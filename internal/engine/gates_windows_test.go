package engine

import (
	"os"
	"path/filepath"
	"testing"
)

func TestGateToolIsolation(t *testing.T) {
	root := t.TempDir()
	tool := filepath.Join(root, "tools", "go.exe")
	t.Setenv("NICE_GATE_GO", tool)
	t.Setenv("NICE_GATE_UNKNOWN", filepath.Join(root, "unknown.exe"))
	if err := os.WriteFile(filepath.Join(root, "go.mod"), []byte("module example"), 0600); err != nil {
		t.Fatal(err)
	}
	if gateTool("Go.EXE") != tool || gateTool("unknown") != "unknown" || detectGates(root)[0].([]string)[0] != tool {
		t.Fatal("untrusted or missing tool")
	}
	for _, invalid := range []string{`..\go.exe`, `\\host\share\go.exe`, filepath.Join(root, "unexpected.exe")} {
		t.Setenv("NICE_GATE_GO", invalid)
		if gateTool("go") != "go" {
			t.Fatal(invalid)
		}
	}
}
func TestGateBrowserRequiredForCustomChecks(t *testing.T) {
	for _, row := range []struct {
		files string
		want  bool
	}{
		{`["assets/a.HTML"]`, true}, {`["old.htm"]`, true}, {`["index.html.bak"]`, false}, {`["cards.json"]`, false}, {"malformed", true},
	} {
		if needsBrowser(nil, Obj{"files_changed_json": row.files}) != row.want {
			t.Fatal(row.files)
		}
	}
	if !needsBrowser([]Obj{{"argv": []string{"nice:check-web"}}}, Obj{"files_changed_json": `["a.js"]`}) {
		t.Fatal("explicit web check required")
	}
}
