package modelrpc

import (
	"context"
	"encoding/json"
	"io"
	"strings"
	"testing"
	"time"
)

func TestStrictHostFrames(t *testing.T) {
	for _, data := range []string{
		`null`, `{}`, `{"op":"send","message":[1]}`,
		`{"op":"exec","command":"anything"}`,
		`{"op":"send","message":{"method":"x","id":true}}`,
		`{"op":"send","message":{"method":"x","id":1.5}}`,
		`{"op":"send","message":{"method":"x","id":1,"id":2}}`,
		`{"op":"send","op":"cancel","id":1}`,
		`{"op":"send","message":{"method":"x","result":null}}`,
		`{"op":"send","message":{"id":1,"error":{},"result":null}}`,
		`{"op":"send","message":{"jsonrpc":"1.0","method":"x"}}`,
		`{"op":"send","timeout_ms":-1,"message":{"method":"x"}}`,
		`{"op":"send","timeout_ms":9223372036855,"message":{"method":"x"}}`,
		`{"op":"send","ticket":0,"message":{"method":"x"}}`,
		`{"op":"send","extra":1,"message":{"method":"x"}}`,
		`{"op":"cancel","id":null}`, `{"op":"cancel","id":1}{}`,
	} {
		if _, ok := parseCommand([]byte(data), 4096); ok {
			t.Errorf("accepted %s", data)
		}
	}
	if _, ok := parseCommand([]byte(`{"op":"send","message":{"method":"x"}}`), 5); ok {
		t.Fatal("oversize message")
	}
	if idKey(json.RawMessage(`"\u0061"`)) != idKey(json.RawMessage(`"a"`)) {
		t.Fatal("escaped alias")
	}
}

type fixture struct {
	t              *testing.T
	host, model    *io.PipeWriter
	writes, events chan string
	done           chan string
}

type capture chan string

func (c capture) Write(data []byte) (int, error) { c <- string(data); return len(data), nil }

func start(t *testing.T, writer io.Writer) *fixture {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	h, host := io.Pipe()
	m, model := io.Pipe()
	f := &fixture{t, host, model, make(chan string, 16), make(chan string, 16), make(chan string, 1)}
	if writer == nil {
		writer = capture(f.writes)
	}
	t.Cleanup(func() { cancel(); host.Close(); model.Close() })
	go func() {
		f.done <- Relay(ctx, 4096, h, m, writer, func(b []byte) bool { f.events <- string(b); return true })
		h.Close()
		m.Close()
	}()
	return f
}

func (f *fixture) receive(ch chan string) string {
	f.t.Helper()
	select {
	case line := <-ch:
		return strings.TrimSpace(line)
	case <-time.After(2 * time.Second):
		f.t.Fatal("no frame")
	}
	return ""
}

func (f *fixture) send(w io.Writer, s string) {
	f.t.Helper()
	if _, err := io.WriteString(w, s+"\r\n"); err != nil {
		f.t.Fatal(err)
	}
}

func (f *fixture) expect(ch chan string, want string) {
	f.t.Helper()
	if got := f.receive(ch); got != want {
		f.t.Fatalf("got %s, want %s", got, want)
	}
}

func TestDuplexAndOutOfOrder(t *testing.T) {
	f := start(t, nil)
	f.send(f.host, `{"op":"send","ticket":10,"message":{"id":"1","method":"a"}}`)
	f.expect(f.writes, `{"id":1,"method":"a"}`)
	f.expect(f.events, `{"op":"sent","ticket":10}`)
	f.send(f.host, `{"op":"send","message":{"jsonrpc":"2.0","id":1,"method":"b"}}`)
	f.expect(f.writes, `{"id":2,"jsonrpc":"2.0","method":"b"}`)
	f.send(f.model, `not json`)
	f.send(f.model, `{"id":1,"method":"approve"}`)
	f.expect(f.events, `{"message":{"id":1,"method":"approve"},"op":"message"}`)
	f.send(f.host, `{"op":"send","message":{"id":1,"result":{"allow":false}}}`)
	f.expect(f.writes, `{"id":1,"result":{"allow":false}}`)
	f.send(f.model, `{"method":"update","params":{"val":9007199254740993}}`)
	f.expect(f.events, `{"message":{"method":"update","params":{"val":9007199254740993}},"op":"message"}`)
	f.send(f.model, `{"id":2,"error":{"code":-32000,"message":"example"}}`)
	f.expect(f.events, `{"message":{"error":{"code":-32000,"message":"example"},"id":1},"op":"message"}`)
	f.send(f.model, `{"id":1,"result":null}`)
	f.expect(f.events, `{"message":{"id":"1","result":null},"op":"message"}`)
	f.model.Close()
	f.expect(f.done, "model stdout closed")
}

