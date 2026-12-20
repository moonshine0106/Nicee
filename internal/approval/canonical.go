package approval

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
)

func Digest(s string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(s))) }

// Python uses ensure_ascii=False and compact separators. Match literal Unicode
// line separators too, without modifying escaped backslash-u text.
var separators = strings.NewReplacer(`\\`, `\\`, `\u2028`, "\u2028", `\u2029`, "\u2029")

func CanonicalJSON(v any) string {
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return ""
	}
	return separators.Replace(strings.TrimSuffix(out.String(), "\n"))
}

// The list digest only covers three fields. Check the complete stored objects,
// including each argv_json and argv_sha256, before trusting that digest.
func ValidGates(raw, expected string) bool {
	type gate struct {
		Index int      `json:"gate_index"`
		Name  string   `json:"gate_name"`
		Argv  []string `json:"argv"`
	}
	var rows []map[string]any
	if json.Unmarshal([]byte(raw), &rows) != nil || rows == nil {
		return false
	}
	gates := make([]gate, 0, len(rows))
	for i, row := range rows {
		name, _ := row["gate_name"].(string)
		args, _ := row["argv"].([]any)
		if len(row) != 5 || row["gate_index"] != float64(i) || name == "" || len(args) == 0 {
			return false
		}
		argv := make([]string, len(args))
		for j, value := range args {
			arg, ok := value.(string)
			if !ok {
				return false
			}
			argv[j] = arg
		}
		s := CanonicalJSON(argv)
		if strings.TrimSpace(argv[0]) == "" || row["argv_json"] != s || row["argv_sha256"] != Digest(s) {
			return false
		}
		gates = append(gates, gate{i, name, argv})
	}
	return Digest(CanonicalJSON(gates)) == expected
}

// PolicyVersion binds the immutable v1 terms. SQLite returns int64 for
// integer and boolean columns, while the broker uses typed Go values.
func PolicyVersion(fields map[string]any) string {
	terms := map[string]any{"schema": "nice.project_policy.v1"}
	for _, key := range []string{"repo_common_dir_sha256", "target_branch", "allowed_write_globs_json",
		"allowed_command_prefixes_json", "frozen_gate_commands_sha256", "expires_at"} {
		value, ok := fields[key].(string)
		if !ok {
			return ""
		}
		terms[key] = value
	}
	for _, key := range []string{"max_calls_per_mission", "max_concurrency"} {
		switch n := fields[key].(type) {
		case int, int64:
			terms[key] = n
		default:
			return ""
		}
	}
	for _, key := range []string{"allow_network", "auto_merge_local"} {
		switch b := fields[key].(type) {
		case bool:
			terms[key] = b
		case int64:
			if b != 0 && b != 1 {
				return ""
			}
			terms[key] = b == 1
		default:
			return ""
		}
	}
	return Digest(CanonicalJSON(terms))
}
