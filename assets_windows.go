package main

import (
	"io/fs"
	"net/http"
	"path"

	"github.com/egoist/mygo"
)

// net/http's first MIME lookup on Windows enumerates registered file types.
// Our embedded assets have fixed types. Keep MyGo's routing and range handling.
func typedFrontend(web fs.FS) http.Handler {
	files := mygo.FileServer(web)
	types := map[string]string{
		".html":  "text/html; charset=utf-8",
		".css":   "text/css; charset=utf-8",
		".js":    "text/javascript; charset=utf-8",
		".woff2": "font/woff2",
		".png":   "image/png",
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ext := path.Ext(r.URL.Path)
		if r.URL.Path == "/" {
			ext = ".html"
		}
		if typ, ok := types[ext]; ok {
			w.Header().Set("Content-Type", typ)
		}
		files.ServeHTTP(w, r)
	})
}

func registerFrontend(web fs.FS) error {
	return mygo.Protocol.Handle("mygo", typedFrontend(web))
}
