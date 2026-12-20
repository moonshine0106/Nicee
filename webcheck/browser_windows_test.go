package webcheck

import (
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestPreviewAccess(t *testing.T) {
	key := strings.Repeat("a", 48)
	for _, s := range []string{"https://127.0.0.1:90/", "http://localhost:90/", "http://127.0.0.1:0/", "http://127.0.0.1:65536/", "http://o@127.0.0.1:90/", "file:///index.html"} {
		if _, _, err := readAccess(fields{"url": s, "token": key}); err == nil {
			t.Errorf("accepted %q", s)
		}
	}
	if _, _, err := readAccess(fields{"url": "http://127.0.0.1:90/", "token": "short"}); err == nil {
		t.Fatal("accepted malformed token")
	}
}

func TestLoopbackProxyIsBoundToOneSnapshot(t *testing.T) {
	var hits atomic.Int32
	key := strings.Repeat("7", 48)
	source := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		if r.Header.Get("X-Nice-Preview") != key || r.URL.Path != "/index.html" {
			t.Error("snapshot request missing grant")
		}
		io.WriteString(w, "ok")
	}))
	defer source.Close()
	second := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Error("unexpected contact") }))
	defer second.Close()
	origin, _ := url.Parse(source.URL)
	addr, stop, err := startPreviewProxy(origin, key)
	if err != nil {
		t.Fatal(err)
	}
	defer stop()
	proxy, _ := url.Parse("http://" + addr)
	client := &http.Client{Transport: &http.Transport{Proxy: http.ProxyURL(proxy)}, Timeout: 2 * time.Second}
	defer client.CloseIdleConnections()
	for _, item := range []struct {
		method, address string
		status          int
	}{{"GET", source.URL + "/index.html", 200}, {"POST", source.URL + "/index.html", 403}, {"GET", second.URL + "/index.html", 403}} {
		req, _ := http.NewRequest(item.method, item.address, nil)
		res, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != item.status || res.Header.Get("X-Nice-Preview") != "" {
			t.Errorf("unexpected response %v", res.StatusCode)
		}
	}
	if hits.Load() != 1 {
		t.Fatal("unexpected number of requests")
	}
}
