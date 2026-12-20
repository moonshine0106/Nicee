package worker

import (
	"encoding/base64"
	"reflect"
	"strings"
	"testing"

	"nice.studio/mygo/internal/attachment"
)

func TestMyGoAttachmentsForwardOnlyValidatedInlineContent(t *testing.T) {
	text := object{"name": "课程需求.txt", "mime": "text/plain", "data": base64.StdEncoding.EncodeToString([]byte("阅读要求")),
		"path": `D:\not-authorized.txt`}
	image := object{"name": "diagram.png", "mime": "image/png", "data": "iVBORw0KGgo="}
	payload := object{}
	if err := prepareLiveAttachments(object{"attachments": []any{text, image}}, payload); err != nil {
		t.Fatal(err)
	}
	want := []object{{"name": text["name"], "mime": text["mime"], "data": text["data"]}, image}
	if !reflect.DeepEqual(payload["attachments"], want) {
		t.Fatalf("unexpected attachment forwarding %v", payload)
	}
	for _, file := range []object{
		{"name": "../text", "mime": "text/plain", "data": "YQ=="},
		{"name": "crlf.txt", "mime": "text/plain", "data": "YQ==\r\n"},
		{"name": "invalid.txt", "mime": "text/plain", "data": "AA=="},
		{"name": "empty.txt", "mime": "text/plain", "data": "IA=="},
		{"name": "invalid.png", "mime": "image/png", "data": "YQ=="},
		{"name": "huge.txt", "mime": "text/plain", "data": base64.StdEncoding.EncodeToString([]byte(strings.Repeat("汉", attachment.MaxTextRunes+1)))},
	} {
		payload := object{}
		if err := prepareLiveAttachments(object{"attachments": []any{text, file}}, payload); err == nil || payload["attachments"] != nil {
			t.Fatalf("invalid input was partly forwarded: %s", file["name"])
		}
	}
}
