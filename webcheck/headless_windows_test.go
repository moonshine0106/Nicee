package webcheck

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestHeadlessChromeChecksClickAndRejectsIncorrectAssertion(t *testing.T) {
	if os.Getenv("NICE_TEST_HEADLESS_BROWSER") != "1" {
		t.Skip("set NICE_TEST_HEADLESS_BROWSER=1 to use the installed headless browser")
	}
	browser, err := findBrowser()
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("using %s", browser)
	token := strings.Repeat("8", 48)
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.URL.Path != "/index.html" || req.Header.Get("X-Nice-Preview") != token {
			http.NotFound(w, req)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = io.WriteString(w, `<!doctype html><title>Counter test</title><link rel="icon" href="data:,">
			<h1>Counter test</h1><button id="increment">Increment</button><output id="count">Initial</output>
			<script>document.querySelector("#increment").addEventListener("click",
				() => document.querySelector("#count").textContent = "Clicked");</script>`)
	}))
	defer fixture.Close()
	for _, test := range []struct {
		name, expected, status string
	}{
		{"correct", "Clicked", "passed"},
		{"incorrect", "Never set", "failed"},
	} {
		t.Run(test.name, func(t *testing.T) {
			result, err := Check(fields{
				"url": fixture.URL + "/index.html", "token": token,
				"steps": []fields{
					{"action": "click", "target": "#increment"},
					{"action": "assert", "target": "#count", "property": "text",
						"comparison": "contains", "expected": test.expected},
				},
			})
			if err != nil {
				t.Fatal(err)
			}
			if result["status"] != test.status {
				t.Fatalf("status = %v, want %s; errors = %v", result["status"], test.status, result["errors"])
			}
			rows, ok := result["steps"].([]any)
			if !ok || len(rows) != 2 {
				t.Fatalf("incorrect number of browser steps: %v", result["steps"])
			}
			click, okClick := rows[0].(map[string]any)
			assertion, okAssertion := rows[1].(map[string]any)
			if !okClick || !okAssertion || click["status"] != "passed" || assertion["status"] != test.status ||
				!strings.Contains(asText(assertion["actual"]), "Clicked") {
				t.Fatalf("no real click observation: %v", rows)
			}
			if asText(result["image"]) == "" || asText(result["beforeImage"]) == "" {
				t.Fatal("missing before/after screenshots")
			}
		})
	}
}

func asText(source any) string {
	s, _ := source.(string)
	return s
}
