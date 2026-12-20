package approval

import (
	"encoding/json"
	"fmt"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"unicode/utf8"
)

func within(root, candidate string) bool {
	if !filepath.IsAbs(root) || !filepath.IsAbs(candidate) {
		return false
	}
	rel, err := filepath.Rel(root, candidate)
	return err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

func clean(p string) string {
	p = strings.ReplaceAll(p, `\`, "/")
	for strings.HasPrefix(p, "./") {
		p = p[2:]
	}
	return strings.TrimLeft(p, "/")
}

func protected(rel string, patterns []string) string {
	norm := strings.ToLower(clean(rel))
	for _, raw := range patterns {
		p := strings.ToLower(clean(raw))
		switch {
		case strings.HasSuffix(p, "/**"):
			if norm == p[:len(p)-3] || strings.HasPrefix(norm, p[:len(p)-2]) {
				return raw
			}
		case strings.HasSuffix(p, "/"):
			if norm == strings.TrimSuffix(p, "/") || strings.HasPrefix(norm, p) || strings.Contains("/"+norm, "/"+p) {
				return raw
			}
		default:
			// fnmatch scans the full relative path and basename. It allows
			// wildcards to cross directory boundaries for protected patterns.
			pattern := strings.ReplaceAll(p, "/", "\x00")
			for _, value := range []string{norm, path.Base(norm)} {
				ok, err := path.Match(pattern, strings.ReplaceAll(value, "/", "\x00"))
				if ok || err != nil {
					return raw
				}
			}
		}
	}
	return ""
}

var drive = regexp.MustCompile(`^[A-Za-z]:`)

type matchers []*regexp.Regexp

func (p Policy) globs() matchers {
	var raw []string
	if json.Unmarshal([]byte(p.Globs), &raw) != nil || len(raw) > 64 {
		return nil
	}
	var out matchers
	for _, item := range raw {
		item = strings.ReplaceAll(strings.TrimSpace(item), `\`, "/")
		if utf8.RuneCountInString(item) > 256 || strings.ContainsAny(item, "\x00\r\n") || strings.HasPrefix(item, "/") || drive.MatchString(item) {
			return nil
		}
		parts := strings.FieldsFunc(clean(item), func(r rune) bool { return r == '/' })
		if len(parts) == 0 {
			return nil
		}
		var b strings.Builder
		if runtime.GOOS == "windows" {
			b.WriteString("(?i)")
		}
		b.WriteString("^")
		for i, seg := range parts {
			last := i == len(parts)-1
			switch seg {
			case ".", "..":
				return nil
			case "**":
				if last {
					b.WriteString(".*")
				} else {
					b.WriteString("(.+/)?")
				}
			default:
				for _, r := range seg {
					switch r {
					case '*':
						b.WriteString("[^/]*")
					case '?':
						b.WriteString("[^/]")
					default:
						b.WriteString(regexp.QuoteMeta(string(r)))
					}
				}
				if !last {
					b.WriteString("/")
				}
			}
		}
		b.WriteString("$")
		matcher, err := regexp.Compile(b.String())
		if err != nil {
			return nil
		}
		out = append(out, matcher)
	}
	return out
}

func (m matchers) matches(rel string) bool {
	for _, re := range m {
		if re.MatchString(rel) {
			return true
		}
	}
	return false
}

func ambiguousWindowsPath(raw string) bool {
	if runtime.GOOS != "windows" {
		return false
	}
	volume := filepath.VolumeName(raw)
	if volume != "" && !filepath.IsAbs(raw) {
		return true
	}
	name := strings.ReplaceAll(raw[len(volume):], "\\", "/")
	for _, segment := range strings.Split(name, "/") {
		if segment == "" || segment == "." || segment == ".." {
			continue
		}
		if !filepath.IsLocal(segment) || strings.HasSuffix(segment, ".") || strings.HasSuffix(segment, " ") {
			return true
		}
	}
	return false
}

func (s Snapshot) checkPath(t PathFact, policyMode bool, globs matchers) Outcome {
	prefix := "Hard-denied: "
	if policyMode {
		prefix = "Hard-denied by policy path guard: "
	}
	raw := strings.TrimSpace(t.Raw)
	if raw == "" {
		return deny(prefix + "Empty or missing target path.")
	}
	if raw != t.Raw || strings.ContainsAny(raw, "*?\x00\r\n") || ambiguousWindowsPath(raw) {
		return deny(prefix + fmt.Sprintf("Ambiguous wildcard or control character in target path `%s`.", raw))
	}
	if strings.Contains("/"+strings.ReplaceAll(raw, `\`, "/")+"/", "/../") {
		return deny(prefix + fmt.Sprintf("Path traversal (`..`) rejected in target path `%s`.", raw))
	}
	if !within(s.Root, t.Resolved) {
		return deny(prefix + fmt.Sprintf("Target path `%s` resolves outside isolated worktree `%s` (`%s`).", raw, s.Root, t.Resolved))
	}
	for _, froot := range s.Forbidden {
		if !filepath.IsAbs(froot) || within(froot, t.Resolved) {
			return deny(fmt.Sprintf("Hard-denied: target `%s` touches forbidden root `%s`.", t.Resolved, froot))
		}
	}
	rel, _ := filepath.Rel(s.Root, t.Resolved)
	rel = filepath.ToSlash(rel)
	if rel == "." || strings.EqualFold(strings.SplitN(rel, "/", 2)[0], ".git") {
		return deny(prefix + "Forbidden worktree metadata or root.")
	}
	if !policyMode {
		if pat := protected(rel, s.Protected); pat != "" {
			return prompt(fmt.Sprintf("%s (%s)", rel, pat))
		}
		return allow("OK")
	}
	if pat := protected(rel, s.PolicyProtected); pat != "" {
		return prompt(fmt.Sprintf("Protected path `%s` (pattern `%s`) cannot be pre-authorized by project policy; human confirmation required.", rel, pat))
	}
	if globs.matches(rel) {
		return allow(fmt.Sprintf("Path `%s` authorized by signed project policy `%s`.", rel, s.Policy.ID))
	}
	return prompt(fmt.Sprintf("Path `%s` is outside project policy `allowed_write_globs`; human confirmation required.", rel))
}

type DiffResult struct {
	Valid  bool
	Reason string
	Paths  []string
}

func CheckDiff(globsJSON string, protectedPaths, files []string) DiffResult {
	paths := []string{}
	result := func(why string) DiffResult { return DiffResult{why == "OK", why, paths} }
	if protectedPaths == nil || files == nil {
		return result("INVALID_APPROVAL_SNAPSHOT")
	}
	if len(files) == 0 {
		return result("POLICY_AUTO_MERGE_EMPTY_DIFF")
	}
	globs := Policy{Globs: globsJSON}.globs()
	seen := map[string]bool{}
	for _, raw := range files {
		if strings.ContainsAny(raw, "\x00\r\n") || strings.HasPrefix(raw, "/") || strings.HasPrefix(raw, `\`) || drive.MatchString(raw) || ambiguousWindowsPath(raw) {
			return result("POLICY_AUTO_MERGE_INVALID_PATH:" + raw)
		}
		norm := clean(raw)
		for i, seg := range strings.Split(norm, "/") {
			if seg == "" || seg == "." || seg == ".." || (i == 0 && strings.EqualFold(seg, ".git")) {
				return result("POLICY_AUTO_MERGE_FORBIDDEN_PATH:" + norm)
			}
		}
		if !seen[norm] {
			paths = append(paths, norm)
			seen[norm] = true
		}
		if pat := protected(norm, protectedPaths); pat != "" {
			return result(fmt.Sprintf("POLICY_AUTO_MERGE_PROTECTED_PATH:%s (%s)", norm, pat))
		}
		if !globs.matches(norm) {
			return result("POLICY_AUTO_MERGE_PATH_OUT_OF_SCOPE:" + norm)
		}
	}
	return result("OK")
}
