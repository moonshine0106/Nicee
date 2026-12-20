// This test-only command is never shipped in a release.
package main

import (
	"encoding/json"
	"os"
)

func main() {
	st, e := os.Lstat("cards.json")
	if e != nil || !st.Mode().IsRegular() || st.Size() > 4096 {
		os.Exit(2)
	}
	raw, e := os.ReadFile("cards.json")
	var record map[string]any
	if e != nil || json.Unmarshal(raw, &record) != nil || len(record) != 3 || record["subject"] != "optics" || record["minutes"] != float64(27) || record["done"] != true {
		os.Exit(1)
	}
}
