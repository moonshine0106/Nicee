package engine

import (
	"os"
	"path/filepath"
	"testing"

	"nice.studio/mygo/internal/approval"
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
	if !needsBrowser([]approval.Gate{approval.NewGate(0, "gate_0", []string{"nice:check-web"})}, Obj{"files_changed_json": `["a.js"]`}) {
		t.Fatal("explicit web check required")
	}
}

func TestGateRecordCompatibility(t *testing.T) {
	const args = `["go","test","<&>中文"]`
	expected := digest(`[{"gate_index":0,"gate_name":"gate_0","argv":` + args + `}]`)
	legacy := Obj{"gate_index": 0, "gate_name": "gate_0", "argv": []string{"go", "test", "<&>中文"}, "argv_json": args, "argv_sha256": digest(args)}
	gates, hash, err := normalizeGates([]any{legacy})
	if err != nil || hash != expected || jsonText(gates) != jsonText([]Obj{legacy}) {
		t.Fatal(hash, err)
	}
	if parsed, ok := approval.ParseGates(jsonText(gates), hash); !ok || len(parsed) != 1 || parsed[0].JSON != args {
		t.Fatal(parsed)
	}
	for k, v := range (Obj{"extra": true, "argv_json": "[]", "argv_sha256": "", "gate_index": 1, "argv": []any{"go", nil}}) {
		old := legacy[k]
		legacy[k] = v
		if _, ok := approval.ParseGates(jsonText([]Obj{legacy}), hash); ok {
			t.Fatalf("accepted modified %s", k)
		}
		if old == nil {
			delete(legacy, k)
		} else {
			legacy[k] = old
		}
	}
}
