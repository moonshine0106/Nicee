// Command nice-accept drives only the disposable, instrumented Windows build.
// It is not a runtime dependency and is not included in the portable app.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"nice.studio/mygo/internal/winjob"
)

type obj = map[string]any
type run struct{ mode, exe, repo, profile, out string }

func (r run) live() bool { return r.mode == "goPlan" || r.mode == "goResume" }
func main() {
	var r run
	flag.StringVar(&r.exe, "exe", "", "instrumented Nice.exe")
	flag.StringVar(&r.mode, "mode", "", "goPlan, goResume, goMerge, goRead or inspect")
	flag.StringVar(&r.out, "out", "", "fresh phase log directory")
	flag.StringVar(&r.profile, "profile", "", "data root, required for inspect")
	flag.Parse()
	if e := r.drive(); e != nil {
		fmt.Fprintln(os.Stderr, "nice-accept:", e)
		os.Exit(1)
	}
	fmt.Println("PASS", r.mode, r.out)
}
func (r *run) prepare() error {
	if r.exe == "" || r.out == "" || !slices.Contains([]string{"goPlan", "goResume", "goMerge", "goRead", "inspect"}, r.mode) {
		return errors.New("expected -exe, -mode and -out")
	}
	if r.live() && os.Getenv("NICE_ALLOW_LIVE_MODELS") != "1" {
		return errors.New("live phase needs explicit NICE_ALLOW_LIVE_MODELS=1")
	}
	root, e := os.Getwd()
	if e != nil {
		return e
	}
	if _, e = os.Stat(filepath.Join(root, "bench", "live.js")); e != nil {
		return errors.New("run from the Nice MyGo source root")
	}
	if r.mode == "inspect" {
		if r.profile == "" {
			return errors.New("inspect requires a disposable -profile copy")
		}
	} else {
		root = filepath.Join(root, "validation", "096")
		if r.profile == "" {
			r.profile = filepath.Join(root, "state")
		}
	}
	r.repo = filepath.Join(root, "validation", "复习记录")
	for _, ptr := range []*string{&r.exe, &r.out, &r.profile} {
		*ptr, e = filepath.Abs(*ptr)
		if e != nil {
			return e
		}
	}
	if !strings.EqualFold(filepath.Base(r.exe), "Nice.exe") {
		return errors.New("expected Nice.exe")
	}
	raw, e := os.ReadFile(r.exe)
	if e != nil || !bytes.Contains(raw, []byte("NICE_PROBE_LOG")) || !bytes.Contains(raw, []byte("NICE_PROBE_MODE")) {
		return errors.New("instrumented Nice.exe required")
	}
	for _, path := range []string{r.repo, filepath.Join(r.repo, ".git")} {
		resolved, e := filepath.EvalSymlinks(path)
		if e != nil || !strings.EqualFold(path, resolved) {
			return errors.New("missing or redirected validation fixture")
		}
		st, e := os.Stat(path)
		if e != nil || !st.IsDir() {
			return errors.New("invalid fixture directory")
		}
	}
	for _, path := range []string{r.profile, r.out} {
		if rel, e := filepath.Rel(r.repo, path); e == nil && filepath.IsLocal(rel) {
			return errors.New("logs and profile must be outside fixture")
		}
	}
	if e = r.clean(); e != nil {
		return e
	}
	if r.mode != "inspect" && r.mode != "goRead" {
		if r.git("rev-list", "--max-parents=0", "main") != r.git("rev-parse", "main") || r.git("ls-files") != "cards.json" || !cards(r.git("show", "main:cards.json"), false) {
			return errors.New("expected original cards.json at initial main commit")
		}
	}
	if r.mode == "inspect" {
		if _, e = os.Stat(filepath.Join(r.profile, "live", "state")); e != nil {
			return errors.New("missing legacy profile copy")
		}
	}
	if e = os.MkdirAll(r.out, 0700); e != nil {
		return e
	}
	if _, e = os.Lstat(filepath.Join(r.out, "trace.jsonl")); !os.IsNotExist(e) {
		return errors.New("choose a fresh output directory")
	}
	return nil
}
func (r run) git(args ...string) string {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "git.exe", append([]string{"--no-optional-locks", "-C", r.repo, "-c", "core.fsmonitor=false"}, args...)...)
	cmd.Env = []string{"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=NUL", "GIT_TERMINAL_PROMPT=0"}
	for _, k := range []string{"PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR"} {
		cmd.Env = append(cmd.Env, k+"="+os.Getenv(k))
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	b, e := cmd.Output()
	if e != nil {
		return "<git-error>"
	}
	return strings.TrimSpace(string(b))
}
func (r run) clean() error {
	remotes, branch, state := r.git("remote"), r.git("branch", "--show-current"), r.git("status", "--porcelain")
	if remotes != "" || branch != "main" || state != "" {
		return fmt.Errorf("expected clean local main with no remotes (remote=%t, branch=%q, status=%q)", remotes != "", branch, state)
	}
	return nil
}
func (r run) write(name string, data any) error {
	b, e := json.MarshalIndent(data, "", "  ")
	if e != nil {
		return e
	}
	return os.WriteFile(filepath.Join(r.out, name), append(b, '\n'), 0600)
}

