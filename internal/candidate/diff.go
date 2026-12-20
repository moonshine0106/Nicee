package candidate

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"strings"
	"unicode/utf8"

	"nice.studio/mygo/internal/gitexec"
)

type change struct {
	Status string   `json:"status"`
	Paths  []string `json:"paths"`
}

func listChanges(g *gitexec.Runner, base, head string) ([]change, error) {
	r, err := g.Run("diff", "--name-status", "-M", "-C", "--find-copies-harder", "-z",
		"--no-ext-diff", "--no-textconv", base, head, "--")
	if err != nil {
		return nil, err
	}
	if r.Code != 0 {
		return nil, fmt.Errorf("git diff --name-status -M -z failed for %s..%s: %s", base, head, bytes.TrimSpace(r.Stderr))
	}
	return parseChanges(r.Stdout)
}

func parseChanges(data []byte) ([]change, error) {
	out := []change{}
	for len(data) > 0 {
		status, rest, ok := bytes.Cut(data, []byte{0})
		if !ok || len(status) == 0 {
			return nil, fmt.Errorf("malformed NUL-delimited diff status")
		}
		count := 1
		if status[0] == 'R' || status[0] == 'C' {
			count = 2
		}
		paths := make([]string, count)
		for i := range paths {
			var name []byte
			name, rest, ok = bytes.Cut(rest, []byte{0})
			if !ok || len(name) == 0 {
				return nil, fmt.Errorf("malformed NUL-delimited diff path")
			}
			paths[i] = decodeUTF8(name)
		}
		out = append(out, change{string(status), paths})
		data = rest
	}
	return out, nil
}

func versions(g *gitexec.Runner, q request) (row, error) {
	missing := row{"code": "ITERATION_SOURCE_COMMIT_MISSING"}
	for _, sha := range []string{q.Base, q.Head} {
		if !oid.MatchString(sha) {
			return missing, nil
		}
		r, err := g.Run("rev-parse", "--verify", "--end-of-options", sha+"^{commit}")
		if err != nil {
			return nil, err
		}
		if r.Code != 0 || string(bytes.TrimSpace(r.Stdout)) != sha {
			return missing, nil
		}
	}
	r, err := g.Run("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status", "-z", q.Base, q.Head, "--")
	if err != nil {
		return nil, err
	}
	if r.Code != 0 {
		return row{"code": "DIFF_UNAVAILABLE"}, nil
	}
	return versionChanges(r.Stdout)
}

func versionChanges(data []byte) (row, error) {
	changes := []row{}
	size := 0
	for len(data) > 0 {
		status, rest, ok := bytes.Cut(data, []byte{0})
		name, tail, complete := bytes.Cut(rest, []byte{0})
		if !ok || !complete || len(status) != 1 || len(name) == 0 {
			return nil, fmt.Errorf("malformed version diff")
		}
		size += len(name)
		if len(changes) >= 500 || size > 128000 {
			return row{"changes": changes, "truncated": true}, nil
		}
		changes = append(changes, row{"status": string(status), "path": decodeUTF8(name)})
		data = tail
	}
	return row{"changes": changes, "truncated": false}, nil
}

// Match Python's errors="replace": an incomplete multibyte prefix produces
// one replacement character, not one per byte. This affects receipt hashes.
func decodeUTF8(b []byte) string {
	if utf8.Valid(b) {
		return string(b)
	}
	var text strings.Builder
	for len(b) != 0 {
		r, n := utf8.DecodeRune(b)
		if r == utf8.RuneError && n == 1 {
			for n < len(b) && !utf8.FullRune(b[:n+1]) {
				n++
			}
		}
		text.WriteRune(r)
		b = b[n:]
	}
	return text.String()
}

func gitText(b []byte) string {
	s := decodeUTF8(b)
	return strings.ReplaceAll(strings.ReplaceAll(s, "\r\n", "\n"), "\r", "\n")
}

func names(s string) []string {
	files := []string{}
	for line := range strings.SplitSeq(s, "\n") {
		if name := strings.TrimSpace(line); name != "" {
			files = append(files, name)
		}
	}
	return files
}

func diff(g *gitexec.Runner, q request, page bool) (row, error) {
	read := func(flag string) (string, error) {
		r, err := g.Run("diff", flag, "--no-ext-diff", "--no-textconv", q.Base, q.Head, "--")
		if err != nil {
			return "", err
		}
		if r.Code != 0 {
			return "", fmt.Errorf("git diff %s failed for %s..%s: %s", flag, q.Base, q.Head, bytes.TrimSpace(r.Stderr))
		}
		return gitText(r.Stdout), nil
	}
	var files []string
	if !page {
		list, err := read("--name-only")
		if err != nil {
			return nil, err
		}
		files = names(list)
	}
	stat, err := read("--stat")
	if err != nil {
		return nil, err
	}
	body, err := read("--no-color")
	if err != nil {
		return nil, err
	}
	if len(files) > 0 && strings.TrimSpace(body) == "" {
		return nil, fmt.Errorf("git diff returned empty body despite %d changed files", len(files))
	}
	return renderDiff(q, page, files, stat, body), nil
}

func renderDiff(q request, page bool, files []string, stat, body string) row {
	total := utf8.RuneCountInString(body)
	out := row{"diff_sha256": fmt.Sprintf("%x", sha256.Sum256([]byte(body))), "diff_stat": strings.TrimSpace(stat)}
	if page {
		offset, limit := max(0, q.Offset), min(200000, max(1, q.Limit))
		begin := min(offset, total)
		end := begin + min(limit, total-begin)
		out["offset_chars"], out["limit_chars"], out["total_chars"] = offset, limit, total
		out["diff_chunk"], out["has_more"], out["next_offset"] = substring(body, begin, end), end < total, nil
		if end < total {
			out["next_offset"] = end
		}
		return out
	}
	out["changed_files"], out["diff_total_chars"] = files, total
	out["diff_complete"], out["diff_truncated"] = true, total > q.Limit
	if total > q.Limit {
		end := q.Limit
		if end < 0 {
			end = max(0, total+end)
		}
		body = substring(body, 0, end) + fmt.Sprintf("\n... [DIFF TRUNCATED: %d total chars > %d inline limit; inspect COMPLETE diff by fixed SHA via `git diff --no-color --no-ext-diff --no-textconv %s %s`]", total, q.Limit, q.Base, q.Head)
	}
	out["unified_diff"] = body
	return out
}

// Avoid allocating a []rune for the entirety of a large diff to serve a page.
func substring(s string, begin, end int) string {
	first, n := len(s), 0
	for i := range s {
		if n == begin {
			first = i
		}
		if n == end {
			return s[first:i]
		}
		n++
	}
	return s[first:]
}
