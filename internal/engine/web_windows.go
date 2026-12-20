package engine

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/base64"
	"image/jpeg"
	"io"
	"mime"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"
)

var (
	webUnavailable    = fail("WEB_PREVIEW_UNAVAILABLE", "当前版本没有可用的网页预览，请重新验收。")
	webInvalid        = fail("WEB_ACCEPTANCE_FAILED", "网页验收未通过，请检查网页入口、交互记录和截图。")
	webAssetExtension = regexp.MustCompile(`(?i)\.(html?|m?js|css|png|jpe?g|gif|webp|avif|svg|ico|woff2?|ttf|otf|wasm|json|mp3|ogg|wav|mp4|webm|glb|gltf|bin|webmanifest)$`)
	webSensitive      = regexp.MustCompile(`(?i)(?:^|[/_.-])(?:secrets?|credentials?|private|tokens?|auth|passwd|passwords?|api[_-]?keys?|service[_-]?account|id_rsa|config|package(?:-lock)?|tsconfig|keyfile|node_modules)(?:[/_.-]|$)`)
	webKeyMaterial    = regexp.MustCompile(`(?i)-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\b(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9]{20,}|AKIA[A-Z0-9]{16})\b|"(?:api[_-]?key|password|access[_-]?token|client[_-]?secret|private[_-]?key)"\s*:\s*"[^"]+"`)
)

func webAssetPath(name string) bool {
	if name == "" || !utf8.ValidString(name) || strings.ContainsAny(name, "\\:") || strings.ContainsFunc(name, unicode.IsControl) || !webAssetExtension.MatchString(name) || webSensitive.MatchString(name) || protectedFile(name) {
		return false
	}
	for _, part := range strings.Split(name, "/") {
		if part == "" || strings.HasPrefix(part, ".") {
			return false
		}
	}
	return true
}
func webAssets(tree []byte) map[string]string {
	assets := map[string]string{}
	for _, record := range bytes.Split(tree, []byte{0}) {
		metadata, name, ok := strings.Cut(string(record), "\t")
		if !ok || !webAssetPath(name) {
			continue
		}
		parts := strings.Fields(metadata)
		if len(parts) != 4 || parts[0] != "100644" && parts[0] != "100755" || parts[1] != "blob" || !iterationSHA.MatchString(parts[2]) {
			continue
		}
		size, err := strconv.Atoi(parts[3])
		if err == nil && size >= 0 && size <= 32<<20 {
			assets[name] = parts[2]
		}
	}
	return assets
}
func webEntry(assets map[string]string, changed []any) string {
	touched := map[string]bool{}
	for _, v := range changed {
		touched[str(v)] = true
	}
	for _, name := range []string{"dist/index.html", "build/index.html", "index.html", "index.htm"} {
		if touched[name] && assets[name] != "" {
			return name
		}
	}
	pages, changes := []string{}, []string{}
	for name := range assets {
		switch strings.ToLower(path.Ext(name)) {
		case ".html", ".htm":
			pages = append(pages, name)
			if touched[name] {
				changes = append(changes, name)
			}
		}
	}
	if len(changes) == 1 {
		return changes[0]
	}
	for _, name := range []string{"index.html", "index.htm", "dist/index.html", "build/index.html", "public/index.html"} {
		if assets[name] != "" {
			return name
		}
	}
	if len(pages) == 1 {
		return pages[0]
	}
	return ""
}

type webAccess struct {
	entry  string
	access Obj
	stop   func()
}

