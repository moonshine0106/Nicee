package main

import (
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"time"

	"github.com/egoist/mygo"
	"nice.studio/mygo/worker"
)

// Only the page associated with a grant can fetch that commit's static files.
// There is no arbitrary HTTP URL, auth token, or Host binding in the preview page.
type grant struct{ host, token string }

var tokenPattern = regexp.MustCompile("^[0-9a-f]{48}$")
var local = &http.Client{Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}, Timeout: 10 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}

func (h *Host) servePreview(w http.ResponseWriter, r *http.Request) {
	h.previewMu.Lock()
	g, ok := h.previews[mygo.CallerPage(r.Context())]
	h.previewMu.Unlock()
	if !ok || r.Method != "GET" || r.URL.Host != "localhost" || r.URL.User != nil {
		http.Error(w, "Forbidden", 403)
		return
	}
	target := url.URL{Scheme: "http", Host: g.host, Path: r.URL.Path}
	req, err := http.NewRequestWithContext(r.Context(), "GET", target.String(), nil)
	if err != nil {
		http.Error(w, "Invalid request", 400)
		return
	}
	req.Header.Set("X-Nice-Preview", g.token)
	resp, err := local.Do(req)
	if err != nil {
		http.Error(w, "Preview unavailable", 502)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", resp.Header.Get("Content-Type"))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; media-src 'self' blob: data:; connect-src 'self'; frame-src 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
	_, _ = io.Copy(w, resp.Body)
}

func (h *Host) openPreview(c *worker.Client, meta map[string]any) any {
	raw, _ := meta["url"].(string)
	token, _ := meta["token"].(string)
	u, err := url.Parse(raw)
	bad := failed("WEB_PREVIEW_UNAVAILABLE", "无法打开该版本的独立预览。")
	if !tokenPattern.MatchString(token) {
		return bad
	}
	release := func() { go c.CloseWebPreview(token) }
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.User != nil || u.Path == "" || u.RawQuery != "" || u.Fragment != "" {
		release()
		return bad
	}
	port, e := strconv.ParseUint(u.Port(), 10, 16)
	if e != nil || port == 0 {
		release()
		return bad
	}
	w := mygo.NewWindow(mygo.WindowOptions{Title: "Nice · 独立网页预览", Width: 1080, Height: 720, Hidden: silentProbe, DisableFocus: silentProbe,
		Page: mygo.PageOptions{Session: mygo.NewEphemeralSession(), Untrusted: true, DevTools: mygo.DevToolsDisabled, BackgroundThrottling: mygo.ThrottlingOff}})
	restrict(w)
	page := w.Page()
	h.previewMu.Lock()
	h.previews[page] = grant{host: u.Host, token: token}
	h.previewMu.Unlock()
	w.OnClosed(func() {
		h.previewMu.Lock()
		delete(h.previews, page)
		h.previewMu.Unlock()
		release()
	})
	if err := page.LoadURL("nicepreview://localhost" + u.EscapedPath()); err != nil {
		w.Close()
		return bad
	}
	return map[string]bool{"ok": true}
}
