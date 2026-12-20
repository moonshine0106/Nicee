package webcheck

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strings"
)

func (host *engine) event(message cdpMessage) {
	host.mutex.Lock()
	defer host.mutex.Unlock()
	if message.Method == "Runtime.bindingCalled" && message.Session == host.session {
		var event struct {
			Context int    `json:"executionContextId"`
			Name    string `json:"name"`
		}
		if json.Unmarshal(message.Params, &event) == nil && event.Context == host.controller &&
			(event.Name == "__niceCall" || event.Name == "__niceDone") {
			select {
			case host.callbacks <- message:
			case <-host.ctx.Done():
			}
		}
		return
	}
	if message.Method == "Target.targetCreated" {
		var event struct {
			Info struct {
				Target  string `json:"targetId"`
				Opener  string `json:"openerId"`
				Context string `json:"browserContextId"`
			} `json:"targetInfo"`
		}
		if json.Unmarshal(message.Params, &event) == nil && event.Info.Opener != "" {
			for _, page := range host.pages {
				if page.browser == event.Info.Context {
					go func() {
						_ = host.cdp.call(host.ctx, "", "Target.closeTarget", fields{"targetId": event.Info.Target}, nil)
					}()
					break
				}
			}
		}
		return
	}
	for _, p := range host.pages {
		if p.session == message.Session {
			host.pageEvent(p, message)
			return
		}
	}
}

func (host *engine) pageEvent(p *page, message cdpMessage) {
	switch message.Method {
	case "Page.javascriptDialogOpening":
		go func() {
			_ = host.cdp.call(host.ctx, p.session, "Page.handleJavaScriptDialog", fields{"accept": false}, nil)
		}()
	case "Network.requestWillBeSent":
		var event struct {
			Request struct{ URL string }
		}
		if json.Unmarshal(message.Params, &event) == nil {
			u, err := url.Parse(event.Request.URL)
			if err == nil && !host.allowed(event.Request.URL) && u.Scheme != "data" && u.Scheme != "blob" {
				p.failure("无法离线加载 " + u.Hostname() + u.Path)
			}
		}
	case "Network.responseReceived":
		var event struct {
			Response struct {
				URL    string
				Status int
			}
		}
		if json.Unmarshal(message.Params, &event) == nil && event.Response.Status >= 400 && host.allowed(event.Response.URL) {
			u, _ := url.Parse(event.Response.URL)
			p.failure(fmt.Sprintf("%d %s", event.Response.Status, u.Path))
		}
	case "Network.loadingFailed":
		var event struct {
			Error    string `json:"errorText"`
			Canceled bool   `json:"canceled"`
		}
		if json.Unmarshal(message.Params, &event) == nil && !event.Canceled {
			p.failure(event.Error)
		}
	case "Runtime.consoleAPICalled":
		var event struct {
			Type string
			Args []struct {
				Value       json.RawMessage
				Description string
			}
			StackTrace struct {
				CallFrames []struct{ LineNumber int }
			}
		}
		if json.Unmarshal(message.Params, &event) != nil || event.Type != "error" {
			return
		}
		var output []string
		for _, arg := range event.Args {
			var text string
			if json.Unmarshal(arg.Value, &text) != nil {
				text = string(arg.Value)
			}
			if text == "" {
				text = arg.Description
			}
			output = append(output, short(text, 300))
			if len(output) >= 8 {
				break
			}
		}
		text := strings.Join(output, " ")
		if frames := event.StackTrace.CallFrames; len(frames) > 0 {
			text += fmt.Sprintf(" · 行 %d", frames[0].LineNumber+1)
		}
		p.failure(text)
	case "Runtime.exceptionThrown":
		var event struct {
			Details struct {
				Text       string
				LineNumber int
				Exception  struct{ Description string }
			} `json:"exceptionDetails"`
		}
		if json.Unmarshal(message.Params, &event) == nil {
			description := strings.SplitN(event.Details.Exception.Description, "\n", 2)[0]
			p.failure(fmt.Sprintf("%s %s · 行 %d", event.Details.Text, description, event.Details.LineNumber+1))
		}
	}
}

func (p *page) failure(message string) {
	if message == "" || len(p.errors) >= 10 || strings.Contains(message, "favicon.ico") {
		return
	}
	message = short(message, 300)
	if !slices.Contains(p.errors, message) {
		p.errors = append(p.errors, message)
	}
}

type keySpec struct {
	key, code string
	virtual   int
}

var inputKeys = map[string]keySpec{
	"Enter": {"Enter", "Enter", 13}, "Space": {" ", "Space", 32},
	"Tab": {"Tab", "Tab", 9}, "Escape": {"Escape", "Escape", 27},
	"Left": {"ArrowLeft", "ArrowLeft", 37}, "Up": {"ArrowUp", "ArrowUp", 38},
	"Right": {"ArrowRight", "ArrowRight", 39}, "Down": {"ArrowDown", "ArrowDown", 40},
	"Home": {"Home", "Home", 36}, "End": {"End", "End", 35},
	"PageUp": {"PageUp", "PageUp", 33}, "PageDown": {"PageDown", "PageDown", 34},
	"Backspace": {"Backspace", "Backspace", 8},
}

func (host *engine) input(session string, raw json.RawMessage) error {
	var event struct {
		Type    string
		KeyCode string
		X, Y    int
	}
	if err := json.Unmarshal(raw, &event); err != nil {
		return err
	}
	switch event.Type {
	case "mouseMove", "mouseDown", "mouseUp":
		method := map[string]string{"mouseMove": "mouseMoved", "mouseDown": "mousePressed", "mouseUp": "mouseReleased"}[event.Type]
		params := fields{"type": method, "x": event.X, "y": event.Y}
		if event.Type != "mouseMove" {
			params["button"] = "left"
			params["clickCount"] = 1
		}
		if event.Type == "mouseDown" {
			params["buttons"] = 1
		}
		return host.cdp.call(host.ctx, session, "Input.dispatchMouseEvent", params, nil)
	case "keyDown", "keyUp":
		spec, ok := inputKeys[event.KeyCode]
		if !ok {
			return errors.New("无效的网页验收按键")
		}
		method := event.Type
		if method == "keyDown" {
			method = "rawKeyDown"
		}
		return host.cdp.call(host.ctx, session, "Input.dispatchKeyEvent",
			fields{"type": method, "key": spec.key, "code": spec.code,
				"windowsVirtualKeyCode": spec.virtual, "nativeVirtualKeyCode": spec.virtual}, nil)
	case "char":
		return host.cdp.call(host.ctx, session, "Input.dispatchKeyEvent",
			fields{"type": "char", "text": event.KeyCode, "unmodifiedText": event.KeyCode}, nil)
	default:
		return errors.New("无效的网页验收输入")
	}
}
