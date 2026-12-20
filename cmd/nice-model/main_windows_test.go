package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Re-exec only this test binary. No adapters, provider binaries or credentials
// are needed to verify the actual Windows pipes and nested job behavior.
func TestBridgeHelper(t *testing.T) {
	if os.Getenv("NICE_MODEL_TEST_MODE") == "" {
		return
	}
	os.Args = os.Args[2:] // omit the test flag and use -- as argv[0]
	main()
	os.Exit(0)
}

func TestFakeProvider(t *testing.T) {
	switch os.Getenv("NICE_MODEL_TEST_MODE") {
	case "crash":
		if !bufio.NewScanner(os.Stdin).Scan() {
			os.Exit(12)
		}
		fmt.Fprintln(os.Stderr, "fake diagnostic")
		os.Exit(42)
	case "hang":
		time.Sleep(12 * time.Second)
		os.Exit(13)
	case "stream":
		raw, err := io.ReadAll(os.Stdin)
		if err != nil {
			os.Exit(2)
		}
		os.Stdout.Write(raw)
		os.Exit(0)
	case "bad-output":
		fmt.Fprintln(os.Stdout, "invalid output")
		os.Exit(0)
	}
}

func TestJSONStream(t *testing.T) {
	const payload = " {\"type\":\"control_request\", \"unicode\":\"中文\"} \r\n{\"type\":\"user\"}\n"
	for _, tc := range []struct {
		name, mode, data, want string
		code                   int
	}{
		{"raw", "stream", payload, payload, 0},
		{"crash", "crash", payload, "", 42},
		{"array", "stream", "[]\n", "", 1},
		{"oversize", "stream", "{}" + strings.Repeat(" ", 127) + "\n", "", 1},
		{"bad output", "bad-output", payload, "", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
			defer cancel()
			exe, err := os.Executable()
			if err != nil {
				t.Fatal(err)
			}
			cmd := exec.CommandContext(ctx, exe, "-test.run=^TestBridgeHelper$", "--",
				"--parent-pid", strconv.Itoa(os.Getpid()), "--limit", "128", "--json-stream", "--", exe, "-test.run=^TestFakeProvider$")
			cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
			cmd.Env = append(os.Environ(), "NICE_MODEL_TEST_MODE="+tc.mode)
			cmd.Stdin = strings.NewReader(tc.data)
			cmd.WaitDelay = time.Second
			data, err := cmd.Output()
			if ctx.Err() != nil || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != tc.code || string(data) != tc.want {
				t.Fatalf("unexpected stream %q, state %v, err %v", data, cmd.ProcessState, err)
			}
		})
	}
}

func TestInvalidOptions(t *testing.T) {
	for _, args := range [][]string{
		nil,
		{"--parent-pid", "1", "--limit", "128", "--", "relative.exe"},
		{"--parent-pid", "1", "--limit", "128", "--", `X:\example.cmd`},
		{"--parent-pid", "0", "--limit", "128", "--", `X:\example.exe`},
		{"--parent-pid", "1", "--limit", "0", "--", `X:\example.exe`},
		{"--parent-pid", "1", "--limit", "67108865", "--", `X:\example.exe`},
	} {
		if _, ok := parse(args); ok {
			t.Fatalf("bad args accepted: %v", args)
		}
	}
}

func TestProcessLifecycle(t *testing.T) {
	for _, mode := range []string{"crash", "hang"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
			defer cancel()
			exe, err := os.Executable()
			if err != nil {
				t.Fatal(err)
			}
			cmd := exec.CommandContext(ctx, exe, "-test.run=^TestBridgeHelper$", "--",
				"--parent-pid", strconv.Itoa(os.Getpid()), "--limit", "1048576", "--", exe, "-test.run=^TestFakeProvider$")
			cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
			cmd.Env = append(os.Environ(), "NICE_MODEL_TEST_MODE="+mode)
			cmd.WaitDelay = time.Second
			var diag bytes.Buffer
			cmd.Stderr = &diag
			input, err := cmd.StdinPipe()
			if err != nil {
				t.Fatal(err)
			}
			output, err := cmd.StdoutPipe()
			if err != nil {
				t.Fatal(err)
			}
			if err = cmd.Start(); err != nil {
				t.Fatal(err)
			}
			defer func() {
				if cmd.ProcessState == nil {
					_ = cmd.Process.Kill()
					_ = cmd.Wait()
				}
			}()
			reader := json.NewDecoder(output)
			var ready struct {
				Op  string
				PID uint32
			}
			if err := reader.Decode(&ready); err != nil || ready.Op != "ready" || ready.PID == 0 {
				t.Fatalf("bad handshake: %+v %v", ready, err)
			}
			child, err := syscall.OpenProcess(syscall.SYNCHRONIZE, false, ready.PID)
			if err != nil {
				t.Fatal(err)
			}
			defer syscall.CloseHandle(child)
			if mode == "crash" {
				fmt.Fprintln(input, `{"op":"send","message":{"id":42,"method":"test"}}`)
				var fatal struct {
					Op         string
					Returncode int
				}
				if err := reader.Decode(&fatal); err != nil || fatal.Op != "fatal" || fatal.Returncode != 42 {
					t.Fatalf("lost exit code: %+v %v", fatal, err)
				}
			} else {
				// Fill the child's input, then close the host pipe while a
				// synchronous Write is blocked in the bridge.
				_, err = fmt.Fprintf(input, "{\"op\":\"send\",\"message\":{\"method\":\"hang\",\"params\":{\"text\":\"%s\"}}}\n", strings.Repeat("x", 500000))
				if err != nil {
					t.Fatal(err)
				}
				input.Close()
			}
			err = cmd.Wait()
			if ctx.Err() != nil || (mode == "hang" && err != nil) {
				t.Fatalf("bridge shutdown: %v %v", err, ctx.Err())
			}
			if mode == "crash" && (err == nil || strings.TrimSpace(diag.String()) != "fake diagnostic") {
				t.Fatalf("lost diagnostic or unexpected success: %v %q", err, diag.String())
			}
			if status, err := syscall.WaitForSingleObject(child, 0); err != nil || status != syscall.WAIT_OBJECT_0 {
				t.Fatalf("child still alive: %v %v", status, err)
			}
		})
	}
}
