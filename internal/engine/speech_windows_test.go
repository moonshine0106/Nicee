package engine

import (
	"bytes"
	"fmt"
	"strings"
	"testing"
)

func TestSpeechPageBoundariesAndScope(t *testing.T) {
	s := viewFixture(t)
	const mid = "msn_abcdef123456"
	p := Obj{"owner_generation": 1, "workspace_handle": s.handle}
	var out bytes.Buffer
	s.out = &out
	run := &flowRun{s: s, mid: mid, gen: 1}
	previous := 0
	for _, count := range []int{0, 32, 33, 200, 321} {
		for n := previous + 1; n <= count; n++ {
			if n%12 == 0 {
				if err := s.flowEvent(mid, "n", "other", Obj{}); err != nil {
					t.Fatal(err)
				}
			}
			if err := s.flowEvent(mid, "n", "stream_delta", Obj{"text": fmt.Sprint(n)}); err != nil {
				t.Fatal(err)
			}
			run.speechDirty.Store(true)
		}
		previous = count
		p["cursor"] = "0"
		got, pages := 0, 0
		for {
			page, err := s.viewSpeech(mid, p)
			if err != nil {
				t.Fatal(err)
			}
			pages++
			for _, raw := range arr(page["chunks"]) {
				got++
				if obj(raw)["text"] != fmt.Sprint(got) {
					t.Fatalf("out of order at %d", got)
				}
			}
			if page["has_more"] == true && p["cursor"] == page["cursor"] {
				t.Fatal("cursor stalled")
			}
			p["cursor"] = page["cursor"]
			if page["has_more"] != true {
				break
			}
		}
		if got != count || pages != max(1, (count+31)/32) {
			t.Fatalf("%d chunks in %d pages, want %d", got, pages, count)
		}
		out.Reset()
		run.flushSpeech()
		run.flushSpeech()
		if count > 0 {
			hint := obj(decode(out.String())["payload"])
			if strings.Count(out.String(), "\n") != 1 || hint["cursor"] != p["cursor"] || hint["mission_handle"] != mid || hint["workspace_handle"] != s.handle || num(hint["owner_generation"]) != 1 || len(hint) != 4 {
				t.Fatalf("hint %s", out.String())
			}
		} else if out.Len() != 0 {
			t.Fatal("unexpected empty notification")
		}
	}
	if _, err := s.viewSpeech(mid, Obj{"owner_generation": 1, "workspace_handle": "old"}); errorCode(err) != "WORKSPACE_MISMATCH" {
		t.Fatal(err)
	}
	if err := s.exec("UPDATE missions SET owner_generation=2"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.viewSpeech(mid, p); errorCode(err) != "STALE_GENERATION" {
		t.Fatal(err)
	}
	p["owner_generation"] = 2
	if err := s.exec("UPDATE missions SET repo_common_dir='other'"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.viewSpeech(mid, p); errorCode(err) != "MISSION_NOT_FOUND" {
		t.Fatal(err)
	}
}
