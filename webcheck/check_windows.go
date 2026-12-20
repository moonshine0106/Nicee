package webcheck

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"net/url"
	"strings"
	"sync"
	"time"
)

//go:embed probes.js
var probeScript string

//go:embed runner.js
var runnerScript string

type fields map[string]any

type engine struct {
	ctx        context.Context
	address    *url.URL
	proxy      string
	cdp        *cdpClient
	session    string
	controller int
	callbacks  chan cdpMessage
	mutex      sync.Mutex
	pages      map[int]*page
	nextPage   int
}

type page struct {
	session string
	browser string
	world   int
	frame   frame
	images  []image.Image
	errors  []string
}

type frame struct {
	ID     string `json:"id"`
	Loader string `json:"loaderId"`
	URL    string `json:"url"`
}

func Check(payload map[string]any) (map[string]any, error) {
	return CheckContext(context.Background(), payload)
}

func CheckContext(parent context.Context, payload map[string]any) (map[string]any, error) {
	address, token, err := readAccess(payload)
	if err != nil {
		return nil, err
	}
	timeout := 26 * time.Second
	if payload["steps"] != nil {
		timeout = 43 * time.Second
	}
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()
	proxy, closeProxy, err := startPreviewProxy(address, token)
	if err != nil {
		return nil, err
	}
	defer closeProxy()
	browser, err := startBrowser(proxy)
	if err != nil {
		return nil, err
	}
	defer browser.close()
	addr, err := browser.addr(ctx)
	if err != nil {
		return nil, err
	}
	host := &engine{ctx: ctx, address: address, proxy: proxy, callbacks: make(chan cdpMessage, 4), pages: make(map[int]*page)}
	host.cdp, err = connectCDP(addr, host.event)
	if err != nil {
		return nil, fmt.Errorf("无法连接网页验收浏览器: %w", err)
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 450*time.Millisecond)
		defer cancel()
		_ = host.cdp.call(cleanup, "", "Browser.close", fields{}, nil)
		_ = host.cdp.wire.Close()
		<-host.cdp.done
	}()
	return host.run(payload)
}

type targetResponse struct {
	Target  string `json:"targetId"`
	Session string `json:"sessionId"`
	Context string `json:"browserContextId"`
}

func (host *engine) target(browser string) (string, error) {
	var target targetResponse
	params := fields{"url": "about:blank"}
	if browser != "" {
		params["browserContextId"] = browser
	}
	if err := host.cdp.call(host.ctx, "", "Target.createTarget", params, &target); err != nil {
		return "", err
	}
	err := host.cdp.call(host.ctx, "", "Target.attachToTarget", fields{"targetId": target.Target, "flatten": true}, &target)
	return target.Session, err
}

func (host *engine) currentFrame(session string) (frame, error) {
	var frames struct {
		Tree struct {
			Frame frame `json:"frame"`
		} `json:"frameTree"`
	}
	err := host.cdp.call(host.ctx, session, "Page.getFrameTree", fields{}, &frames)
	return frames.Tree.Frame, err
}

func (host *engine) isolatedWorld(session, frameID string) (int, error) {
	var world struct {
		ID int `json:"executionContextId"`
	}
	err := host.cdp.call(host.ctx, session, "Page.createIsolatedWorld",
		fields{"frameId": frameID, "worldName": "nice-acceptance"}, &world)
	return world.ID, err
}

func (host *engine) evaluate(session string, world int, code string, wait bool) (json.RawMessage, error) {
	var result struct {
		Value struct {
			JSON json.RawMessage `json:"value"`
		} `json:"result"`
		Exception *struct {
			Text      string `json:"text"`
			Exception struct {
				Description string `json:"description"`
			} `json:"exception"`
		} `json:"exceptionDetails"`
	}
	err := host.cdp.call(host.ctx, session, "Runtime.evaluate", fields{
		"expression": code, "contextId": world, "awaitPromise": wait, "returnByValue": true,
	}, &result)
	if err != nil {
		return nil, err
	}
	if result.Exception != nil {
		message := result.Exception.Exception.Description
		if message == "" {
			message = result.Exception.Text
		}
		return nil, errors.New(short(strings.SplitN(message, "\n", 2)[0], 300))
	}
	return result.Value.JSON, nil
}

