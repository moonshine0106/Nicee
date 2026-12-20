package main

import (
	"bytes"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strconv"
	"syscall"
	"testing"
	"time"
)

func TestSupervisorHelper(t *testing.T) {
	switch os.Getenv("SUPERVISOR_TEST_HELPER") {
	case "echo":
		if _, err := io.Copy(os.Stdout, os.Stdin); err != nil {
			os.Exit(11)
		}
		os.Exit(0)
	case "fail":
		os.Exit(17)
	case "hang":
		time.Sleep(15 * time.Second)
		os.Exit(18)
	}
}

func helperCommand(mode string) *exec.Cmd {
	cmd := exec.Command(os.Args[0], "-test.run=^TestSupervisorHelper$")
	cmd.Env = append(os.Environ(), "SUPERVISOR_TEST_HELPER="+mode)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	return cmd
}

func TestWorkerArguments(t *testing.T) {
	backend := filepath.Join(t.TempDir(), "离线 测试", "backend")
	for _, mock := range []bool{true, false} {
		cmd := workerCommand(backend, "state", "manifest", 1234, mock)
		want := []string{filepath.Join(backend, "bin", "nice-worker.exe"),
			"--supervisor-pid", strconv.Itoa(os.Getpid()), "--supervisor-create-time-ns", "1234",
			"--launcher-manifest", "manifest", "--state-root", "state"}
		if mock {
			want = append(want, "--mock-mode")
		}
		if !reflect.DeepEqual(cmd.Args, want) || cmd.Dir != backend || cmd.Stdout != os.Stdout || cmd.Stderr != os.Stderr {
			t.Fatalf("incorrect worker invocation: %v", cmd)
		}
	}
	if run([]string{"--parent-pid", "1", "--state-root", "relative"}) == nil {
		t.Fatal("accepted a relative state root")
	}
}

func TestWorkerShutdown(t *testing.T) {
	parent, err := syscall.GetCurrentProcess()
	if err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"echo", "fail", "hang"} {
		t.Run(mode, func(t *testing.T) {
			cmd := helperCommand(mode)
			var output bytes.Buffer
			cmd.Stdout = &output
			payload := bytes.Repeat([]byte("{\"id\":1,\"text\":\"中文\"}\r\n"), 8000)
			var input io.Reader = bytes.NewReader(nil)
			switch mode {
			case "echo":
				input = bytes.NewReader(payload)
			case "fail":
				// Worker death must be noticed while stdin remains open.
				reader, writer := io.Pipe()
				defer writer.Close()
				input = reader
			}
			var calls []bool
			var handle syscall.Handle
			defer func() {
				if handle != 0 {
					syscall.CloseHandle(handle)
				}
			}()
			grace := 3 * time.Second
			if mode == "hang" {
				grace = 100 * time.Millisecond
			}
			err := supervise(cmd, parent, input, grace, func(pid int, created int64, cleaned bool) error {
				calls = append(calls, cleaned)
				if pid != cmd.Process.Pid {
					t.Errorf("wrong worker PID %d", pid)
				}
				if !cleaned {
					h, err := syscall.OpenProcess(syscall.SYNCHRONIZE|queryLimitedInformation, false, uint32(pid))
					if err != nil {
						return err
					}
					handle = h
				} else if parentAlive(handle) {
					t.Error("marked clean before worker death")
				}
				var start, end, kernel, user syscall.Filetime
				if err := syscall.GetProcessTimes(handle, &start, &end, &kernel, &user); err != nil {
					return err
				}
				if uint32(created) != start.LowDateTime || uint32(created>>32) != start.HighDateTime {
					t.Error("expected raw FILETIME")
				}
				return nil
			})
			if !reflect.DeepEqual(calls, []bool{false, true}) {
				t.Fatalf("cleanup writes %v, error %v", calls, err)
			}
			if mode == "echo" {
				if err != nil || !bytes.Equal(output.Bytes(), payload) {
					t.Fatalf("forwarded %d of %d bytes, %v", output.Len(), len(payload), err)
				}
				return
			}
			wantCode := 17
			if mode == "hang" {
				wantCode = 1
			}
			var exit *exec.ExitError
			if !errors.As(err, &exit) || exit.ExitCode() != wantCode {
				t.Fatalf("want exit %d, got %v", wantCode, err)
			}
		})
	}
}

func TestParentExitWithOpenPipe(t *testing.T) {
	desktop := helperCommand("hang")
	if err := desktop.Start(); err != nil {
		t.Fatal(err)
	}
	defer desktop.Wait()
	defer desktop.Process.Kill()
	pid := uint32(desktop.Process.Pid)
	if h, err := openParent(pid, 1); err == nil {
		syscall.CloseHandle(h)
		t.Fatal("accepted a parent created after supervisor")
	}
	h, err := openParent(pid, 1<<63-1)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.CloseHandle(h)
	input, writer := io.Pipe()
	defer writer.Close()
	worker := helperCommand("echo")
	var confirmed bool
	err = supervise(worker, h, input, 3*time.Second, func(_ int, _ int64, cleaned bool) error {
		if !cleaned {
			return desktop.Process.Kill()
		}
		confirmed = true
		return nil
	})
	if err != nil || !confirmed {
		t.Fatalf("parent death did not trigger graceful cleanup: %v", err)
	}
}

func TestFailedStartupPersistenceReapsWorker(t *testing.T) {
	parent, err := syscall.GetCurrentProcess()
	if err != nil {
		t.Fatal(err)
	}
	cmd := helperCommand("hang")
	failure := errors.New("persistence failed")
	err = supervise(cmd, parent, bytes.NewReader(nil), time.Second, func(_ int, _ int64, cleaned bool) error {
		if cleaned {
			t.Error("unexpected clean record")
		}
		return failure
	})
	if !errors.Is(err, failure) || cmd.ProcessState == nil || cmd.ProcessState.Success() {
		t.Fatalf("startup error did not reap worker: %v", err)
	}
}
