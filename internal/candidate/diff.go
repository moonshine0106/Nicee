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
	Status string
	Paths  []string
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

// Range uses immutable commits for every read, including paged diffs.
type Range struct{ Base, Head string }

func (q Range) read(g *gitexec.Runner, flag string) (string, error) {
	if !oid.MatchString(q.Base) || !oid.MatchString(q.Head) {
		return "", fmt.Errorf("candidate range requires full commit IDs")
	}
	r, err := g.Run("diff", flag, "--no-ext-diff", "--no-textconv", q.Base, q.Head, "--")
	if err != nil {
		return "", err
	}
	if r.Code != 0 {
		return "", fmt.Errorf("git diff %s failed for %s..%s: %s", flag, q.Base, q.Head, bytes.TrimSpace(r.Stderr))
	}
	return gitText(r.Stdout), nil
}

func (q Range) Text(g *gitexec.Runner) (string, error) { return q.read(g, "--no-color") }

type Changes struct {
	SHA256 string
	Files  []string
}

// Include both sides of copies and renames, even for paths containing newlines.
func (q Range) Inspect(g *gitexec.Runner) (Changes, error) {
	body, err := q.Text(g)
	if err != nil {
		return Changes{}, err
	}
	changes, err := listChanges(g, q.Base, q.Head)
	if err != nil {
		return Changes{}, err
	}
	if len(changes) > 0 && strings.TrimSpace(body) == "" {
		return Changes{}, fmt.Errorf("empty diff for changed files")
	}
	return Changes{SHA256: hash(body), Files: changedPaths(changes)}, nil
}

func changedPaths(changes []change) []string {
	files := []string{}
	seen := make(map[string]bool, len(changes))
	for _, change := range changes {
		for _, path := range change.Paths {
			if !seen[path] {
				seen[path] = true
				files = append(files, path)
			}
		}
	}
	return files
}
func hash(body string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(body))) }

type Page struct {
	Range
	Offset, Limit int
}

func (q Page) Read(g *gitexec.Runner) (map[string]any, error) {
	stat, err := q.read(g, "--stat")
	if err != nil {
		return nil, err
	}
	body, err := q.Text(g)
	if err != nil {
		return nil, err
	}
	return q.render(stat, body), nil
}
func (q Page) render(stat, body string) map[string]any {
	total := utf8.RuneCountInString(body)
	offset, limit := max(0, q.Offset), min(200000, max(1, q.Limit))
	begin := min(offset, total)
	end := begin + min(limit, total-begin)
	out := map[string]any{"diff_sha256": hash(body), "diff_stat": strings.TrimSpace(stat), "offset_chars": offset, "limit_chars": limit, "total_chars": total, "diff_chunk": substring(body, begin, end), "has_more": end < total, "next_offset": nil}
	if end < total {
		out["next_offset"] = end
	}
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
