package providers

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"time"
)

func inside(root, target string) bool {
	rel, e := filepath.Rel(root, target)
	return e == nil && (rel == "." || filepath.IsLocal(rel))
}

// Resolve the longest existing parent. An unresolved junction, network path,
// NTFS stream, wildcard or traversal component cannot be authorized.
func (s *session) resolve(raw string) (string, bool) {
	if raw == "" || strings.TrimSpace(raw) != raw || strings.ContainsAny(raw, "*?\x00\r\n") || strings.HasPrefix(raw, `\\`) {
		return "", false
	}
	if !filepath.IsAbs(raw) && !filepath.IsLocal(raw) {
		return "", false
	}
	for _, part := range strings.Split(filepath.ToSlash(raw[len(filepath.VolumeName(raw)):]), "/") {
		if part == "." || part == "" {
			continue
		}
		if part == ".." || !filepath.IsLocal(part) || strings.TrimRight(part, " .") != part || strings.EqualFold(part, ".git") {
			return "", false
		}
	}
	path := raw
	if !filepath.IsAbs(path) {
		path = filepath.Join(s.Dir, path)
	}
	if !inside(s.Dir, path) {
		return "", false
	}
	rest := ""
	for {
		_, err := os.Lstat(path)
		if err == nil {
			break
		}
		if !os.IsNotExist(err) || filepath.Dir(path) == path {
			return "", false
		}
		rest = filepath.Join(filepath.Base(path), rest)
		path = filepath.Dir(path)
	}
	real, e := filepath.EvalSymlinks(path)
	if e != nil {
		return "", false
	}
	real = filepath.Join(real, rest)
	if !inside(s.Dir, real) || inside(filepath.Join(s.Dir, ".git"), real) {
		return "", false
	}
	for _, f := range s.Forbidden {
		if !filepath.IsAbs(f) || inside(f, real) {
			return "", false
		}
	}
	return real, true
}
func (s *session) ask(method, category, title, command string, paths []string) bool {
	if s.ReadOnly || s.Approve == nil || s.ctx.Err() != nil {
		return false
	}
	if category == "file_change" && len(paths) == 0 || category == "command_execution" && strings.TrimSpace(command) == "" {
		return false
	}
	resolved := make([]string, len(paths))
	for i, v := range paths {
		p, ok := s.resolve(v)
		if !ok || category == "file_change" && strings.EqualFold(p, s.Dir) {
			return false
		}
		resolved[i] = p
	}
	facts := Object{"provider": s.provider, "native_model": s.model, "native_method": method, "category": category,
		"summary": title, "cwd": s.Dir, "command": command, "target_paths": slices.Clone(paths), "granted_scope": []string{}, "project_file_paths": []string{}}
	if category == "file_change" {
		facts["project_file_paths"] = slices.Clone(paths)
	}
	ctx, cancel := context.WithTimeout(s.ctx, 120*time.Second)
	defer cancel()
	done := make(chan bool, 1)
	go func() { done <- s.Approve(ctx, facts) }()
	// Continue consuming policy-drift notifications during a native dialog.
	// A terminal result or a second permission request invalidates this wait.
	handle := func(m Object) bool {
		if m == nil || m["id"] != nil || m["method"] == nil || m["method"] == "turn/completed" || s.event(m) != nil {
			s.proc.fault = invalid
			cancel()
			return false
		}
		return true
	}
wait:
	for {
		select {
		case <-ctx.Done():
			return false
		case m := <-s.proc.messages:
			if !handle(m) {
				return false
			}
		case approved := <-done:
			if !approved || ctx.Err() != nil {
				return false
			}
			for {
				select {
				case m := <-s.proc.messages:
					if !handle(m) {
						return false
					}
				default:
					break wait
				}
			}
		}
	}
	for i, v := range paths {
		p, ok := s.resolve(v)
		if !ok || p != resolved[i] {
			return false
		}
	}
	return true
}
func toolDetails(tool Object) (category, command string, paths []string, ok bool) {
	args := obj(tool["rawInput"])
	if tool["args"] != nil {
		if args != nil && !reflect.DeepEqual(args, tool["args"]) {
			return
		}
		args = obj(tool["args"])
	}
	name := strings.ToLower(first(tool, "name", "title"))
	kind := str(tool["kind"])
	for _, key := range []string{"grantRoot", "root", "directory", "network", "permissions", "cwd", "working_directory"} {
		if args[key] != nil {
			return
		}
	}
	command = first(args, "command", "cmd", "CommandLine")
	for _, key := range []string{"path", "filePath", "file_path", "target_path", "AbsolutePath", "Path", "TargetFile", "oldPath", "newPath", "source", "destination"} {
		if v, present := args[key]; present {
			if str(v) == "" {
				return
			}
			if !slices.Contains(paths, str(v)) {
				paths = append(paths, str(v))
			}
		}
	}
	for _, v := range arr(tool["locations"]) {
		p := str(v)
		if p == "" {
			p = first(obj(v), "path", "uri")
		}
		if p == "" {
			return
		}
		if !slices.Contains(paths, p) {
			paths = append(paths, p)
		}
	}
	switch {
	case command != "" || kind == "execute" || slices.Contains([]string{"run_command", "shell", "bash", "pwsh", "execute"}, name):
		category = "command_execution"
	case slices.Contains([]string{"edit", "delete", "write", "move"}, kind) || slices.Contains(strings.Fields("write_file edit_file write_to_file replace_file_content multi_replace_file_content delete_file edit write patch apply_patch multiedit create_file str_replace_editor"), name):
		category = "file_change"
	case slices.Contains([]string{"read", "glob", "grep", "read_file", "view_file"}, name):
		category = "permissions"
	default:
		return
	}
	ok = true
	return
}
func optionIDs(options []any) (string, string) {
	allow, deny := "", ""
	seen := map[string]bool{}
	for _, raw := range options {
		opt := obj(raw)
		id := str(opt["optionId"])
		if id == "" || seen[id] {
			return "", ""
		}
		seen[id] = true
		switch opt["kind"] {
		case "allow_once":
			allow = id
		case "reject_once":
			deny = id
		case "reject_always":
			if deny == "" {
				deny = id
			}
		case nil:
			if (id == "once" || id == "allow_once") && !strings.Contains(strings.ToLower(str(opt["name"])), "always") {
				allow = id
			}
			if id == "reject" || id == "reject_once" || id == "deny" {
				deny = id
			}
		}
	}
	return allow, deny
}

