package providers

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"nice.studio/mygo/internal/winjob"
)

type process struct {
	cmd      *exec.Cmd
	job      *winjob.Job
	input    io.WriteCloser
	output   *bufio.Scanner
	stop     func() bool
	ctx      context.Context
	messages chan Object
	closed   chan struct{}
	fault    error
}

func childEnv(provider string) []string {
	names := "SYSTEMROOT COMSPEC WINDIR USERPROFILE HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES TEMP TMP TMPDIR PATH PATHEXT HOME LANG LC_ALL HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME"
	switch provider {
	case dsh:
		names += " DSH_HOME OPENKODO_API_KEY"
	case code:
		names += " CODEX_HOME OPENAI_API_KEY"
	case claude:
		names += " CLAUDE_CONFIG_DIR ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN"
	}
	var env []string
	for _, k := range strings.Fields(names) {
		if v, ok := os.LookupEnv(k); ok {
			env = append(env, k+"="+v)
		}
	}
	return env
}
func (s *session) start(argv []string) error {
	if err := s.ctx.Err(); err != nil {
		return err
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = s.Dir
	cmd.Env = childEnv(s.provider)
	if s.provider == dsh && s.ReadOnly {
		cmd.Env = append(cmd.Env, "DSH_PERMISSION_MODE=read-only")
	}
	in, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		in.Close()
		return err
	}
	job, err := winjob.Start(cmd)
	if err != nil {
		in.Close()
		out.Close()
		return errors.New("模型进程启动失败")
	}
	p := &process{cmd: cmd, job: job, input: in, output: bufio.NewScanner(out), ctx: s.ctx}
	p.output.Buffer(make([]byte, 65536), 16<<20)
	p.stop = context.AfterFunc(s.ctx, func() { _ = job.Terminate() })
	s.proc = p
	return nil
}
func (p *process) close() {
	if p.closed != nil {
		close(p.closed)
	}
	p.stop()
	_ = p.job.Terminate()
	p.input.Close()
	_ = p.cmd.Wait()
	p.job.WaitEmpty(time.Second)
	p.job.Close()
}
func (p *process) send(m Object) error {
	if e := p.ctx.Err(); e != nil {
		return e
	}
	b, e := json.Marshal(m)
	if e != nil || len(b) > 16<<20 {
		return protocol
	}
	timer := time.AfterFunc(10*time.Second, func() { _ = p.job.Terminate() })
	defer timer.Stop()
	if _, e = p.input.Write(append(b, '\n')); e != nil {
		return protocol
	}
	return nil
}
func (p *process) read() (Object, error) {
	if p.fault != nil {
		return nil, p.fault
	}
	if e := p.ctx.Err(); e != nil {
		return nil, e
	}
	if p.messages == nil {
		p.messages = make(chan Object)
		p.closed = make(chan struct{})
		go func() {
			defer close(p.messages)
			for p.output.Scan() {
				m, e := decode(p.output.Bytes())
				if e != nil {
					return
				}
				select {
				case p.messages <- m:
				case <-p.closed:
					return
				case <-p.ctx.Done():
					return
				}
			}
		}()
	}
	select {
	case <-p.ctx.Done():
		return nil, p.ctx.Err()
	case m, ok := <-p.messages:
		if !ok {
			return nil, protocol
		}
		return m, nil
	}
}

