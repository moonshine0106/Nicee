package main

import (
	"nice.studio/mygo/internal/winjob"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestFixture(t *testing.T) {
	if !cards(`{"minutes":27,"subject":"optics","done":true}`, true) || cards(`{"minutes":"27","subject":"optics","done":true}`, true) {
		t.Fatal("types")
	}
	p := map[string]int{"nice.exe": 1, "nice-supervisor.exe": 1, "nice-worker.exe": 1}
	if err := checkProcesses(p); err != nil {
		t.Fatal(err)
	}
	p["pythonw.exe"] = 1
	if checkProcesses(p) == nil {
		t.Fatal("python accepted")
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "trace.jsonl")
	if e := os.WriteFile(path, []byte("{\"step\":\"loaded\",\"data\":{\"mode\":\"goPlan\"}}\n{\"step\":\"complete\",\"data\":{\"id\":\"m\",\"runtime\":\"go\",\"checkpoint\":true}}\n"), 0600); e != nil {
		t.Fatal(e)
	}
	if _, err := trace(path, "goPlan"); err != nil {
		t.Fatal(err)
	}
	if _, err := trace(path, "goRead"); err == nil {
		t.Fatal("phase confusion")
	}
}
func TestJobSample(t *testing.T) {
	if os.Getenv("NICE_ACCEPT_TEST_CHILD") == "1" {
		time.Sleep(time.Second)
		return
	}
	exe, e := os.Executable()
	if e != nil {
		t.Fatal(e)
	}
	cmd := exec.Command(exe, "-test.run=^TestJobSample$")
	cmd.Env = append(os.Environ(), "NICE_ACCEPT_TEST_CHILD=1")
	job, e := winjob.Start(cmd)
	if e != nil {
		t.Fatal(e)
	}
	defer job.Close()
	seen := map[uint32]string{}
	e = observe(job, seen)
	_ = job.Terminate()
	_ = cmd.Wait()
	if e != nil || !job.WaitEmpty(time.Second) || seen[uint32(cmd.Process.Pid)] == "" {
		t.Fatal(e, seen)
	}
}
