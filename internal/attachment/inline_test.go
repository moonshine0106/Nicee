package attachment

import (
	"encoding/base64"
	"strings"
	"testing"
)

func TestInlineLimits(t *testing.T) {
	image := func(n int) any {
		b := make([]byte, n)
		copy(b, []byte{0xff, 0xd8, 0xff})
		return map[string]any{"name": "photo.jpg", "mime": "image/jpeg", "data": base64.StdEncoding.EncodeToString(b)}
	}
	files := []any{image(120001), image(120001), image(120001), image(119997)}
	got, err := Parse(files)
	if err != nil || len(got) != 4 {
		t.Fatal("valid attachments with separate padding rejected", err)
	}
	files[3] = image(119998)
	if _, err = Parse(files); err == nil {
		t.Fatal("accepted 480001 bytes")
	}
	text := func(data string) any { return map[string]any{"name": "text.txt", "mime": "text/plain", "data": data} }
	for _, bad := range [][]any{
		{image(3), image(3), image(3), image(3), image(3)},
		{text("YQ==\n")}, {text("YR==")}, {text("AA==")},
		{text(base64.StdEncoding.EncodeToString([]byte(strings.Repeat("字", MaxTextRunes)))), text("YQ==")},
	} {
		if _, err = Parse(bad); err == nil {
			t.Fatal("invalid attachment accepted")
		}
	}
}