func TestCancelledTimeoutAndLateReplies(t *testing.T) {
	f := start(t, nil)
	f.send(f.host, `{"op":"send","message":{"id":"same","method":"a"}}`)
	f.expect(f.writes, `{"id":1,"method":"a"}`)
	f.send(f.host, `{"op":"cancel","id":"same"}`)
	f.send(f.host, `{"op":"send","timeout_ms":40,"message":{"id":"same","method":"b"}}`)
	f.expect(f.writes, `{"id":2,"method":"b"}`)
	f.expect(f.events, `{"id":"same","op":"timeout"}`)
	f.send(f.host, `{"op":"send","message":{"id":"same","method":"c"}}`)
	f.expect(f.writes, `{"id":3,"method":"c"}`)
	f.send(f.model, `{"id":1,"result":"cancelled"}`)
	f.send(f.model, `{"id":2,"result":"expired"}`)
	f.send(f.model, `{"id":"3","result":"wrong ID type"}`)
	f.send(f.model, `{"id":3,"result":"ok"}`)
	f.expect(f.events, `{"message":{"id":"same","result":"ok"},"op":"message"}`)
	f.host.Close()
	f.expect(f.done, "")
}

func TestBlockedWrite(t *testing.T) {
	reader, w := io.Pipe()
	defer reader.Close()
	defer w.Close()
	f := start(t, w)
	f.send(f.host, `{"op":"send","timeout_ms":50,"message":{"id":5,"method":"a"}}`)
	f.expect(f.events, `{"id":5,"op":"timeout"}`)
	f.expect(f.done, "model write timed out")
}

func TestFailClosed(t *testing.T) {
	f := start(t, nil)
	f.send(f.model, strings.Repeat("x", 4096))
	// A CRLF ending would leave the last byte unread after early rejection.
	if _, err := io.WriteString(f.model, strings.Repeat("x", 4097)+"\n"); err != nil {
		t.Fatal(err)
	}
	f.expect(f.done, "model framing failed")
	f = start(t, nil)
	f.send(f.host, `{"op":"send","message":{"id":1,"method":"x"}}`)
	f.send(f.host, `{"op":"send","message":{"id":1,"method":"x"}}`)
	f.expect(f.done, "duplicate or excessive request")
	f = start(t, nil)
	f.send(f.host, `{"op":"send","message":{"id":1,"result":{"approved":true}}}`)
	f.expect(f.done, "unsolicited server reply")
}

func TestBlockedApprovalAndQueueLimit(t *testing.T) {
	reader, w := io.Pipe()
	defer reader.Close()
	defer w.Close()
	f := start(t, w)
	f.send(f.model, `{"method":"permission","id":1}`)
	f.expect(f.events, `{"message":{"id":1,"method":"permission"},"op":"message"}`)
	f.send(f.host, `{"op":"send","timeout_ms":50,"ticket":1,"message":{"id":1,"result":{"allow":true}}}`)
	f.expect(f.done, "model write timed out")
	if len(f.events) != 0 {
		t.Fatal("acknowledged a blocked approval")
	}
	f = start(t, w)
	for i := 0; i < maxQueued+2; i++ {
		f.send(f.host, `{"op":"send","message":{"method":"notify"}}`)
	}
	f.expect(f.done, "model write queue full")
}
