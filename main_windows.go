// Nice Studio 0.9.6 for MyGo. Windows only.
package main

import (
	"context"
	"embed"
	"errors"
	"fmt"
	"io/fs"
	"nice.studio/mygo/webcheck"
	"os"
	"os/exec"
	"path/filepath"
	"sync"

	"github.com/egoist/mygo"
	"nice.studio/mygo/worker"
)

//go:embed all:web
var assets embed.FS

var messages = mygo.NewEvent[string]("nice-workflow")

type Host struct {
	main          *mygo.Window
	data, backend string
	initMu        sync.Mutex
	client        *worker.Client
	closing       bool
	previewMu     sync.Mutex
	previews      map[*mygo.Page]grant
}

func restrict(w *mygo.Window) {
	p := w.Page()
	p.SetPermissionHandler(func(mygo.PermissionRequest) bool { return false })
	p.SetWindowOpenHandler(func(mygo.WindowOpenRequest) *mygo.WindowOptions { return nil })
	p.OnWillNavigate(func(e *mygo.NavigateEvent) { e.PreventDefault() })
}

var silentProbe bool

// Only explicit actions call this. A close, Escape or failure never authorizes.
var confirmAction = func(w *mygo.Window, action, summary string) bool {
	if silentProbe || w == nil || w.IsDestroyed() {
		return false
	}
	label := map[string]string{"确认测试命令": "确认测试命令", "resolveApproval": "确认审批", "launch_competition": "启动双方案", "确认合并": "确认合并", "recoverMission": "确认恢复操作", "recoverWorkflowWriteNode": "确认处理写入", "authorizeWorkflowCandidateProtectedPaths": "确认路径授权", "resumeWorkflowQuotaNode": "确认继续任务"}[action]
	if label == "" {
		return false
	}
	result, err := mygo.Dialog.Message(mygo.MessageOptions{Parent: w, Type: mygo.MessageWarning, Title: "Nice · 项目操作", Message: label, Detail: summary, Buttons: []string{"取消", label}, DefaultButton: 0, CancelButton: 0, DestructiveButtons: []int{1}})
	return err == nil && result.Button == 1
}
var chooseWorkspace = func(w *mygo.Window, create bool) (string, error) {
	title := "选择项目目录"
	if create {
		title = "选择空文件夹，新建项目"
	}
	paths, err := mygo.Dialog.Open(mygo.OpenDialogOptions{Parent: w, Title: title, Directory: true, ButtonLabel: "选择目录"})
	if err != nil || len(paths) != 1 {
		return "", err
	}
	return paths[0], nil
}

func failed(code, message string) map[string]any {
	return map[string]any{"ok": false, "error": map[string]string{"code": code, "message": message}}
}

func (h *Host) business(method string, args []any) (any, error) {
	h.initMu.Lock()
	if h.closing {
		h.initMu.Unlock()
		return nil, errors.New("工作台已关闭")
	}
	if h.client == nil && method == "listPresets" {
		defer h.initMu.Unlock()
		return worker.ListLivePresets(h.data)
	}
	if h.client == nil {
		client, err := worker.NewLive(h.backend, h.data, func(line string) {
			if !h.main.IsDestroyed() {
				_ = messages.Emit(h.main, line)
			}
		}, webcheck.Check, func(action, summary string) bool { return confirmAction(h.main, action, summary) })
		if err != nil {
			h.initMu.Unlock()
			return map[string]any{"ok": false, "error": map[string]string{"code": "WORKER_UNAVAILABLE", "message": err.Error()}}, nil
		}
		h.client = client
	}
	c := h.client
	h.initMu.Unlock()
	if silentProbe && method == "signProjectPolicy" {
		return failed("PROBE_SIGN_DISABLED", "测试程序不签署项目权限。"), nil
	}
	if method == "selectWorkspaceDialog" {
		if len(args) != 1 || (args[0] != "open" && args[0] != "create") {
			return failed("INVALID_PARAMS", "请选择打开或新建项目。"), nil
		}
		create := args[0] == "create"
		path, err := chooseWorkspace(h.main, create)
		if err != nil {
			return failed("WORKSPACE_DIALOG_FAILED", "无法打开目录选择器。"), nil
		}
		if path == "" {
			return map[string]any{"cancelled": true}, nil
		}
		return c.BindWorkspace(path, create)
	}
	result, err := c.Call(method, map[string]any{"args": args})
	if err != nil {
		return nil, err
	}
	obj, _ := result.(map[string]any)
	if obj != nil {
		if preview, ok := obj["preview"]; ok && method == "webResult" {
			g, _ := preview.(map[string]any)
			return h.openPreview(c, g), nil
		}
		if method == "openWorkspace" || method == "webResult" {
			if path, has := obj["path"].(string); has {
				if silentProbe || !filepath.IsAbs(path) {
					return failed("FOLDER_UNAVAILABLE", "无法打开目录。"), nil
				}
				info, err := os.Stat(path)
				if err != nil || !info.IsDir() {
					return failed("FOLDER_UNAVAILABLE", "目录已移除。"), nil
				}
				cmd := exec.Command(filepath.Join(os.Getenv("SystemRoot"), "explorer.exe"), path)
				if err = cmd.Start(); err != nil {
					return failed("FOLDER_UNAVAILABLE", "无法打开目录。"), nil
				}
				go cmd.Wait()
				return map[string]bool{"ok": true}, nil
			}
		}
	}
	return result, nil
}

