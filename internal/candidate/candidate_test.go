package candidate

import (
	"crypto/sha256"
	"fmt"
	"reflect"
	"strings"
	"testing"

	"nice.studio/mygo/internal/gitexec"
)

func TestNamesPreserveBothSidesAndRejectPartialEntries(t *testing.T) {
	changes, err := parseChanges([]byte("M\x00a\tb\x00R100\x00原\n名\x00new\x00C081\x00.env\x00copy\x00"))
	want := []change{{"M", []string{"a\tb"}}, {"R100", []string{"原\n名", "new"}}, {"C081", []string{".env", "copy"}}}
	if err != nil || !reflect.DeepEqual(changes, want) {
		t.Fatalf("changes = %#v, err = %v", changes, err)
	}
	for _, bad := range []string{"M", "M\x00", "C100\x00a\x00", "R099\x00a\x00b", "D\x00\x00"} {
		if _, err := parseChanges([]byte(bad)); err == nil {
			t.Fatalf("accepted %q", bad)
		}
	}
}

func TestCompleteHashAndUnicodePages(t *testing.T) {
	if got := gitText([]byte("\xe4\xb8\r\n\xff\xff\xed\xa0\x80")); got != "�\n�����" {
		t.Fatalf("incorrect replacement characters %q", got)
	}
	full := gitText([]byte("日🌙\r\n终\r"))
	want := fmt.Sprintf("%x", sha256.Sum256([]byte("日🌙\n终\n")))
	q := Page{Limit: 2}
	for offset, text := range map[int]string{0: "日🌙", 1: "🌙\n", 3: "终\n", 4: "\n", 9: ""} {
		q.Offset = offset
		out := q.render("", full)
		if out["diff_sha256"] != want || out["diff_chunk"] != text || (out["next_offset"] == nil) != (offset >= 3) {
			t.Fatalf("incorrect page %#v", out)
		}
	}
}

func TestRejectMutableRefsAndUnverifiedWrites(t *testing.T) {
	g := &gitexec.Runner{}
	if _, err := (Range{Base: "HEAD", Head: "main"}).Inspect(g); err == nil {
		t.Fatal("accepted mutable range")
	}
	if _, err := (Commit{}).Write(g); err == nil || !strings.Contains(err.Error(), "frozen") {
		t.Fatalf("missing frozen check: %v", err)
	}
}

func TestChangedPathsKeepFirstOccurrence(t *testing.T) {
	changes, err := parseChanges([]byte("C100\x00.env\x00a\x00C100\x00.env\x00b\x00R100\x00a\x00B\x00"))
	if err != nil {
		t.Fatal(err)
	}
	if got := changedPaths(changes); !reflect.DeepEqual(got, []string{".env", "a", "b", "B"}) {
		t.Fatal(got)
	}
}
