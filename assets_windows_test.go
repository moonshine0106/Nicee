package main

import (
	"net/http/httptest"
	"strings"
	"testing"
	"testing/fstest"
)

func TestEmbeddedResponses(t *testing.T) {
	web := fstest.MapFS{
		"index.html":       {Data: []byte("home")},
		"ride.html":        {Data: []byte("ride")},
		"assets/app.js":    {Data: []byte("window.x=1")},
		"assets/theme.css": {Data: []byte("body{}")},
		"assets/a.woff2":   {Data: []byte("0123456789")},
		"icon.png":         {Data: []byte("PNG")},
	}
	handler := typedFrontend(web)
	for _, test := range []struct {
		url, typ, body string
	}{
		{"/", "text/html", "home"},
		{"/ride.html", "text/html", "ride"},
		{"/assets/app.js?v=1", "text/javascript", "window.x=1"},
		{"/assets/theme.css", "text/css", "body{}"},
		{"/assets/a.woff2", "font/woff2", "0123456789"},
		{"/icon.png", "image/png", "PNG"},
	} {
		r := httptest.NewRequest("GET", "mygo://localhost"+test.url, nil)
		out := httptest.NewRecorder()
		handler.ServeHTTP(out, r)
		if out.Code != 200 || !strings.HasPrefix(out.Header().Get("Content-Type"), test.typ) || out.Body.String() != test.body {
			t.Errorf("%s: status %d type %q body %q", test.url, out.Code, out.Header().Get("Content-Type"), out.Body.String())
		}
	}
	r := httptest.NewRequest("GET", "mygo://localhost/assets/a.woff2", nil)
	r.Header.Set("Range", "bytes=2-4")
	out := httptest.NewRecorder()
	handler.ServeHTTP(out, r)
	if out.Code != 206 || out.Body.String() != "234" {
		t.Errorf("byte range: status %d body %q", out.Code, out.Body.String())
	}
	out = httptest.NewRecorder()
	handler.ServeHTTP(out, httptest.NewRequest("GET", "mygo://localhost/absent.js", nil))
	if out.Code != 404 {
		t.Errorf("missing script returned %d", out.Code)
	}
}