func (s *Server) webServe(ctx context.Context, c Obj, entry string) (*webAccess, error) {
	sha := str(c["candidate_head_sha"])
	if !iterationSHA.MatchString(sha) {
		return nil, webUnavailable
	}
	git, err := s.runner(ctx, s.repo)
	if err != nil {
		return nil, err
	}
	tree, err := git.Run("--no-replace-objects", "ls-tree", "-rlz", "--full-tree", sha)
	if err != nil || tree.Code != 0 {
		return nil, webUnavailable
	}
	assets := webAssets(tree.Stdout)
	if entry == "" {
		entry = webEntry(assets, viewArray(c["files_changed_json"]))
	}
	if entry == "" || assets[entry] == "" || !strings.EqualFold(path.Ext(entry), ".html") && !strings.EqualFold(path.Ext(entry), ".htm") {
		return nil, fail("WEB_ENTRY_MISSING", "缺少唯一可用的静态网页入口。")
	}
	prefix := ""
	switch path.Dir(entry) {
	case "dist", "build", "public":
		prefix = path.Dir(entry) + "/"
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	host := listener.Addr().String()
	token := id("") + id("") + id("") + id("")
	var mu sync.Mutex
	cache := map[string][]byte{}
	size := 0
	server := &http.Server{MaxHeaderBytes: 16384, ReadHeaderTimeout: 3 * time.Second, IdleTimeout: 12 * time.Second, WriteTimeout: 20 * time.Second}
	// A request selects a known blob ID. It can never name a filesystem path,
	// an arbitrary Git object, a branch, or a file in the editable worktree.
	server.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Host != host || r.URL.IsAbs() || subtle.ConstantTimeCompare([]byte(r.Header.Get("X-Nice-Preview")), []byte(token)) != 1 {
			w.WriteHeader(403)
			return
		}
		name := prefix + strings.TrimPrefix(r.URL.Path, "/")
		if name == "" || strings.HasSuffix(name, "/") {
			name += "index.html"
		}
		oid, ok := assets[name]
		if !ok {
			w.WriteHeader(404)
			return
		}
		mu.Lock()
		blob, loaded := cache[oid]
		if !loaded {
			runner := *git
			runner.Context = r.Context()
			runner.Timeout = 7 * time.Second
			out, e := runner.Run("--no-replace-objects", "cat-file", "blob", oid)
			if e != nil || out.Code != 0 || len(out.Stdout) > 32<<20 || webKeyMaterial.Match(out.Stdout) {
				mu.Unlock()
				w.WriteHeader(404)
				return
			}
			blob = out.Stdout
			if size+len(blob) < 64<<20 {
				cache[oid] = blob
				size += len(blob)
			}
		}
		mu.Unlock()
		ext := strings.ToLower(path.Ext(name))
		typ := mime.TypeByExtension(ext)
		switch ext {
		case ".js", ".mjs":
			typ = "text/javascript"
		case ".html", ".htm":
			typ = "text/html"
		case ".css":
			typ = "text/css"
		case ".wasm":
			typ = "application/wasm"
		case ".svg":
			typ = "image/svg+xml"
		}
		if typ == "" {
			typ = "application/octet-stream"
		}
		w.Header().Set("Content-Type", typ)
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Security-Policy", "default-src 'self' data: blob: 'unsafe-inline' 'unsafe-eval'; connect-src 'self'; object-src 'none'; frame-src 'none'; frame-ancestors 'none'; form-action 'none'; base-uri 'self'; worker-src blob:")
		w.Header().Set("Content-Length", strconv.Itoa(len(blob)))
		_, _ = w.Write(blob)
	})
	go func() { _ = server.Serve(listener) }()
	address := url.URL{Scheme: "http", Host: host, Path: "/" + strings.TrimPrefix(entry, prefix)}
	return &webAccess{entry, Obj{"url": address.String(), "token": token}, func() { _ = server.Close(); _ = listener.Close() }}, nil
}