// The trusted workbench only receives handles. Folder paths come from the native picker.
func (h *Host) Call(ctx context.Context, method string, args []any) (any, error) {
	if h.main == nil || mygo.CallerWindow(ctx) != h.main || mygo.CallerPage(ctx) != h.main.Page() {
		return nil, errors.New("只有工作台可以调用任务服务")
	}
	switch method {
	case "windowClose":
		h.main.Close()
	case "windowMinimize":
		h.main.Minimize()
	case "windowToggleMaximize":
		h.main.ToggleMaximize()
	default:
		return h.business(method, args)
	}
	return nil, nil
}

func (h *Host) shutdown() {
	h.initMu.Lock()
	h.closing = true
	c := h.client
	h.initMu.Unlock()
	if c != nil {
		c.Close()
	}
}

func run() error {
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	data := os.Getenv("NICE_LIVE_DATA_DIR")
	if data == "" {
		base, err := os.UserCacheDir()
		if err != nil {
			return err
		}
		data = filepath.Join(base, "NiceStudio-MyGo")
	}
	if !filepath.IsAbs(data) {
		return errors.New("需要独立的绝对数据目录")
	}
	if err := os.MkdirAll(data, 0700); err != nil {
		return err
	}
	{
		if err := os.Setenv("WEBVIEW2_USER_DATA_FOLDER", filepath.Join(data, "WebView2")); err != nil {
			return err
		}
	}
	mygo.App.SetName("Nice Studio · MyGo")
	mygo.App.SetVersion("0.9.6")
	mygo.App.SetPath(mygo.PathUserData, data)
	web, err := fs.Sub(assets, "web")
	if err != nil {
		return err
	}
	if err := registerFrontend(web); err != nil {
		return err
	}
	h := &Host{backend: filepath.Join(filepath.Dir(executable), "backend"), data: filepath.Join(data, "live"), previews: make(map[*mygo.Page]grant)}
	if err := mygo.Protocol.HandleFunc("nicepreview", h.servePreview); err != nil {
		return err
	}
	mygo.Bind(h)
	mygo.App.WhenReady(func() {
		h.main = mygo.NewWindow(mygo.WindowOptions{Title: "Nice Studio · MyGo", Hidden: silentProbe, DisableFocus: silentProbe, Width: 1360, Height: 860, UseContentSize: true, MinWidth: 960, MinHeight: 620, Page: mygo.PageOptions{BackgroundThrottling: mygo.ThrottlingOff, DevTools: mygo.DevToolsDisabled}})
		restrict(h.main)
		h.main.OnClosed(func() { mygo.App.Quit() })
		if err := h.main.Page().LoadURL("/"); err != nil {
			fmt.Fprintln(os.Stderr, err)
			mygo.App.Quit()
		}
	})
	defer h.shutdown()
	return mygo.App.Run()
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
