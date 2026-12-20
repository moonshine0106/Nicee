package modelrpc

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"strconv"
	"time"
	"unicode/utf8"
)

const (
	maxPending = 1024
	maxQueued  = 128
)

type call struct {
	id        json.RawMessage
	key, wire string
	expires   time.Time
	started   bool
}

type write struct {
	data    []byte
	call    *call
	ticket  int64
	expires time.Time
}

// One event loop owns both ID spaces and all deadlines. Reads and the one
// outstanding write can block on OS pipes without blocking the event loop.
type relay struct {
	limit          int
	stream         bool
	emit           func([]byte) bool
	next           uint64
	byHost, byWire map[string]*call
	server         map[string]bool
	queue          []*write
	queuedBytes    int
	active         *write
	written        chan error
}

func (r *relay) forget(c *call) {
	delete(r.byHost, c.key)
	delete(r.byWire, c.wire)
}

func (r *relay) fromHost(data []byte) string {
	received := time.Now()
	if r.stream {
		line := streamLine(data)
		if line == nil {
			return "invalid host stream"
		}
		return r.enqueue(&write{data: line})
	}
	cmd, ok := parseCommand(data, r.limit)
	if !ok {
		return "invalid host frame"
	}
	if cmd.cancel != "" {
		if c := r.byHost[cmd.cancel]; c != nil {
			r.forget(c)
			if !c.started {
				for i, w := range r.queue {
					if w.call == c {
						if w.ticket != 0 {
							return "cancelled before write"
						}
						r.queuedBytes -= len(w.data)
						r.queue = append(r.queue[:i], r.queue[i+1:]...)
						break
					}
				}
			}
		}
		return ""
	}
	m := cmd.message
	w := &write{ticket: cmd.ticket}
	if cmd.timeout > 0 {
		w.expires = received.Add(cmd.timeout)
	}
	key := idKey(m["id"])
	switch m.classify() {
	case request:
		if r.byHost[key] != nil || len(r.byHost) >= maxPending {
			return "duplicate or excessive request"
		}
		// Never reuse a wire ID, even after a cancellation or timeout.
		r.next++
		wire := strconv.FormatUint(r.next, 10)
		w.call = &call{id: m["id"], key: key, wire: wire, expires: w.expires}
		r.byHost[key], r.byWire[wire] = w.call, w.call
		m["id"] = json.RawMessage(wire)
	case response:
		if !r.server[key] {
			return "unsolicited server reply"
		}
		delete(r.server, key)
	}
	w.data = encode(m)
	if len(w.data) == 0 || len(w.data) > r.limit+1 {
		return "invalid model write size"
	}
	return r.enqueue(w)
}

func (r *relay) enqueue(w *write) string {
	r.queuedBytes += len(w.data)
	if len(r.queue) >= maxQueued || r.queuedBytes > MaxLimit+2 {
		return "model write queue full"
	}
	r.queue = append(r.queue, w)
	return ""
}

func (r *relay) fromModel(data []byte) string {
	if r.stream {
		line := streamLine(data)
		if line == nil {
			return "invalid model stream"
		}
		if !r.emit(line) {
			return "host output unavailable"
		}
		return ""
	}
	data = bytes.TrimSpace(data)
	// Providers can print text diagnostics or non-RPC JSON during startup.
	if len(data) == 0 || data[0] != '{' || !json.Valid(data) {
		return ""
	}
	if !utf8.Valid(data) {
		return "invalid model encoding"
	}
	m := parseObject(data)
	if m == nil {
		return "invalid model object"
	}
	key := idKey(m["id"])
	switch m.classify() {
	case response:
		c := r.byWire[key]
		if c == nil || !c.started {
			return ""
		} // unknown, late or duplicate response
		r.forget(c)
		// A ready timer and a response can win select in either order.
		if !c.expires.IsZero() && !time.Now().Before(c.expires) {
			return r.send(map[string]any{"op": "timeout", "id": c.id})
		}
		m["id"] = c.id
	case request:
		if r.server[key] || len(r.server) >= maxPending {
			return "duplicate or excessive server request"
		}
		r.server[key] = true
	case notification:
	default:
		if m["id"] == nil && m["method"] == nil {
			return ""
		}
		return "invalid model message"
	}
	return r.send(map[string]any{"op": "message", "message": m})
}

