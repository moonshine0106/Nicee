// nice-supervisor owns the worker job independently of the desktop window.
// Stdout belongs exclusively to the worker's protocol.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"nice.studio/mygo/internal/winjob"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "nice-supervisor:", err)
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			os.Exit(exit.ExitCode())
		}
		os.Exit(1)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("nice-supervisor", flag.ContinueOnError)
	parentPID := flags.Uint("parent-pid", 0, "desktop process ID")
	stateRoot := flags.String("state-root", "", "absolute worker state directory")
	mock := flags.Bool("mock-mode", false, "run offline")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 || *parentPID == 0 || *parentPID > 0xffffffff || !filepath.IsAbs(*stateRoot) {
		return errors.New("expected --parent-pid PID --state-root ABS [--mock-mode]")
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	backend := filepath.Dir(filepath.Dir(exe))
	self, err := syscall.GetCurrentProcess()
	if err != nil {
		return err
	}
	started, err := creationTime(self)
	if err != nil {
		return err
	}
	parent, err := openParent(uint32(*parentPID), started)
	if err != nil {
		return err
	}
	defer syscall.CloseHandle(parent)

	file, err := os.CreateTemp("", "nice_launcher_manifest_*.json")
	if err != nil {
		return err
	}
	manifest := file.Name()
	defer os.Remove(manifest)
	defer os.Remove(strings.TrimSuffix(manifest, ".json") + ".tmp")
	_, err = file.WriteString(`{"missions":[]}`)
	if err = errors.Join(err, file.Close()); err != nil {
		return err
	}

	cmd := workerCommand(backend, *stateRoot, manifest, started, *mock)
	return supervise(cmd, parent, os.Stdin, 2*time.Second, func(pid int, created int64, cleaned bool) error {
		return persistCleanup(*stateRoot, manifest, os.Getpid(), started, pid, created, cleaned)
	})
}

func workerCommand(backend, stateRoot, manifest string, started int64, mock bool) *exec.Cmd {
	args := []string{
		"--supervisor-pid", strconv.Itoa(os.Getpid()),
		"--supervisor-create-time-ns", strconv.FormatInt(started, 10),
		"--launcher-manifest", manifest, "--state-root", stateRoot,
	}
	if mock {
		args = append(args, "--mock-mode")
	}
	cmd := exec.Command(filepath.Join(backend, "bin", "nice-worker.exe"), args...)
	cmd.Dir = backend
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd
}

// Despite the legacy "_ns" column suffix, the database stores the raw FILETIME
// (100 ns ticks since 1601). Converting to Unix time breaks owner checks.
func creationTime(handle syscall.Handle) (int64, error) {
	var created, exited, kernel, user syscall.Filetime
	if err := syscall.GetProcessTimes(handle, &created, &exited, &kernel, &user); err != nil {
		return 0, fmt.Errorf("GetProcessTimes: %w", err)
	}
	return int64(created.HighDateTime)<<32 | int64(created.LowDateTime), nil
}

const queryLimitedInformation = 0x1000

// Pin the parent by handle. Reject a PID reused between the desktop's
// exit and our first OpenProcess, before launching any worker.
func openParent(pid uint32, started int64) (syscall.Handle, error) {
	h, err := syscall.OpenProcess(syscall.SYNCHRONIZE|queryLimitedInformation, false, pid)
	if err != nil {
		return 0, fmt.Errorf("open desktop process: %w", err)
	}
	born, err := creationTime(h)
	if err != nil || born > started || int(pid) == os.Getpid() || !parentAlive(h) {
		syscall.CloseHandle(h)
		return 0, errors.Join(errors.New("desktop process identity unavailable"), err)
	}
	return h, nil
}

func parentAlive(h syscall.Handle) bool {
	status, err := syscall.WaitForSingleObject(h, 0)
	return err == nil && status == syscall.WAIT_TIMEOUT
}

func supervise(cmd *exec.Cmd, parent syscall.Handle, input io.Reader, grace time.Duration,
	persist func(pid int, created int64, cleaned bool) error) error {
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	job, err := winjob.Start(cmd)
	if err != nil {
		stdin.Close()
		return err
	}
	defer job.Close()
	pid := cmd.Process.Pid
	var created int64
	h, err := syscall.OpenProcess(queryLimitedInformation, false, uint32(pid))
	if err == nil {
		created, err = creationTime(h)
		syscall.CloseHandle(h)
	}
	if err == nil {
		err = persist(pid, created, false)
	}
	if err != nil {
		_ = job.Terminate()
		_ = job.Close()
		_ = cmd.Wait()
		return fmt.Errorf("record worker identity: %w", err)
	}

	exited := make(chan struct{})
	var waitErr error
	go func() {
		waitErr = cmd.Wait()
		close(exited)
	}()
	eof := make(chan struct{})
	go func() {
		_, _ = io.Copy(stdin, input)
		close(eof)
	}()
	waitForShutdown(parent, exited, eof, stdin, grace)
	// A clean worker exit can still leave grandchildren running. Never
	// publish success until the OS confirms an empty job with the handle open.
	if err := job.Terminate(); err != nil {
		return err
	}
	if !job.WaitEmpty(5 * time.Second) {
		return errors.New("worker process tree cleanup unconfirmed")
	}
	select {
	case <-exited:
	case <-time.After(time.Second):
		return errors.New("worker wait timed out")
	}
	if err := persist(pid, created, true); err != nil {
		return fmt.Errorf("record worker cleanup: %w", err)
	}
	return waitErr
}

func waitForShutdown(parent syscall.Handle, exited, eof <-chan struct{}, stdin io.Closer, grace time.Duration) {
	tick := time.NewTicker(50 * time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-exited:
			return
		case <-tick.C:
			if parentAlive(parent) {
				continue
			}
		case <-eof:
		}
		// A write into a hung worker can block Close too. Always let the
		// grace timer run independently of control-pipe backpressure.
		go stdin.Close()
		select {
		case <-exited:
		case <-time.After(grace):
		}
		return
	}
}
