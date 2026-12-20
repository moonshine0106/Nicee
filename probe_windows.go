//go:build niceliveprobe

package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"github.com/egoist/mygo"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func fixtureCommand() []string {
	exe, _ := os.Executable()
	return []string{filepath.Join(filepath.Dir(exe), "fixture-check.exe")}
}

func init() {
	silentProbe = true
	// An instrumented test build can accept only the fixed JSON check and a merge in its disposable,
	// remote-free fixture. Production cannot compile this closure.
	confirmAction = func(_ *mygo.Window, action, summary string) bool {
		repo := filepath.Clean(os.Getenv("NICE_PROBE_WORKSPACE"))
		mode := os.Getenv("NICE_PROBE_MODE")
		if (mode == "general" || mode == "goPlan") && action == "确认测试命令" {
			argv, _ := json.Marshal(fixtureCommand())
			return filepath.IsAbs(repo) && filepath.Base(repo) == "复习记录" && filepath.Base(filepath.Dir(repo)) == "validation" &&
				strings.HasPrefix(summary, "项目 "+repo+"\n") && strings.Count(summary, "\n") == 4 && strings.HasSuffix(summary, "\n\n1. "+string(argv))
		}
		return (mode == "merge" || mode == "goMerge") && action == "确认合并" && filepath.IsAbs(repo) &&
			filepath.Base(repo) == "复习记录" && filepath.Base(filepath.Dir(repo)) == "validation" &&
			strings.HasPrefix(summary, "项目 "+repo+"\n") && strings.Contains(summary, " 合并到 main？")
	}
	chooseWorkspace = func(_ *mygo.Window, create bool) (string, error) {
		if create {
			return "", errors.New("open only")
		}
		return os.Getenv("NICE_PROBE_WORKSPACE"), nil
	}
}

// Probe and the injected driver are excluded from the portable build.
func (h *Host) Probe(ctx context.Context, step string, data map[string]any) (any, error) {
	if mygo.CallerWindow(ctx) != h.main || mygo.CallerPage(ctx) != h.main.Page() {
		return nil, errors.New("denied")
	}
	dest := os.Getenv("NICE_PROBE_LOG")
	if !filepath.IsAbs(dest) {
		return nil, errors.New("missing log dir")
	}
	switch step {
	case "fixtureCommand":
		return fixtureCommand(), nil
	case "mode":
		return os.Getenv("NICE_PROBE_MODE"), nil
	case "read":
		h.previewMu.Lock()
		var p *mygo.Page
		for page := range h.previews {
			p = page
		}
		h.previewMu.Unlock()
		if p == nil {
			return nil, nil
		}
		testCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
		defer cancel()
		return p.EvalContext(testCtx, `(async()=>{
          const b=document.querySelector("#finish"),s=document.querySelector("#summary");
          if (!b||!s) return {ready:false};
          let denied="absent";
          if (window.mygo?.call) {
            try {
              await window.mygo.call("Host.Call","listPresets",[]);
              denied="allowed";
            } catch(e) {denied=String(e).includes("PageOptions.Untrusted")?"untrusted":"other"}
          }
          const before=s.innerText;
          b.click();
          return {before,after:s.innerText,noBridge:!window.niceDesktop&&!window.niceHost&&["absent","untrusted"].includes(denied),denied};
        })()`)
	case "beforeImage", "image":
		raw, _ := data["image"].(string)
		b, err := base64.StdEncoding.DecodeString(raw)
		if err != nil || len(b) < 1000 || len(b) > 600000 || b[0] != 255 || b[1] != 216 {
			return nil, errors.New("bad screenshot")
		}
		return len(b), os.WriteFile(filepath.Join(dest, step+".jpg"), b, 0600)
	case "complete", "error":
		defer time.AfterFunc(350*time.Millisecond, func() { mygo.App.Quit() })
		if step == "complete" && strings.HasPrefix(os.Getenv("NICE_PROBE_MODE"), "go") {
			hello, err := h.business("ping", nil)
			if err != nil {
				return nil, err
			}
			if obj, ok := hello.(map[string]any); ok {
				data["runtime"] = obj["runtime"]
				data["engine"] = obj["engine"]
			}
		}
	}
	b, err := json.Marshal(map[string]any{"time": time.Now().UTC(), "step": step, "data": data})
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(dest, "trace.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	_, err = f.Write(append(b, '\n'))
	return true, err
}
