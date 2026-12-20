// nice-model owns exactly one model process tree. The caller supplies the
// working directory, sanitized environment and absolute executable path.
package main

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"nice.studio/mygo/internal/modelrpc"
	"nice.studio/mygo/internal/winjob"
)

type options struct {
	parent uint32
	limit  int
	argv   []string
	stream bool
}

func streamMode(args []string) bool { return len(args) > 4 && args[4] == "--json-stream" }

func parse(args []string) (options, bool) {
	sep := 4
	if streamMode(args) {
		sep++
	}
	if len(args) < sep+2 || args[0] != "--parent-pid" || args[2] != "--limit" || args[sep] != "--" ||
		!filepath.IsAbs(args[sep+1]) || !strings.EqualFold(filepath.Ext(args[sep+1]), ".exe") {
		return options{}, false
	}
	pid, e1 := strconv.ParseUint(args[1], 10, 32)
	size, e2 := strconv.Atoi(args[3])
	if e1 != nil || pid == 0 || e2 != nil || size < 1 || size > modelrpc.MaxLimit {
		return options{}, false
	}
	return options{uint32(pid), size, args[sep+1:], streamMode(args)}, true
}

// stdout can itself be a blocked pipe. Bound both queue memory and drain
// time so a stopped reader cannot hold the child job open indefinitely.
type output struct {
	lines chan []byte
	bytes atomic.Int64
	done  chan struct{}
}

func newOutput(cancel context.CancelFunc) *output {
	o := &output{lines: make(chan []byte, 4096), done: make(chan struct{})}
	go func() {
		defer close(o.done)
		for line := range o.lines {
			watch := time.AfterFunc(10*time.Second, cancel)
			n, err := os.Stdout.Write(line)
			watch.Stop()
			o.bytes.Add(-int64(len(line)))
			if err != nil || n != len(line) {
				cancel()
				return
			}
		}
	}()
	return o
}

func (o *output) enqueue(line []byte) bool {
	n := int64(len(line))
	if o.bytes.Add(n) <= modelrpc.MaxLimit+modelrpc.Envelope+1 {
		select {
		case o.lines <- line:
			return true
		default:
		}
	}
	o.bytes.Add(-n)
	return false
}

func (o *output) event(data map[string]any) {
	b, _ := json.Marshal(data)
	o.enqueue(append(b, '\n'))
}

func (o *output) finish() {
	close(o.lines)
	select {
	case <-o.done:
	case <-time.After(500 * time.Millisecond):
	}
}

func validParent(parent syscall.Handle) bool {
	// A PID from the process table might already have been recycled before
	// OpenProcess. A legitimate parent cannot be younger than this process.
	self, err := syscall.GetCurrentProcess()
	if err != nil {
		return false
	}
	var parentBorn, selfBorn, end, kernel, user syscall.Filetime
	if syscall.GetProcessTimes(parent, &parentBorn, &end, &kernel, &user) != nil ||
		syscall.GetProcessTimes(self, &selfBorn, &end, &kernel, &user) != nil ||
		parentBorn.Nanoseconds() > selfBorn.Nanoseconds() {
		return false
	}
	status, err := syscall.WaitForSingleObject(parent, 0)
	return err == nil && status == syscall.WAIT_TIMEOUT
}

func run(ctx context.Context, cancel context.CancelFunc, out *output, args []string) (string, *int) {
	opt, ok := parse(args)
	if !ok || int(opt.parent) != os.Getppid() {
		return "invalid launch arguments", nil
	}
	// Keep the original process handle, not a PID that can later be reused.
	const queryLimitedInformation = 0x1000
	parent, err := syscall.OpenProcess(syscall.SYNCHRONIZE|queryLimitedInformation, false, opt.parent)
	if err != nil {
		return "parent unavailable", nil
	}
	if !validParent(parent) {
		syscall.CloseHandle(parent)
		return "parent unavailable", nil
	}
	go func() {
		defer syscall.CloseHandle(parent)
		for ctx.Err() == nil {
			status, err := syscall.WaitForSingleObject(parent, 200)
			if err != nil || status != syscall.WAIT_TIMEOUT {
				cancel()
				return
			}
		}
	}()

	// Own the pipes explicitly. cmd.Wait can run as soon as the child starts,
	// without tearing down unread final messages or waiting on descendants.
	childIn, input, err := os.Pipe()
	if err != nil {
		return "pipe creation failed", nil
	}
	model, childOut, err := os.Pipe()
	if err != nil {
		childIn.Close()
		input.Close()
		return "pipe creation failed", nil
	}
	cmd := exec.Command(opt.argv[0], opt.argv[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = childIn, childOut, os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	job, err := winjob.Start(cmd)
	childIn.Close()
	childOut.Close()
	if err != nil {
		input.Close()
		model.Close()
		return "model launch failed", nil
	}
	defer job.Close()
	exited := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(exited)
		// Normally stdout drains to EOF immediately. A grandchild can keep
		// the write end open, so also bound that wait.
		select {
		case <-time.After(500 * time.Millisecond):
			cancel()
		case <-ctx.Done():
		}
	}()
	var reason string
	if opt.stream {
		reason = modelrpc.Stream(ctx, opt.limit, os.Stdin, model, input, out.enqueue)
	} else {
		out.event(map[string]any{"op": "ready", "pid": cmd.Process.Pid})
		reason = modelrpc.Relay(ctx, opt.limit, os.Stdin, model, input, out.enqueue)
	}
	go input.Close() // Windows Close may wait for a blocked synchronous Write.
	if reason == "" || reason == "model stdout closed" || reason == "model write failed" {
		select {
		case <-exited:
		case <-time.After(250 * time.Millisecond):
		}
	}
	var exit *int
	select {
	case <-exited:
		if cmd.ProcessState != nil {
			code := cmd.ProcessState.ExitCode()
			exit = &code
		}
	default:
	}
	if err := job.Terminate(); err != nil {
		_ = cmd.Process.Kill()
	}
	if !job.WaitEmpty(time.Second) {
		reason = "model cleanup incomplete"
	}
	go model.Close()
	select {
	case <-exited:
	case <-time.After(time.Second):
		reason = "model wait failed"
	}
	return reason, exit
}

func main() {
	ctx, cancel := context.WithCancel(context.Background())
	out := newOutput(cancel)
	reason, exit := run(ctx, cancel, out, os.Args[1:])
	cancel()
	if streamMode(os.Args[1:]) {
		out.finish()
		// A crashing child may break the input pipe just before stdout EOF.
		if exit != nil && (reason == "model stdout closed" || reason == "model write failed" && *exit != 0) {
			os.Exit(*exit)
		}
		os.Exit(1)
	}
	if reason != "" {
		fatal := map[string]any{"op": "fatal", "reason": reason}
		if exit != nil {
			fatal["returncode"] = *exit
		}
		out.event(fatal)
	}
	out.finish()
	if reason != "" {
		os.Exit(1)
	}
}