func (r *relay) send(event any) string {
	line := encode(event)
	if len(line) == 0 || len(line) > r.limit+Envelope+1 || !r.emit(line) {
		return "host output unavailable"
	}
	return ""
}

func (r *relay) deadlines(now time.Time) (time.Time, string) {
	var next time.Time
	consider := func(t time.Time) {
		if !t.IsZero() && (next.IsZero() || t.Before(next)) {
			next = t
		}
	}
	for _, c := range r.byHost {
		if !c.expires.IsZero() && !now.Before(c.expires) {
			r.forget(c)
			if reason := r.send(map[string]any{"op": "timeout", "id": c.id}); reason != "" {
				return next, reason
			}
		} else {
			consider(c.expires)
		}
	}
	if r.active != nil {
		consider(r.active.expires)
	}
	for _, w := range r.queue {
		consider(w.expires)
	}
	if !next.IsZero() && !now.Before(next) {
		// A blocked Write can have partially delivered the request. Continuing
		// could release stale approval bytes or corrupt the next NDJSON line.
		return next, "model write timed out"
	}
	return next, ""
}

// Relay returns a fixed diagnostic (empty on orderly host EOF). Caller owns
// all pipes, cancels on parent exit, and kills the job on return. emit must
// enqueue one complete line without blocking, returning false on overload.
func Relay(ctx context.Context, limit int, host, model io.Reader, input io.Writer, emit func([]byte) bool) string {
	return run(ctx, limit, host, model, input, emit, nil)
}

// Stream passes raw NDJSON objects in both directions. Do not re-encode
// Claude control messages or inject JSON-RPC envelopes and lifecycle events.
func Stream(ctx context.Context, limit int, host, model io.Reader, input io.WriteCloser, emit func([]byte) bool) string {
	return run(ctx, limit, host, model, input, emit, input.Close)
}

func run(ctx context.Context, limit int, host, model io.Reader, input io.Writer, emit func([]byte) bool, closeStream func() error) string {
	if limit < 1 || limit > MaxLimit {
		return "invalid frame limit"
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	r := relay{limit: limit, stream: closeStream != nil, emit: emit, byHost: make(map[string]*call), byWire: make(map[string]*call),
		server: make(map[string]bool), written: make(chan error, 1)}
	hostLimit := limit + Envelope
	if r.stream {
		hostLimit = limit
	}
	h, m := readFrames(ctx, host, hostLimit), readFrames(ctx, model, limit)
	var drain <-chan time.Time
	timer := time.NewTimer(time.Hour)
	defer timer.Stop()
	for {
		if h == nil && r.active == nil && len(r.queue) == 0 && closeStream != nil {
			go closeStream()
			closeStream = nil
		}
		next, reason := r.deadlines(time.Now())
		if reason != "" {
			return reason
		}
		var wake <-chan time.Time
		if !next.IsZero() {
			timer.Reset(time.Until(next))
			wake = timer.C
		}
		if r.active == nil && len(r.queue) > 0 {
			w := r.queue[0]
			r.queue[0] = nil
			r.queue = r.queue[1:]
			r.queuedBytes -= len(w.data)
			r.active = w
			if w.call != nil {
				w.call.started = true
			}
			go func() {
				n, err := input.Write(w.data)
				if err == nil && n != len(w.data) {
					err = io.ErrShortWrite
				}
				r.written <- err
			}()
		}
		select {
		case <-ctx.Done():
			return "session closed"
		case <-drain:
			return "stream drain timed out"
		case <-wake:
			continue
		case f, ok := <-h:
			if !ok {
				if r.stream {
					// Deliver the last input line and allow the model to
					// send a final answer after its stdin is closed.
					h = nil
					drain = time.After(time.Second)
					continue
				}
				return ""
			}
			if f.err {
				return "host framing failed"
			}
			reason = r.fromHost(f.data)
		case f, ok := <-m:
			if !ok {
				return "model stdout closed"
			}
			if f.err {
				return "model framing failed"
			}
			reason = r.fromModel(f.data)
		case err := <-r.written:
			if err != nil {
				return "model write failed"
			}
			if r.active.ticket != 0 {
				reason = r.send(map[string]any{"op": "sent", "ticket": r.active.ticket})
			}
			r.active = nil
		}
		if reason != "" {
			return reason
		}
	}
}