var imageName = syscall.NewLazyDLL("kernel32.dll").NewProc("QueryFullProcessImageNameW")

func observe(job *winjob.Job, seen map[uint32]string) error {
	ids, e := job.PIDs()
	if e != nil {
		return e
	}
	for _, pid := range ids {
		if seen[pid] != "" {
			continue
		}
		h, e := syscall.OpenProcess(0x1000, false, pid)
		if e != nil {
			continue
		}
		path := make([]uint16, 32768)
		size := uint32(len(path))
		ok, _, _ := imageName.Call(uintptr(h), 0, uintptr(unsafe.Pointer(&path[0])), uintptr(unsafe.Pointer(&size)))
		syscall.CloseHandle(h)
		if ok != 0 {
			seen[pid] = strings.ToLower(filepath.Base(syscall.UTF16ToString(path[:size])))
		}
	}
	return nil
}
func (r run) launch() error {
	cmd := exec.Command(r.exe)
	cmd.Dir = filepath.Dir(r.exe)
	live := "0"
	if r.live() {
		live = "1"
	}
	cmd.Env = append(os.Environ(), "NICE_LIVE_DATA_DIR="+r.profile, "NICE_PROBE_LOG="+r.out, "NICE_PROBE_WORKSPACE="+r.repo, "NICE_PROBE_MODE="+r.mode, "NICE_MYGO_PROVIDERS=openkodo", "NICE_ALLOW_LIVE_MODELS="+live)
	job, e := winjob.Start(cmd)
	if e != nil {
		return e
	}
	defer job.Close()
	start := time.Now()
	deadline := time.NewTimer(440 * time.Second)
	defer deadline.Stop()
	ticker := time.NewTicker(35 * time.Millisecond)
	defer ticker.Stop()
	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
	seen := map[uint32]string{uint32(cmd.Process.Pid): "nice.exe"}
	var monitorErr error
watch:
	for {
		if err := observe(job, seen); err != nil {
			monitorErr = err
		}
		select {
		case e = <-exited:
			break watch
		case <-ticker.C:
		case <-deadline.C:
			_ = job.Terminate()
			<-exited
			e = errors.New("probe exceeded 440 seconds")
			break watch
		}
	}
	empty := job.WaitEmpty(15 * time.Second)
	if !empty {
		_ = observe(job, seen)
		left, err := job.PIDs()
		fmt.Fprintln(os.Stderr, "remaining probe job processes:", left, err)
	}
	counts := map[string]int{"nice.exe": 0, "nice-supervisor.exe": 0, "nice-worker.exe": 0, "python.exe": 0, "electron.exe": 0, "node.exe": 0}
	for _, name := range seen {
		counts[name]++
	}
	if err := r.write("processes.json", counts); err != nil {
		return err
	}
	if err := r.write("job.json", obj{"pids": seen, "elapsed_ms": time.Since(start).Milliseconds(), "empty": empty, "exit_code": cmd.ProcessState.ExitCode(), "sample_ms": 35}); err != nil {
		return err
	}
	if e != nil {
		return e
	}
	if !empty || monitorErr != nil {
		return fmt.Errorf("job observation or cleanup failed, empty=%v, observation error=%v", empty, monitorErr)
	}
	return checkProcesses(counts)
}
func checkProcesses(counts map[string]int) error {
	for _, name := range []string{"nice.exe", "nice-supervisor.exe", "nice-worker.exe"} {
		if counts[name] != 1 {
			return fmt.Errorf("expected one %s, sampled %d", name, counts[name])
		}
	}
	for name, n := range counts {
		if n > 0 && (strings.HasPrefix(name, "python") || name == "py.exe" || strings.HasPrefix(name, "electron")) {
			return errors.New("unexpected Python/Electron process in job")
		}
	}
	return nil
}
func (r *run) drive() error {
	if e := r.prepare(); e != nil {
		return e
	}
	if e := r.launch(); e != nil {
		return e
	}
	return r.verify()
}
