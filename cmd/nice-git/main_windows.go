// Command nice-git serves the private, inherited worker pipe. Responses can be
// delivered out of order so independent worktrees never share a dispatch lock.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"nice.studio/mygo/internal/candidate"
	"nice.studio/mygo/internal/gitexec"
	"nice.studio/mygo/internal/gitmerge"
	"nice.studio/mygo/internal/worktree"
)

const limit = 96 << 20

type request struct {
	ID      uint64          `json:"id"`
	Op      string          `json:"op"`
	Dir     string          `json:"cwd"`
	Home    string          `json:"home"`
	Extra   []string        `json:"extra"`
	Frozen  *gitexec.Frozen `json:"frozen"`
	Timeout int             `json:"timeout_ms"`
	Payload json.RawMessage `json:"payload"`
}
type reply struct {
	ID     uint64 `json:"id"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

// Compatibility calls are restricted to local inspection. Changes to files,
// refs and the index go through the typed operations above the runner.
func read(g *gitexec.Runner, raw json.RawMessage) (any, error) {
	var p struct {
		Args []string `json:"args"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, err
	}
	a := p.Args
	if len(a) == 0 {
		return nil, errors.New("missing Git operation")
	}
	if len(a) >= 3 && a[0] == "--git-dir" && a[2] == "config" {
		a = a[2:]
	}
	switch a[0] {
	case "rev-parse", "ls-tree", "ls-files", "show-ref", "cat-file", "diff", "diff-files", "diff-index", "status", "rev-list", "merge-base", "show":
	case "symbolic-ref":
		if a[len(a)-1] != "HEAD" {
			return nil, errors.New("unexpected symbolic-ref request")
		}
	case "worktree":
		if len(a) < 2 || a[1] != "list" {
			return nil, errors.New("use typed worktree operation")
		}
	case "config":
		allowed := false
		for _, arg := range a[1:] {
			if arg == "--list" || arg == "--get" || arg == "-l" {
				allowed = true
			}
		}
		if !allowed {
			return nil, errors.New("only configuration reads supported")
		}
	default:
		return nil, errors.New("unexpected Git inspection command")
	}
	return g.Run(p.Args...)
}

func dispatch(ctx context.Context, git string, r request) (any, error) {
	if !filepath.IsAbs(r.Home) || !filepath.IsAbs(r.Dir) || r.Timeout < 1 || r.Timeout > 300000 {
		return nil, errors.New("invalid Git context")
	}
	g := &gitexec.Runner{Git: git, Dir: r.Dir, Home: r.Home, Frozen: r.Frozen, Extra: r.Extra, Timeout: time.Duration(r.Timeout) * time.Millisecond, Context: ctx}
	family, _, _ := strings.Cut(r.Op, ".")
	switch family {
	case "worktree":
		return worktree.Handle(g, r.Op, r.Payload)
	case "candidate":
		return candidate.Handle(g, r.Op, r.Payload)
	case "merge":
		return gitmerge.Handle(g, r.Op, r.Payload)
	}
	if r.Op == "git.read" {
		return read(g, r.Payload)
	}
	return nil, errors.New("unknown Git operation")
}

func serve(in io.Reader, out io.Writer, git string) error {
	ctx, cancel := context.WithCancel(context.Background())
	var writes sync.Mutex
	var wg sync.WaitGroup
	defer wg.Wait()
	defer cancel()
	slots := make(chan struct{}, 8)
	scan := bufio.NewScanner(in)
	scan.Buffer(make([]byte, 32<<10), limit)
	var last uint64
	for scan.Scan() {
		var r request
		if err := json.Unmarshal(scan.Bytes(), &r); err != nil || r.ID <= last || len(r.Op) > 64 || len(r.Payload) == 0 || r.Payload[0] != '{' {
			return errors.New("bad Git frame")
		}
		last = r.ID
		slots <- struct{}{}
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer func() { <-slots }()
			res, err := dispatch(ctx, git, r)
			frame := reply{ID: r.ID, Result: res}
			if err != nil {
				frame.Result = nil
				frame.Error = err.Error()
			}
			data, err := json.Marshal(frame)
			if err != nil || len(data) >= limit {
				data, _ = json.Marshal(reply{ID: r.ID, Error: "Git response exceeds transport limit"})
			}
			writes.Lock()
			defer writes.Unlock()
			if _, err := out.Write(append(data, '\n')); err != nil {
				cancel()
			}
		}()
	}
	return scan.Err()
}

func main() {
	git, err := exec.LookPath("git.exe")
	if len(os.Args) != 2 || os.Args[1] != "--stdio" || err != nil || !filepath.IsAbs(git) || serve(os.Stdin, os.Stdout, git) != nil {
		os.Exit(1)
	}
}