func (host *engine) run(payload map[string]any) (map[string]any, error) {
	if err := host.cdp.call(host.ctx, "", "Target.setDiscoverTargets", fields{"discover": true}, nil); err != nil {
		return nil, err
	}
	session, err := host.target("")
	if err != nil {
		return nil, err
	}
	frame, err := host.currentFrame(session)
	if err != nil {
		return nil, err
	}
	world, err := host.isolatedWorld(session, frame.ID)
	if err != nil {
		return nil, err
	}
	host.mutex.Lock()
	host.session, host.controller = session, world
	host.mutex.Unlock()
	for _, binding := range []string{"__niceCall", "__niceDone"} {
		if err := host.cdp.call(host.ctx, session, "Runtime.addBinding",
			fields{"name": binding, "executionContextId": world}, nil); err != nil {
			return nil, err
		}
	}
	access := fields{}
	for _, key := range []string{"visual", "animation", "speed", "theme", "persistTheme", "playback", "resume", "steps"} {
		if value, ok := payload[key]; ok {
			access[key] = value
		}
	}
	data, err := json.Marshal(access)
	if err != nil {
		return nil, err
	}
	code := probeScript + "\n" + runnerScript + "\n" +
		"void runCheck(" + string(data) + ").then(result => __niceDone(JSON.stringify({result})), " +
		"error => __niceDone(JSON.stringify({error: error.message})));"
	if _, err := host.evaluate(session, world, code, false); err != nil {
		return nil, err
	}
	for {
		select {
		case <-host.ctx.Done():
			return nil, fmt.Errorf("网页验收超时或已取消: %w", host.ctx.Err())
		case <-host.cdp.done:
			return nil, errors.New("网页验收浏览器已关闭")
		case message := <-host.callbacks:
			var event struct {
				Name    string `json:"name"`
				Payload string `json:"payload"`
			}
			if err := json.Unmarshal(message.Params, &event); err != nil {
				return nil, err
			}
			if event.Name == "__niceDone" {
				var response struct {
					Result map[string]any `json:"result"`
					Error  string         `json:"error"`
				}
				if err := json.Unmarshal([]byte(event.Payload), &response); err != nil {
					return nil, err
				}
				if response.Error != "" {
					return nil, errors.New(response.Error)
				}
				return response.Result, nil
			}
			var request probeRequest
			if err := json.Unmarshal([]byte(event.Payload), &request); err != nil {
				return nil, err
			}
			value, probeErr := host.probe(request)
			reply := fields{"id": request.ID, "value": value}
			if probeErr != nil {
				reply["error"] = probeErr.Error()
			}
			encoded, err := json.Marshal(reply)
			if err != nil {
				return nil, err
			}
			if _, err := host.evaluate(session, world, "globalThis.niceReply("+string(encoded)+")", false); err != nil {
				return nil, err
			}
		}
	}
}

