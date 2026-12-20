package webcheck

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

var (
	netDialer   = net.Dialer{Timeout: 2 * time.Second}
	previewKey  = regexp.MustCompile(`^[0-9a-f]{48}$`)
	devtoolsURL = regexp.MustCompile(`^/devtools/browser/[0-9a-f-]+$`)
)

func readAccess(payload map[string]any) (*url.URL, string, error) {
	address, _ := payload["url"].(string)
	token, _ := payload["token"].(string)
	u, err := url.Parse(address)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" ||
		u.User != nil || u.Port() == "" || !previewKey.MatchString(token) {
		return nil, "", errors.New("无效的作品地址")
	}
	port, err := strconv.ParseUint(u.Port(), 10, 16)
	if err != nil || port == 0 {
		return nil, "", errors.New("无效的作品端口")
	}
	return u, token, nil
}

// Chrome receives only a proxy address. The worker's preview authorization
// never becomes a browser header, cookie, URL or JavaScript value.
func startPreviewProxy(origin *url.URL, token string) (string, func(), error) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return "", nil, err
	}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return netDialer.DialContext(ctx, "tcp4", origin.Host)
		},
		ResponseHeaderTimeout: 8 * time.Second,
	}
	upstream := &url.URL{Scheme: origin.Scheme, Host: origin.Host}
	reverse := &httputil.ReverseProxy{
		Transport: transport,
		Rewrite: func(request *httputil.ProxyRequest) {
			request.SetURL(upstream)
			request.Out.Host = origin.Host
			request.Out.Header.Set("X-Nice-Preview", token)
		},
	}
	server := &http.Server{
		ReadHeaderTimeout: 3 * time.Second,
		IdleTimeout:       8 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// The worker only serves snapshot assets via GET. In particular,
			// CONNECT, WebSocket upgrades and proxy requests for HTTPS never pass.
			if r.Method != http.MethodGet || r.URL.Scheme != "http" || r.URL.Host != origin.Host ||
				r.URL.User != nil || r.Header.Get("Upgrade") != "" {
				http.Error(w, "Unavailable in offline preview", http.StatusForbidden)
				return
			}
			reverse.ServeHTTP(w, r)
		}),
	}
	go func() { _ = server.Serve(listener) }()
	return listener.Addr().String(), func() {
		_ = server.Close()
		transport.CloseIdleConnections()
	}, nil
}

func findBrowser() (string, error) {
	homes := []string{os.Getenv("ProgramW6432"), os.Getenv("ProgramFiles"), os.Getenv("ProgramFiles(x86)"), os.Getenv("LOCALAPPDATA")}
	for _, name := range []string{filepath.Join("Google", "Chrome", "Application", "chrome.exe"),
		filepath.Join("Microsoft", "Edge", "Application", "msedge.exe")} {
		for _, dir := range homes {
			if !filepath.IsAbs(dir) {
				continue
			}
			path := filepath.Join(dir, name)
			if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
				return path, nil
			}
		}
	}
	return "", errors.New("找不到已安装的 Chrome 或 Edge，无法运行网页验收")
}

type browserProcess struct {
	cmd     *exec.Cmd
	profile string
	exited  chan struct{}
	logFile *os.File
}

func startBrowser(proxy string) (*browserProcess, error) {
	exe, err := findBrowser()
	if err != nil {
		return nil, err
	}
	profile, err := os.MkdirTemp("", "nice-web-check-")
	if err != nil {
		return nil, err
	}
	diagnostics, err := os.Create(filepath.Join(profile, "startup.log"))
	if err != nil {
		_ = os.RemoveAll(profile)
		return nil, err
	}
	cmd := exec.Command(exe,
		"--headless=new", "--user-data-dir="+profile, "--no-first-run", "--no-default-browser-check",
		"--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
		"--remote-allow-origins=http://127.0.0.1",
		"--proxy-server=http://"+proxy, "--proxy-bypass-list=<-loopback>",
		"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
		"--disable-background-networking", "--disable-component-update",
		"--disable-default-apps", "--disable-extensions", "--disable-sync", "--disable-quic",
		"--disable-background-timer-throttling", "--disable-renderer-backgrounding",
		"--disable-backgrounding-occluded-windows", "--disable-notifications", "--deny-permission-prompts",
		"--mute-audio", "--autoplay-policy=no-user-gesture-required",
		"--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
		"--disable-features=MediaRouter,OptimizationGuideModelDownloading,AutofillServerCommunication",
		"--window-size=1000,680", "about:blank")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	cmd.Dir = profile
	cmd.Stderr = diagnostics
	cmd.Env = []string{"TEMP=" + profile, "TMP=" + profile}
	for _, key := range []string{"SystemRoot", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "ProgramFiles",
		"ProgramW6432", "ProgramFiles(x86)", "NUMBER_OF_PROCESSORS"} {
		if value := os.Getenv(key); value != "" {
			cmd.Env = append(cmd.Env, key+"="+value)
		}
	}
	if err := cmd.Start(); err != nil {
		_ = diagnostics.Close()
		_ = os.RemoveAll(profile)
		return nil, err
	}
	browser := &browserProcess{cmd: cmd, profile: profile, exited: make(chan struct{}), logFile: diagnostics}
	go func() {
		_ = cmd.Wait()
		close(browser.exited)
	}()
	return browser, nil
}

func (browser *browserProcess) addr(ctx context.Context) (string, error) {
	started, cancel := context.WithTimeout(ctx, 9*time.Second)
	defer cancel()
	ticker := time.NewTicker(35 * time.Millisecond)
	defer ticker.Stop()
	for {
		raw, err := os.ReadFile(filepath.Join(browser.profile, "DevToolsActivePort"))
		if err == nil {
			parts := strings.Fields(string(raw))
			if len(parts) == 2 && devtoolsURL.MatchString(parts[1]) {
				port, err := strconv.ParseUint(parts[0], 10, 16)
				if err == nil && port > 0 {
					return "ws://127.0.0.1:" + parts[0] + parts[1], nil
				}
			}
		}
		select {
		case <-started.Done():
			return "", fmt.Errorf("无界面浏览器启动超时: %w", started.Err())
		case <-browser.exited:
			diagnostic, _ := os.ReadFile(browser.logFile.Name())
			if lines := strings.Fields(string(diagnostic)); len(lines) > 0 {
				return "", fmt.Errorf("无界面浏览器启动后提前退出 · %s", short(strings.Join(lines, " "), 300))
			}
			return "", errors.New("无界面浏览器启动后提前退出")
		case <-ticker.C:
		}
	}
}

func (browser *browserProcess) close() {
	select {
	case <-browser.exited:
	case <-time.After(650 * time.Millisecond):
		_ = browser.cmd.Process.Kill()
		<-browser.exited
	}
	_ = browser.logFile.Close()
	for range 5 {
		if os.RemoveAll(browser.profile) == nil {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
}
