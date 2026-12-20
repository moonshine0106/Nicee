// Command nice-scheduler computes decisions from immutable, transaction-local
// snapshots. The worker owns the database transaction and commits with CAS.
// There is no private queue or lease here that could outlive the database owner.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"strings"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/consent"
	"nice.studio/mygo/internal/dag"
	"nice.studio/mygo/internal/orchestration"
	"nice.studio/mygo/internal/queue"
	"nice.studio/mygo/internal/recovery"
)

const frameLimit = 4 << 20

type request struct {
	ID      uint64          `json:"id"`
	Op      string          `json:"op"`
	Payload json.RawMessage `json:"payload"`
}
type reply struct {
	ID     uint64 `json:"id"`
	OK     bool   `json:"ok"`
	Result any    `json:"result,omitempty"`
}

func decide(r request) (any, error) {
	family, _, _ := strings.Cut(r.Op, ".")
	switch family {
	case "workflow":
		return orchestration.Decide(r.Op, r.Payload)
	case "approval":
		return approval.Decide(r.Op, r.Payload)
	case "consent":
		return consent.Decide(r.Op, r.Payload)
	case "dag":
		return dag.Handle(r.Op, r.Payload)
	case "queue":
		return queue.Handle(r.Op, r.Payload)
	case "recovery":
		return recovery.Handle(r.Op, r.Payload)
	}
	return nil, errors.New("unknown operation")
}

func serve(in io.Reader, out io.Writer) error {
	scanner := bufio.NewScanner(in)
	scanner.Buffer(make([]byte, 16<<10), frameLimit)
	counts := map[string]uint64{}
	var last uint64
	for scanner.Scan() {
		var r request
		if err := json.Unmarshal(scanner.Bytes(), &r); err != nil || r.ID <= last || len(r.Op) > 64 || !bytes.HasPrefix(r.Payload, []byte("{")) {
			return errors.New("invalid scheduler frame")
		}
		last = r.ID
		var result any
		var err error
		if r.Op == "system.stats" {
			result = map[string]any{"protocol": 1, "decisions": counts}
		} else {
			result, err = decide(r)
			if err == nil {
				counts[r.Op]++
			} else {
				// Do not echo payloads or local paths into the worker's error stream.
				result = nil
			}
		}
		buf, encErr := json.Marshal(reply{r.ID, err == nil, result})
		if encErr != nil || len(buf) >= frameLimit {
			return errors.New("invalid scheduler result")
		}
		if _, err = out.Write(append(buf, '\n')); err != nil {
			return err
		}
	}
	return scanner.Err()
}

func main() {
	if len(os.Args) != 1 || serve(os.Stdin, os.Stdout) != nil {
		os.Exit(1)
	}
}