func (host *engine) openPage() (int, error) {
	var target targetResponse
	err := host.cdp.call(host.ctx, "", "Target.createBrowserContext",
		fields{"disposeOnDetach": true, "proxyServer": "http://" + host.proxy, "proxyBypassList": "<-loopback>"}, &target)
	if err != nil {
		return 0, err
	}
	session, err := host.target(target.Context)
	if err != nil {
		return 0, err
	}
	p := &page{session: session, browser: target.Context, errors: []string{}}
	host.mutex.Lock()
	host.nextPage++
	id := host.nextPage
	host.pages[id] = p
	host.mutex.Unlock()
	if err := host.cdp.call(host.ctx, "", "Browser.setDownloadBehavior",
		fields{"behavior": "deny", "browserContextId": target.Context}, nil); err != nil {
		return 0, err
	}
	for _, setting := range []struct {
		method string
		params fields
	}{
		{"Page.enable", fields{}}, {"Runtime.enable", fields{}}, {"Network.enable", fields{}},
		{"Network.setBypassServiceWorker", fields{"bypass": true}},
		{"Emulation.setDeviceMetricsOverride", fields{"width": 1000, "height": 680, "deviceScaleFactor": 1, "mobile": false}},
		{"Page.setInterceptFileChooserDialog", fields{"enabled": true}},
		{"Page.bringToFront", fields{}},
	} {
		if err := host.cdp.call(host.ctx, session, setting.method, setting.params, nil); err != nil {
			return 0, err
		}
	}
	var navigation struct {
		Error string `json:"errorText"`
	}
	if err := host.cdp.call(host.ctx, session, "Page.navigate", fields{"url": host.address.String()}, &navigation); err != nil {
		return 0, err
	}
	if navigation.Error != "" {
		return 0, errors.New("无法打开网页快照 · " + navigation.Error)
	}
	return id, host.waitForPage(p, "")
}

func (host *engine) waitForPage(p *page, oldLoader string) error {
	ticker := time.NewTicker(40 * time.Millisecond)
	defer ticker.Stop()
	limit := time.NewTimer(6 * time.Second)
	defer limit.Stop()
	for {
		frame, err := host.currentFrame(p.session)
		if err == nil && frame.Loader != oldLoader && host.allowed(frame.URL) {
			world, err := host.isolatedWorld(p.session, frame.ID)
			if err == nil {
				ready, err := host.evaluate(p.session, world, "document.readyState", false)
				if err == nil && string(ready) == `"complete"` {
					p.frame, p.world = frame, world
					return nil
				}
			}
		}
		select {
		case <-limit.C:
			return errors.New("网页未能在限定时间内加载完成")
		case <-host.ctx.Done():
			return host.ctx.Err()
		case <-ticker.C:
		}
	}
}

func (host *engine) allowed(address string) bool {
	u, err := url.Parse(address)
	return err == nil && u.Scheme == host.address.Scheme && u.Host == host.address.Host
}

type probeRequest struct {
	ID     int             `json:"id"`
	Page   int             `json:"page"`
	Action string          `json:"action"`
	Params json.RawMessage `json:"params"`
}

func (host *engine) probe(request probeRequest) (any, error) {
	if request.Action == "open" {
		return host.openPage()
	}
	host.mutex.Lock()
	p := host.pages[request.Page]
	host.mutex.Unlock()
	if p == nil {
		return nil, errors.New("无效的网页验收页面")
	}
	switch request.Action {
	case "close":
		host.mutex.Lock()
		delete(host.pages, request.Page)
		host.mutex.Unlock()
		return nil, host.cdp.call(host.ctx, "", "Target.disposeBrowserContext",
			fields{"browserContextId": p.browser}, nil)
	case "reload":
		if err := host.cdp.call(host.ctx, p.session, "Page.reload", fields{}, nil); err != nil {
			return nil, err
		}
		return nil, host.waitForPage(p, p.frame.Loader)
	case "errors":
		host.mutex.Lock()
		defer host.mutex.Unlock()
		return append([]string{}, p.errors...), nil
	case "evaluate":
		var args struct{ Code string }
		if err := json.Unmarshal(request.Params, &args); err != nil {
			return nil, err
		}
		return host.evaluate(p.session, p.world, args.Code, true)
	case "insert":
		return nil, host.cdp.call(host.ctx, p.session, "Input.insertText", request.Params, nil)
	case "input":
		return nil, host.input(p.session, request.Params)
	case "capture":
		return host.capture(p)
	case "sample", "jpeg":
		return screenshotProbe(p, request)
	default:
		return nil, errors.New("不支持的网页验收操作")
	}
}

func short(text string, limit int) string {
	points := []rune(text)
	if len(points) > limit {
		return string(points[:limit])
	}
	return text
}