func (s *Server) webImage(c Obj, before bool, encoded, expected string) (string, error) {
	dir := filepath.Join(filepath.Dir(s.dbPath), "web-previews")
	if encoded != "" {
		if err := os.MkdirAll(dir, 0700); err != nil {
			return "", webUnavailable
		}
	}
	if !localDir(dir) {
		return "", webUnavailable
	}
	stem := digest(str(c["candidate_id"]) + ":" + str(c["candidate_head_sha"]))
	if before {
		stem += ".before"
	}
	file := filepath.Join(dir, stem+".jpg")
	if encoded == "" {
		info, err := os.Lstat(file)
		if err != nil || !info.Mode().IsRegular() || info.Size() > 600000 || expected == "" {
			return "", webUnavailable
		}
		f, err := os.Open(file)
		if err != nil {
			return "", webUnavailable
		}
		defer f.Close()
		data, err := io.ReadAll(io.LimitReader(f, 600001))
		if err != nil || len(data) > 600000 || digest(string(data)) != expected {
			return "", webUnavailable
		}
		if _, err = jpeg.DecodeConfig(bytes.NewReader(data)); err != nil {
			return "", webUnavailable
		}
		return base64.StdEncoding.EncodeToString(data), nil
	}
	if len(encoded) > 800000 {
		return "", webInvalid
	}
	data, err := base64.StdEncoding.Strict().DecodeString(encoded)
	if err != nil || len(data) > 600000 {
		return "", webInvalid
	}
	cfg, err := jpeg.DecodeConfig(bytes.NewReader(data))
	if err != nil || cfg.Width > 8192 || cfg.Height > 8192 {
		return "", webInvalid
	}
	f, err := os.CreateTemp(dir, ".preview-*")
	if err != nil {
		return "", err
	}
	tmp := f.Name()
	defer os.Remove(tmp)
	_, err = f.Write(data)
	closeErr := f.Close()
	if err != nil || closeErr != nil {
		return "", webInvalid
	}
	if err = os.Rename(tmp, file); err != nil {
		return "", err
	}
	return digest(string(data)), nil
}

func (s *Server) webRPC(ctx context.Context, method string, p Obj) (Obj, error) {
	switch method {
	case "web_check_result":
		s.webMu.Lock()
		defer s.webMu.Unlock()
		if ch := s.checks[str(p["request"])]; ch != nil {
			select {
			case ch <- p:
			default:
			}
		}
		return Obj{}, nil
	case "close_web_preview":
		token := str(p["token"])
		s.webMu.Lock()
		closePreview := s.previews[token]
		delete(s.previews, token)
		s.webMu.Unlock()
		if closePreview != nil {
			closePreview()
		}
		return Obj{}, nil
	}
	mid, cid := str(p["mission_id"]), str(p["candidate_id"])
	if _, err := s.viewMission(mid); err != nil {
		return nil, err
	}
	c, err := s.candidateRow(mid, cid)
	if err != nil {
		return nil, err
	}
	if head, ok := p["candidate_head_sha"]; ok && head != c["candidate_head_sha"] {
		return nil, fail("STALE_VERSION", "候选版本已更新。")
	}
	r, err := s.one("SELECT report_json,gates_sha FROM workflow_web_checks WHERE candidate_id=? AND head_sha=?", cid, c["candidate_head_sha"])
	if err != nil {
		return nil, err
	}
	if r == nil {
		return nil, webUnavailable
	}
	current, err := s.webGateKey(c)
	if err != nil || current != r["gates_sha"] {
		return nil, webUnavailable
	}
	report := decode(str(r["report_json"]))
	if method == "web_screenshot" {
		before := p["before"] == true
		key := "image_sha256"
		if before {
			key = "before_image_sha256"
		}
		image, err := s.webImage(c, before, "", str(report[key]))
		if err != nil {
			return nil, err
		}
		return Obj{"image": image}, nil
	}
	if method != "open_web_preview" || str(report["entry"]) == "" {
		return nil, webUnavailable
	}
	preview, err := s.webServe(ctx, c, str(report["entry"]))
	if err != nil {
		return nil, err
	}
	s.webMu.Lock()
	defer s.webMu.Unlock()
	if s.previews == nil {
		s.previews = map[string]func(){}
	}
	if len(s.previews) >= 12 {
		preview.stop()
		return nil, fail("WEB_PREVIEW_BUSY", "请先关闭部分预览。")
	}
	s.previews[str(preview.access["token"])] = preview.stop
	return preview.access, nil
}

