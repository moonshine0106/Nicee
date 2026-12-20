package gitexec

import (
	"bytes"
	"io"
	"strings"
	"testing"
)

func TestGitEnvironment(t *testing.T) {
	t.Setenv("GIT_CONFIG_COUNT", "1")
	t.Setenv("GIT_INDEX_FILE", "outside")
	t.Setenv("GIT_DIR", "outside")
	g := Runner{Home: t.TempDir()}
	env, err := g.environment(map[string]string{"GIT_AUTHOR_NAME": "Nice"})
	if err != nil {
		t.Fatal(err)
	}
	for _, pair := range env {
		key, _, _ := strings.Cut(pair, "=")
		switch key {
		case "GIT_DIR", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT":
			t.Fatal(pair)
		}
	}
	if _, err := g.environment(map[string]string{"GIT_DIR": "elsewhere"}); err == nil {
		t.Fatal("untrusted environment allowed")
	}
}

func TestOutputBound(t *testing.T) {
	b := &limitedOutput{limit: 32}
	if _, err := io.Copy(b, bytes.NewBuffer(make([]byte, 33))); err == nil || !b.overflow {
		t.Fatal("overflow accepted")
	}
}
