// Package modelrpc owns JSON-RPC framing and request lifetimes. The host
// performs provider-specific dispatch, including approval decisions.
package modelrpc

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"strconv"
	"time"
	"unicode/utf8"
)

const (
	MaxLimit = 64 << 20
	Envelope = 4096
	maxID    = 1024
)

type frame struct {
	data []byte
	err  bool
}

// One unbuffered reader per pipe. Account for both LF and CRLF separately
// from payload length. Scanner never allocates based on an untrusted length.
func readFrames(ctx context.Context, r io.Reader, limit int) <-chan frame {
	out := make(chan frame)
	go func() {
		defer close(out)
		s := bufio.NewScanner(r)
		s.Buffer(make([]byte, min(limit+2, 64<<10)), limit+2)
		// Preserve CR in CRLF for byte-for-byte stream-json forwarding.
		s.Split(func(data []byte, eof bool) (int, []byte, error) {
			if i := bytes.IndexByte(data, '\n'); i >= 0 {
				return i + 1, data[:i], nil
			}
			if eof && len(data) > 0 {
				return len(data), data, nil
			}
			return 0, nil, nil
		})
		for s.Scan() {
			if len(bytes.TrimSuffix(s.Bytes(), []byte{'\r'})) > limit {
				select {
				case out <- frame{err: true}:
				case <-ctx.Done():
				}
				return
			}
			select {
			case out <- frame{data: bytes.Clone(s.Bytes())}:
			case <-ctx.Done():
				return
			}
		}
		if s.Err() != nil {
			select {
			case out <- frame{err: true}:
			case <-ctx.Done():
			}
		}
	}()
	return out
}

func streamLine(data []byte) []byte {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 || trimmed[0] != '{' || !utf8.Valid(data) || !json.Valid(data) {
		return nil
	}
	return append(data, '\n')
}

type object map[string]json.RawMessage

// Reject duplicate routing fields instead of relying on last-key-wins or
// struct field case folding. Keep payloads raw, including large numbers.
func parseObject(data []byte) object {
	d := json.NewDecoder(bytes.NewReader(data))
	if tok, err := d.Token(); err != nil || tok != json.Delim('{') {
		return nil
	}
	obj := make(object)
	for d.More() {
		key, err := d.Token()
		name, ok := key.(string)
		if err != nil || !ok || obj[name] != nil || len(obj) >= 64 {
			return nil
		}
		var raw json.RawMessage
		if d.Decode(&raw) != nil {
			return nil
		}
		obj[name] = raw
	}
	if _, err := d.Token(); err != nil || len(bytes.TrimSpace(data[d.InputOffset():])) != 0 {
		return nil
	}
	return obj
}

func encode(v any) []byte {
	var buf bytes.Buffer
	e := json.NewEncoder(&buf)
	e.SetEscapeHTML(false)
	if err := e.Encode(v); err != nil {
		return nil
	}
	return buf.Bytes()
}

func stringValue(raw json.RawMessage) (s string) {
	if len(raw) > 0 && raw[0] == '"' {
		_ = json.Unmarshal(raw, &s)
	}
	return
}

// Prefix strings to distinguish 1 from "1", but treat "\u0061" and "a"
// as the same ID. Do not convert IDs or payloads through float64.
func idKey(raw json.RawMessage) string {
	if len(raw) == 0 || len(raw) > maxID {
		return ""
	}
	if raw[0] == '"' {
		return "s" + stringValue(raw)
	}
	if n, err := strconv.ParseInt(string(raw), 10, 64); err == nil {
		return strconv.FormatInt(n, 10)
	}
	return ""
}

type kind int

const (
	invalid kind = iota
	notification
	request
	response
)

func (obj object) classify() kind {
	if v := obj["jsonrpc"]; v != nil && stringValue(v) != "2.0" {
		return invalid
	}
	id := obj["id"]
	if id != nil && idKey(id) == "" {
		return invalid
	}
	hasResult := obj["result"] != nil
	hasError := obj["error"] != nil && string(obj["error"]) != "null"
	if method := obj["method"]; method != nil {
		if stringValue(method) == "" || hasResult || obj["error"] != nil {
			return invalid
		}
		if params := obj["params"]; params != nil && params[0] != '{' && params[0] != '[' && string(params) != "null" {
			return invalid
		}
		if id == nil {
			return notification
		}
		return request
	}
	if id != nil && hasResult != hasError && obj["params"] == nil {
		return response
	}
	return invalid
}

type command struct {
	cancel  string
	message object
	timeout time.Duration
	ticket  int64
}

func parseCommand(data []byte, limit int) (command, bool) {
	var c command
	if !utf8.Valid(data) {
		return c, false
	}
	obj := parseObject(data)
	switch stringValue(obj["op"]) {
	case "cancel":
		c.cancel = idKey(obj["id"])
		return c, c.cancel != "" && len(obj) == 2
	case "send":
		for k := range obj {
			switch k {
			case "op", "message", "ticket", "timeout_ms":
			default:
				return c, false
			}
		}
		if raw := obj["ticket"]; raw != nil {
			if json.Unmarshal(raw, &c.ticket) != nil || c.ticket <= 0 {
				return c, false
			}
		}
		if raw := obj["timeout_ms"]; raw != nil {
			ms, err := strconv.ParseInt(string(raw), 10, 64)
			if err != nil || ms < 0 || ms > int64((1<<63-1)/time.Millisecond) {
				return c, false
			}
			c.timeout = time.Duration(ms) * time.Millisecond
		}
		raw := obj["message"]
		if len(raw) > limit {
			return c, false
		}
		c.message = parseObject(raw)
		return c, c.message.classify() != invalid
	default:
		return c, false
	}
}
