package main

import (
	"bytes"
	"strings"
	"testing"
)

func TestProtocol(t *testing.T) {
	input := `{"id":1,"op":"unknown","payload":{"secret":"not for output"}}
{"id":2,"op":"system.stats","payload":{}}
`
	var output bytes.Buffer
	if err := serve(strings.NewReader(input), &output); err != nil {
		t.Fatal(err)
	}
	if output.String() != `{"id":1,"ok":false}
{"id":2,"ok":true,"result":{"decisions":{},"protocol":1}}
` {
		t.Fatal(output.String())
	}
}

func TestFailClosedOnInvalidStream(t *testing.T) {
	frame := `{"id":1,"op":"system.stats","payload":{}}` + "\n"
	for _, input := range []string{frame + frame, `{}`, `{"id":1,"op":"dag.dispatch","payload":[]}`, strings.Repeat("x", frameLimit)} {
		if serve(strings.NewReader(input), &bytes.Buffer{}) == nil {
			t.Fatal("malformed stream accepted")
		}
	}
}
