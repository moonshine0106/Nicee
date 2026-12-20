package worker

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// Production components only. No WebView, model discovery, external workspace
// or pre-existing database is involved. The second run must reclaim the lock.
func TestPackagedSupervisor(t *testing.T) {
	backend := os.Getenv("NICE_TEST_BACKEND")
	if backend == "" {
		t.Skip("point NICE_TEST_BACKEND at an unpacked package")
	}
	t.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	base := t.TempDir()
	state := filepath.Join(base, "用户数据")
	for n := 0; n < 2; n++ {
		c, err := NewLive(backend, state, nil, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		if filepath.Base(c.process.Path) != "nice-supervisor.exe" {
			t.Fatal(c.process.Path)
		}
		hello, err := c.request("ping", object{}, 12*time.Second)
		if err != nil || hello["pong"] != true || hello["protocol_version"] != float64(2) || hello["runtime"] != "go" {
			t.Fatalf("handshake: %v %v", hello, err)
		}
		if stats, ok := hello["go_decisions"].(map[string]any); !ok || len(stats) != 0 {
			t.Fatalf("expected an idle Go scheduler at startup: %v", hello["go_decisions"])
		}
		if _, err = c.discoverLive(nil, true); err == nil {
			t.Fatal("offline discovery enabled")
		}
		c.Close()
		if c.process.ProcessState == nil || !c.process.ProcessState.Success() {
			t.Fatalf("unexpected exit: %v", c.process.ProcessState)
		}
		if files, err := filepath.Glob(filepath.Join(state, "worker-tmp-*")); err != nil || len(files) != 0 {
			t.Fatalf("scratch: %v %v", files, err)
		}
	}
}
