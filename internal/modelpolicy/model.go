// Package modelpolicy shares channel restrictions across the desktop and the worker.
package modelpolicy

import (
	"os"
	"regexp"
	"strings"
)

const DSH = "deepseek_harness"
const OpenKodo = "openkodo/deepseek-v4.1-flash-1214"

var identifier = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9._:/@+-]{0,149}$`)

func ValidID(id string) bool { return identifier.MatchString(id) }

// Workflows use the intersection of the provider format and the stored graph format.
func WorkflowID(id string) bool {
	return len(id) <= 128 && ValidID(id) && !strings.ContainsAny(id, "@+")
}
func Extras() bool { return os.Getenv("NICE_MYGO_PROVIDERS") == "all" }
func Enabled(provider string) bool {
	switch provider {
	case DSH:
		return true
	case "antigravity", "codex", "opencode", "claude_code":
		return Extras()
	}
	return false
}

// Allowed also serves one-off manual reviews. Those use the provider's native
// ID syntax. Persisted workflow nodes additionally require WorkflowID.
func Allowed(provider, id string) bool {
	if provider == DSH {
		return id == OpenKodo
	}
	v := strings.ToLower(id)
	return Enabled(provider) && ValidID(id) && !strings.Contains(v, "deepseek") && !strings.Contains(v, "openkodo")
}