// ResolveTarget is also used by the worker immediately before dispatching
// a permission. Re-read all existing components, including junctions.
func ResolveTarget(root, path string, forbidden []string) (string, bool) {
	s := session{Request: Request{Dir: root, Forbidden: forbidden}}
	return s.resolve(path)
}
func (s *session) blocks() ([]any, error) {
	out := []any{Object{"type": "text", "text": s.Prompt}}
	bad := errors.New("图片附件必须为可读的本地 PNG、JPEG、GIF 或 WebP 文件，总计不超过 10 MiB")
	left := int64(10 << 20)
	images := slices.Clone(s.InlineImages)
	for _, path := range s.Images {
		if !exists(path) {
			return nil, bad
		}
		file, e := os.Open(path)
		if e != nil {
			return nil, bad
		}
		b, e := io.ReadAll(io.LimitReader(file, left+1))
		file.Close()
		if e != nil || int64(len(b)) > left {
			return nil, bad
		}
		images = append(images, b)
		left -= int64(len(b))
	}
	left = 10 << 20
	for _, b := range images {
		left -= int64(len(b))
		if left < 0 || len(b) < 12 {
			return nil, bad
		}
		mime := ""
		switch {
		case bytes.HasPrefix(b, []byte("\x89PNG\r\n\x1a\n")):
			mime = "image/png"
		case bytes.HasPrefix(b, []byte("\xff\xd8\xff")):
			mime = "image/jpeg"
		case bytes.HasPrefix(b, []byte("GIF8")):
			mime = "image/gif"
		case string(b[:4]) == "RIFF" && string(b[8:12]) == "WEBP":
			mime = "image/webp"
		default:
			return nil, bad
		}
		data := base64.StdEncoding.EncodeToString(b)
		var block Object
		switch s.provider {
		case code:
			block = Object{"type": "image", "url": "data:" + mime + ";base64," + data}
		case claude:
			block = Object{"type": "image", "source": Object{"type": "base64", "media_type": mime, "data": data}}
		default:
			block = Object{"type": "image", "mimeType": mime, "data": data}
		}
		out = append(out, block)
	}
	return out, nil
}
