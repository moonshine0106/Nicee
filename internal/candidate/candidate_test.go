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

func TestVersionsBoundFileCountAndByteCount(t *testing.T) {
	for _, input := range []string{strings.Repeat("M\x00a\x00", 500), "M\x00" + strings.Repeat("星", 42666) + "ab\x00"} {
		exact, err := versionChanges([]byte(input))
		if err != nil || exact["truncated"] != false {
			t.Fatalf("unexpected truncation %v", err)
		}
		over, err := versionChanges([]byte(input + "D\x00z\x00"))
		if err != nil || over["truncated"] != true || !reflect.DeepEqual(exact["changes"], over["changes"]) {
			t.Fatalf("limit not enforced %v", err)
		}
	}
}

func TestCompleteHashAndUnicodePages(t *testing.T) {
	if got := gitText([]byte("\xe4\xb8\r\n\xff\xff\xed\xa0\x80")); got != "�\n�����" {
		t.Fatalf("incorrect replacement characters %q", got)
	}
	full := gitText([]byte("日🌙\r\n终\r"))
	want := fmt.Sprintf("%x", sha256.Sum256([]byte("日🌙\n终\n")))
	q := request{Limit: 2}
	out := renderDiff(q, false, nil, "", full)
	if out["diff_sha256"] != want || out["diff_total_chars"] != 5 || !strings.HasPrefix(out["unified_diff"].(string), "日🌙\n...") {
		t.Fatalf("incorrect truncated diff %#v", out)
	}
	for offset, text := range map[int]string{0: "日🌙", 1: "🌙\n", 3: "终\n", 4: "\n", 9: ""} {
		q.Offset = offset
		out = renderDiff(q, true, nil, "", full)
		if out["diff_sha256"] != want || out["diff_chunk"] != text || (out["next_offset"] == nil) != (offset >= 3) {
			t.Fatalf("incorrect page %#v", out)
		}
	}
}

func TestParentIdentity(t *testing.T) {
	base := strings.Repeat("a", 40)
	first := parent{"p", "m", base, strings.Repeat("b", 40)}
	second := parent{"q", "m", base, strings.Repeat("c", 40)}
	q := request{Base: base, Mission: "m", Parents: []parent{first, second}}
	if !validParents(q) {
		t.Fatal("rejected valid parents")
	}
	for _, invalid := range []parent{
		{}, {"q", "other", base, second.Head}, {"q", "m", second.Head, second.Head},
		{"p", "m", base, second.Head}, {"q", "m", base, first.Head}, {"q", "m", base, "--help"},
	} {
		q.Parents[1] = invalid
		if validParents(q) {
			t.Fatalf("accepted invalid parent %#v", invalid)
		}
	}
}

func TestRejectMutableRefsAndUnverifiedWrites(t *testing.T) {
	g := &gitexec.Runner{}
	if _, err := Handle(g, "candidate.diff", []byte(`{"base":"HEAD","head":"main"}`)); err == nil {
		t.Fatal("accepted mutable range")
	}
	if _, err := Handle(g, "candidate.commit", []byte("{}")); err == nil || !strings.Contains(err.Error(), "frozen") {
		t.Fatalf("missing frozen check: %v", err)
	}
}