func (s *Server) webGateKey(c Obj) (string, error) {
	rows, err := s.rows(`SELECT g.gate_evidence_id FROM workflow_candidate_gates g JOIN workflow_runs w USING(mission_id)
 JOIN workflow_candidates c USING(mission_id,candidate_id)
 WHERE g.mission_id=? AND g.candidate_id=? AND g.candidate_head_sha=? AND g.status='valid'
 AND g.gate_commands_sha256=coalesce(nullif(c.gate_commands_sha256,''),w.gate_commands_sha256) ORDER BY g.gate_index,g.rowid`, c["mission_id"], c["candidate_id"], c["candidate_head_sha"])
	if err != nil {
		return "", err
	}
	ids := []string{}
	for _, row := range rows {
		ids = append(ids, str(row["gate_evidence_id"]))
	}
	return digest(jsonText(ids)), nil
}
func (s *Server) webGate(ctx context.Context, mid string, c Obj, gatesSHA string) error {
	if c["mission_id"] != mid {
		return webInvalid
	}
	if _, err := s.viewMission(mid); err != nil {
		return err
	}
	if err := s.verifyCandidate(ctx, c); err != nil {
		return err
	}
	persist := func(report Obj) error {
		return s.exec(`INSERT OR REPLACE INTO workflow_web_checks(candidate_id,head_sha,gates_sha,report_json)
    SELECT candidate_id,candidate_head_sha,?,? FROM workflow_candidates WHERE candidate_id=? AND mission_id=? AND candidate_head_sha=?`,
			gatesSHA, jsonText(report), c["candidate_id"], mid, c["candidate_head_sha"])
	}
	// Invalidate old evidence before attempting a new run, even if the browser crashes.
	if err := persist(Obj{"status": "unknown", "errors": []string{"正在进行网页验收。"}}); err != nil {
		return err
	}
	report, err := s.webCheck(ctx, mid, c)
	if err != nil {
		report = Obj{"status": "unknown", "errors": []string{viewClip(viewScrub(err.Error()), 300)}}
	}
	if current, e := s.webGateKey(c); e != nil || current != gatesSHA {
		return fail("STALE_VERSION", "验收依据已变化，请重新运行。")
	}
	if saveErr := persist(report); saveErr != nil {
		return saveErr
	}
	if err != nil {
		return err
	}
	if report["status"] != "passed" {
		return webInvalid
	}
	return nil
}

func (s *Server) webCheck(ctx context.Context, mid string, c Obj) (Obj, error) {
	row, err := s.one("SELECT goal,snapshot_json FROM missions JOIN workflow_runs USING(mission_id) WHERE mission_id=?", mid)
	if err != nil {
		return nil, err
	}
	snap := decode(str(row["snapshot_json"]))
	goal := viewText(snap["wish_text"], str(row["goal"]))
	raw := goal
	additions, err := s.rows("SELECT request FROM workflow_requirements WHERE mission_id=? AND node_id=? AND attempt_no<=? ORDER BY seq", mid, c["node_id"], c["attempt_no"])
	if err != nil {
		return nil, err
	}
	for _, a := range additions {
		raw += "\n" + str(a["request"])
	}
	goal = raw
	for _, item := range arr(obj(snap["iteration"])["requirements"]) {
		if obj(item)["policy"] == "keep" {
			goal += "\n" + str(obj(item)["requirement"])
		}
	}
	goals, steps, err := webPlan(goal, raw)
	if err != nil {
		return nil, err
	}
	preview, err := s.webServe(ctx, c, "")
	if err != nil {
		return nil, err
	}
	defer preview.stop()
	request := id("") + id("") + id("")
	ch := make(chan Obj, 1)
	s.webMu.Lock()
	if s.checks == nil {
		s.checks = map[string]chan Obj{}
	}
	s.checks[request] = ch
	s.webMu.Unlock()
	defer func() { s.webMu.Lock(); delete(s.checks, request); s.webMu.Unlock() }()
	payload := preview.access
	payload["request"] = request
	for k, v := range goals {
		payload[k] = v
	}
	if len(steps) > 0 {
		payload["steps"] = steps
	}
	s.emit("web_check", payload)
	var result Obj
	select {
	case result = <-ch:
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(50 * time.Second):
		return nil, fail("WEB_TIMEOUT", "等待网页验收超时。")
	}
	report := webReport(preview.entry, steps, result)
	for _, before := range []bool{false, true} {
		key, out := "image", "image_sha256"
		if before {
			key, out = "beforeImage", "before_image_sha256"
			if len(steps) == 0 {
				continue
			}
		}
		encoded, ok := result[key].(string)
		if !ok || encoded == "" {
			if report["status"] == "passed" {
				return nil, webInvalid
			}
			continue
		}
		hash, e := s.webImage(c, before, encoded, "")
		if e != nil {
			return nil, e
		}
		report[out] = hash
		if !before {
			report["screenshot"] = true
		}
	}
	return report, nil
}
