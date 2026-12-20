package main

import (
	"testing"

	"nice.studio/mygo/internal/release"
)

func TestDesktopVersion(t *testing.T) {
	if err := checkDesktopVersion(read("../../desktop/package.json")); err != nil {
		t.Fatal(err)
	}
	for _, data := range []string{`{}`, `{"version":"stale"}`, `{"version":123}`} {
		if checkDesktopVersion([]byte(data)) == nil {
			t.Fatalf("accepted %s", data)
		}
	}
	if product != "Nice-"+release.Version+"-MyGo-Windows-x64" || title != "<title>Nice Studio · MyGo "+release.Version+"</title>" {
		t.Fatal("packaging metadata does not match the desktop release")
	}
}
