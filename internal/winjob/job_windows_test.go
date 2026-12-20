package winjob

import (
	"bufio"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func child(mode string) *exec.Cmd {
	cmd := exec.Command(os.Args[0], "-test.run=^TestJobHelper$")
	cmd.Env = append(os.Environ(), "WINJOB_TEST_HELPER="+mode)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	return cmd
}

func TestJobHelper(t *testing.T) {
	switch os.Getenv("WINJOB_TEST_HELPER") {
	case "spawn":
		// Spawn immediately. The grandchild must be in the job already.
		leaf := child("sleep")
		if err := leaf.Start(); err != nil {
			os.Exit(12)
		}
		fmt.Println(leaf.Process.Pid)
		leaf.Wait()
		os.Exit(0)
	case "sleep":
		time.Sleep(15 * time.Second)
		os.Exit(0)
	}
}

func TestWholeTree(t *testing.T) {
	for _, mode := range []string{"terminate", "close"} {
		t.Run(mode, func(t *testing.T) {
			cmd := child("spawn")
			cmd.SysProcAttr = nil
			output, err := cmd.StdoutPipe()
			if err != nil {
				t.Fatal(err)
			}
			job, err := Start(cmd)
			if err != nil {
				t.Fatal(err)
			}
			defer cmd.Wait()
			defer job.Close()
			var pid uint32
			if _, err := fmt.Fscan(bufio.NewReader(output), &pid); err != nil {
				t.Fatal(err)
			}
			leaf, err := syscall.OpenProcess(syscall.SYNCHRONIZE, false, pid)
			if err != nil {
				t.Fatal(err)
			}
			defer syscall.CloseHandle(leaf)
			if job.WaitEmpty(0) {
				t.Fatal("live tree reported empty")
			}
			if mode == "terminate" {
				if err := job.Terminate(); err != nil {
					t.Fatal(err)
				}
				if !job.WaitEmpty(3 * time.Second) {
					t.Fatal("job still active after termination")
				}
			}
			if err := job.Close(); err != nil {
				t.Fatal(err)
			}
			if job.WaitEmpty(0) || job.Terminate() == nil {
				t.Fatal("closed handle accepted as proof of cleanup")
			}
			if result, err := syscall.WaitForSingleObject(leaf, 3000); err != nil || result != syscall.WAIT_OBJECT_0 {
				t.Fatalf("grandchild survived %s: result %d, %v", mode, result, err)
			}
		})
	}
}

func TestFailedStart(t *testing.T) {
	cmd := exec.Command(filepath.Join(t.TempDir(), "missing.exe"))
	if job, err := Start(cmd); err == nil || job != nil || cmd.Process != nil {
		t.Fatalf("missing executable started: %v, %v", job, err)
	}
}
