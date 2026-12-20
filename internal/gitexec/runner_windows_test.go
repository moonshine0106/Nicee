package gitexec

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"io"
	"os"
	"path/filepath"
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

func TestFrozenFilesAreRechecked(t *testing.T) {
	dir := t.TempDir()
	if err := os.Mkdir(filepath.Join(dir, "info"), 0700); err != nil {
		t.Fatal(err)
	}
	config, attrs := filepath.Join(dir, "config"), filepath.Join(dir, "info", "attributes")
	for _, p := range []string{config, attrs} {
		if err := os.WriteFile(p, []byte("old"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	f := &Frozen{Common: dir, GitDir: dir}
	g := Runner{Frozen: f, Home: dir}
	f.Config, _ = f.ConfigHash(dir)
	f.Attributes, _ = f.AttributesHash(dir)
	sum := fmt.Sprintf("%x", sha256.Sum256([]byte("old")))
	if f.Attributes != fmt.Sprintf("%x", sha256.Sum256([]byte(sum+"|"+sum+"|MISSING"))) || g.verify() != nil {
		t.Fatal("incompatible digest")
	}
	for _, p := range []string{config, attrs} {
		stat, _ := os.Stat(p)
		if err := os.WriteFile(p, []byte("new"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(p, stat.ModTime(), stat.ModTime()); err != nil {
			t.Fatal(err)
		}
		if g.verify() == nil {
			t.Fatal("stale context accepted", p)
		}
		if err := os.WriteFile(p, []byte("old"), 0600); err != nil || g.verify() != nil {
			t.Fatal(err)
		}
	}
}