// Reject duplicate routing fields and preserve JSON-RPC IDs without float64 rounding.
func decode(b []byte) (Object, error) {
	if !utf8.Valid(b) {
		return nil, protocol
	}
	d := json.NewDecoder(bytes.NewReader(b))
	d.UseNumber()
	tok, err := d.Token()
	if err != nil || tok != json.Delim('{') {
		return nil, protocol
	}
	m := Object{}
	for d.More() {
		k, err := d.Token()
		name, ok := k.(string)
		if err != nil || !ok {
			return nil, protocol
		}
		if _, seen := m[name]; seen {
			return nil, protocol
		}
		var v any
		if d.Decode(&v) != nil {
			return nil, protocol
		}
		m[name] = v
	}
	if _, e := d.Token(); e != nil || len(bytes.TrimSpace(b[d.InputOffset():])) != 0 {
		return nil, protocol
	}
	return m, nil
}
func (s *session) cliJSON(argv []string) (any, error) {
	q := session{ctx: s.ctx, Request: s.Request, provider: s.provider}
	if err := q.start(argv); err != nil {
		return nil, err
	}
	defer q.proc.close()
	var out bytes.Buffer
	for q.proc.output.Scan() {
		if out.Len()+len(q.proc.output.Bytes()) > 1<<20 {
			return nil, protocol
		}
		out.Write(q.proc.output.Bytes())
		out.WriteByte('\n')
	}
	var v any
	if q.proc.output.Err() != nil || json.Unmarshal(out.Bytes(), &v) != nil {
		return nil, protocol
	}
	return v, nil
}
func (s *session) call(method string, params Object) (Object, error) {
	s.seq++
	frame := Object{"jsonrpc": "2.0", "id": s.seq, "method": method, "params": params}
	if err := s.proc.send(frame); err != nil {
		return nil, err
	}
	for {
		m, err := s.proc.read()
		if err != nil {
			return nil, err
		}
		if _, ok := m["method"]; ok {
			if err := s.event(m); err != nil {
				return nil, err
			}
			continue
		}
		if m["id"] != json.Number(strconv.Itoa(s.seq)) || m["error"] != nil {
			return nil, protocol
		}
		if m["result"] == nil && (method == "session/set_model" || method == "session/set_mode") {
			return Object{}, nil
		}
		if obj(m["result"]) == nil {
			return nil, protocol
		}
		return obj(m["result"]), nil
	}
}
func (s *session) event(m Object) error {
	method := str(m["method"])
	params := obj(m["params"])
	if method == "" || m["result"] != nil || m["error"] != nil {
		return protocol
	}
	if id, ok := m["id"]; ok {
		switch id.(type) {
		case string, json.Number:
		default:
			return protocol
		}
		response := Object{"jsonrpc": "2.0", "id": id}
		if s.onRequest == nil {
			response["error"] = Object{"code": -32601, "message": "unsupported request"}
		} else {
			result, err := s.onRequest(method, params)
			if err != nil {
				return err
			}
			if result == nil {
				response["error"] = Object{"code": -32601, "message": "unsupported request"}
			} else {
				response["result"] = result
			}
		}
		if s.proc.fault != nil {
			return s.proc.fault
		}
		return s.proc.send(response)
	}
	if s.onEvent != nil {
		return s.onEvent(method, params)
	}
	return nil
}
func normalize(raw Object) Object {
	out := Object{"observation": "unknown"}
	for key, aliases := range map[string][]string{
		"input_tokens": {"input_tokens", "inputTokens"}, "output_tokens": {"output_tokens", "outputTokens"},
		"total_tokens": {"total_tokens", "totalTokens"}, "reasoning_tokens": {"thoughtTokens", "reasoningOutputTokens", "reasoning_tokens"},
		"cached_input_tokens": {"cached_input_tokens", "cachedInputTokens", "cachedReadTokens", "cache_read_input_tokens"},
		"cache_write_tokens":  {"cache_write_tokens", "cachedWriteTokens", "cache_creation_input_tokens"},
	} {
		for _, name := range aliases {
			if n, ok := raw[name].(json.Number); ok {
				if v, e := n.Int64(); e == nil && v >= 0 {
					out[key] = v
					out["observation"] = "observed"
					break
				}
			}
		}
	}
	if out["total_tokens"] == nil && out["input_tokens"] != nil && out["output_tokens"] != nil {
		total := out["input_tokens"].(int64) + out["output_tokens"].(int64)
		for _, key := range []string{"cache_read_input_tokens", "cache_creation_input_tokens"} {
			if n, ok := raw[key].(json.Number); ok {
				v, _ := n.Int64()
				if v > 0 {
					total += v
				}
			}
		}
		if total >= 0 {
			out["total_tokens"] = total
		}
	}
	return out
}
