// Package gitexec owns the Git child process boundary shared by the worktree,
// candidate and merge engines. No shell, terminal or ambient Git configuration.
package gitexec

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

type Result struct {
	Code   int    `json:"code"`
	Stdout []byte `json:"stdout"`
	Stderr []byte `json:"stderr"`
}
type Frozen struct {
	Common     string   `json:"common"`
	GitDir     string   `json:"gitdir"`
	Config     string   `json:"config"`
	Attributes string   `json:"attributes"`
	CheckTree  bool     `json:"check_tree"`
	Allowed    []string `json:"allowed"`
}
type Runner struct {
	Dir     string
	Home    string
	Extra   []string
	Frozen  *Frozen
	Timeout time.Duration
	Git     string
	Context context.Context
}

func (g *Runner) At(dir string) *Runner { copy := *g; copy.Dir = dir; return &copy }

func fileDigest(path string) (string, error) {
	f, err := os.Open(path)
	if os.IsNotExist(err) {
		return "MISSING", nil
	}
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err = io.Copy(h, f); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}

// fileHashes preserves the ordered digest, including duplicate slots. The
// primary checkout uses the same attributes path twice. Never reuse a read
// across process launches, even under the engine lock.
func fileHashes(paths ...string) (string, error) {
	items := make([]string, len(paths))
	for i, p := range paths {
		if i > 0 && paths[i-1] == p {
			items[i] = items[i-1]
			continue
		}
		value, err := fileDigest(p)
		if err != nil {
			return "", err
		}
		items[i] = value
	}
	return fmt.Sprintf("%x", sha256.Sum256([]byte(strings.Join(items, "|")))), nil
}

func (f *Frozen) ConfigHash(home string) (string, error) {
	return fileHashes(filepath.Join(f.Common, "config"), filepath.Join(f.GitDir, "config.worktree"), filepath.Join(home, "empty_gitconfig"))
}
func (f *Frozen) AttributesHash(home string) (string, error) {
	return fileHashes(filepath.Join(f.Common, "info", "attributes"), filepath.Join(f.GitDir, "info", "attributes"), filepath.Join(home, "empty_gitattributes"))
}

var ErrConfigChanged = errors.New("frozen Git config changed")

func (g *Runner) verify() error {
	f := g.Frozen
	if f == nil {
		return nil
	}
	if v, err := f.ConfigHash(g.Home); err != nil || v != f.Config {
		return ErrConfigChanged
	}
	if v, err := f.AttributesHash(g.Home); err != nil || v != f.Attributes {
		return errors.New("frozen Git attributes changed")
	}
	if !f.CheckTree {
		return nil
	}
	allowed := map[string]bool{}
	for _, digest := range f.Allowed {
		allowed[digest] = true
	}
	return filepath.WalkDir(g.Dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() && strings.EqualFold(d.Name(), ".git") {
			return filepath.SkipDir
		}
		if !d.IsDir() && strings.EqualFold(d.Name(), ".gitattributes") {
			sum, err := fileDigest(path)
			if err != nil || !allowed[sum] {
				return errors.New("unverified .gitattributes in working tree")
			}
		}
		return nil
	})
}

func (g *Runner) prefix() ([]string, error) {
	attrs := filepath.Join(g.Home, "empty_gitattributes")
	values := []string{"core.hooksPath=NUL", "core.fsmonitor=false", "core.sshCommand=false", "core.pager=cat", "diff.external=",
		"diff.mnemonicPrefix=false", "credential.helper=", "protocol.ext.allow=never", "safe.bareRepository=explicit",
		"core.symlinks=false", "core.autocrlf=false", "core.quotePath=false", "core.attributesFile=" + attrs,
		"filter.lfs.process=", "filter.lfs.clean=", "filter.lfs.smudge=", "filter.lfs.required=false", "uploadpack.packObjectsHook="}
	args := make([]string, 0, 2*len(values)+len(g.Extra))
	for _, v := range values {
		args = append(args, "-c", v)
	}
	for i := 0; i < len(g.Extra); i += 2 {
		if g.Extra[i] != "-c" || i+1 >= len(g.Extra) || !strings.Contains(g.Extra[i+1], "=") {
			return nil, errors.New("invalid Git overrides")
		}
		args = append(args, "-c", g.Extra[i+1])
	}
	return args, nil
}

func (g *Runner) environment(extra map[string]string) ([]string, error) {
	var env []string
	for _, k := range []string{"SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR", "PATHEXT", "WINDIR", "PATH", "LANG", "LC_ALL", "TZ"} {
		if v, ok := os.LookupEnv(k); ok {
			env = append(env, k+"="+v)
		}
	}
	env = append(env, "HOME="+g.Home, "USERPROFILE="+g.Home, "XDG_CONFIG_HOME="+g.Home, "GIT_CONFIG_NOSYSTEM=1",
		"GIT_CONFIG_GLOBAL="+filepath.Join(g.Home, "empty_gitconfig"), "GIT_ATTR_NOSYSTEM=1", "GIT_TERMINAL_PROMPT=0",
		"GIT_SSH_COMMAND=false", "GIT_PAGER=cat")
	for k, v := range extra {
		switch k {
		case "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE":
			env = append(env, k+"="+v)
		default:
			return nil, fmt.Errorf("unsupported Git environment key %q", k)
		}
	}
	return env, nil
}

type limitedOutput struct {
	buffer   bytes.Buffer
	limit    int
	overflow bool
}

func (b *limitedOutput) Write(p []byte) (int, error) {
	if len(p) > b.limit-b.buffer.Len() {
		b.overflow = true
		return 0, errors.New("Git output limit exceeded")
	}
	return b.buffer.Write(p)
}

func (g *Runner) Run(args ...string) (Result, error) { return g.RunWith(nil, nil, args...) }
func (g *Runner) RunWith(input []byte, extra map[string]string, args ...string) (Result, error) {
	if len(args) == 0 || !filepath.IsAbs(g.Dir) || !filepath.IsAbs(g.Home) || !filepath.IsAbs(g.Git) {
		return Result{}, errors.New("invalid Git execution context")
	}
	if err := g.verify(); err != nil {
		return Result{}, err
	}
	prefix, err := g.prefix()
	if err != nil {
		return Result{}, err
	}
	env, err := g.environment(extra)
	if err != nil {
		return Result{}, err
	}
	parent := g.Context
	if parent == nil {
		parent = context.Background()
	}
	timeout := g.Timeout
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, g.Git, append(prefix, args...)...)
	cmd.Dir = g.Dir
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	cmd.WaitDelay = 2 * time.Second
	if input != nil {
		cmd.Stdin = bytes.NewReader(input)
	}
	out, errout := &limitedOutput{limit: 48 << 20}, &limitedOutput{limit: 2 << 20}
	cmd.Stdout, cmd.Stderr = out, errout
	err = cmd.Run()
	if ctx.Err() != nil {
		return Result{}, ctx.Err()
	}
	if out.overflow || errout.overflow {
		return Result{}, errors.New("Git output limit exceeded")
	}
	var exited *exec.ExitError
	if err != nil && !errors.As(err, &exited) {
		return Result{}, err
	}
	return Result{cmd.ProcessState.ExitCode(), out.buffer.Bytes(), errout.buffer.Bytes()}, nil
}

func (g *Runner) RetryCRLF() bool {
	r, err := g.Run("config", "--local", "--get", "core.autocrlf")
	return err == nil && (r.Code == 1 || r.Code == 0 && len(bytes.TrimSpace(r.Stdout)) == 0)
}
