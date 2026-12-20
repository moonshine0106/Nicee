package worker

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	maxFrameBytes = 1 << 20
	maxPending    = 32
	requestLimit  = 45 * time.Second
)

type object = map[string]any

type bridgeError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (e *bridgeError) Error() string { return e.Code + ": " + e.Message }

type response struct {
	ID      uint64       `json:"id"`
	OK      bool         `json:"ok"`
	Result  object       `json:"result"`
	Error   *bridgeError `json:"error"`
	Event   string       `json:"event"`
	Payload object       `json:"payload"`
}

type Client struct {
	process *exec.Cmd
	stdin   io.WriteCloser
	data    string
	repo    string
	emit    func(string)

	stopReads chan struct{}
	exited    chan struct{}
	writes    chan []byte
	events    chan string
	nextID    atomic.Uint64
	closing   atomic.Bool
	closeOnce sync.Once
	mu        sync.Mutex
	pending   map[uint64]chan response

	workspaceMu sync.Mutex
	workspace   object
	presetMu    sync.Mutex
	backend     string
	live        *liveSession
}

func startWorker(backendDir, dataDir string, emit func(string), live *liveSession) (*Client, error) {
	backend, err := existingDirectory(backendDir)
	if err != nil {
		return nil, fmt.Errorf("找不到随程序提供的 Go 后端: %w", err)
	}
	launcher := filepath.Join(backend, "bin", "nice-supervisor.exe")
	for _, file := range []string{launcher, filepath.Join(backend, "bin", "nice-worker.exe")} {
		if info, err := os.Stat(file); err != nil || !info.Mode().IsRegular() {
			return nil, fmt.Errorf("运行组件缺失，请完整解压便携包。%s", file)
		}
		if resolved, err := filepath.EvalSymlinks(file); err != nil || !strings.EqualFold(file, resolved) {
			return nil, fmt.Errorf("拒绝加载重定向的运行组件。%s", file)
		}
	}
	environment, err := workerEnvironment()
	if err != nil {
		return nil, err
	}
	data, err := filepath.Abs(dataDir)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(data, 0700); err != nil {
		return nil, fmt.Errorf("创建应用数据目录: %w", err)
	}
	data, err = existingDirectory(data)
	if err != nil {
		return nil, err
	}
	if pathsOverlap(backend, data) {
		return nil, errors.New("应用数据目录必须和 Go 后端目录分开")
	}
	lock, err := lockData(filepath.Join(data, "demo.lock"))
	if err != nil {
		return nil, err
	}
	var scratch string
	started := false
	defer func() {
		if !started {
			if scratch != "" {
				cleanScratch(data, scratch)
			}
			lock.Close()
		}
	}()
	state, err := localDirectory(data, "state")
	if err != nil {
		return nil, err
	}
	scratch, err = os.MkdirTemp(data, "worker-tmp-")
	if err != nil {
		return nil, err
	}
	args := []string{"--parent-pid", strconv.Itoa(os.Getpid()), "--state-root", state}
	cmd := exec.Command(launcher, args...)
	cmd.WaitDelay = time.Second
	cmd.Dir = backend
	cmd.Env = append(environment,
		"TEMP="+scratch, "TMP="+scratch, "TMPDIR="+scratch)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	output, childOutput, err := os.Pipe()
	if err != nil {
		stdin.Close()
		return nil, err
	}

	cmd.Stdout, cmd.Stderr = childOutput, io.Discard
	if err := cmd.Start(); err != nil {
		stdin.Close()
		output.Close()
		childOutput.Close()
		return nil, fmt.Errorf("无法启动任务管理进程。%w", err)
	}
	childOutput.Close()
	started = true
	c := &Client{
		process: cmd, stdin: stdin, data: data, emit: emit, backend: backend, live: live,
		stopReads: make(chan struct{}), exited: make(chan struct{}),
		writes: make(chan []byte, maxPending), events: make(chan string, 64),
		pending: make(map[uint64]chan response),
	}
	go c.writeRequests()
	go c.readResponses(output)
	go c.dispatchEvents()
	go func() {
		waitErr := cmd.Wait()
		select {
		case <-c.stopReads:
		case <-time.After(500 * time.Millisecond):
			output.Close()
			<-c.stopReads
		}
		cleanScratch(data, scratch)
		lock.Close()
		if !c.closing.Load() {
			message := "Go 工作进程 已退出。"
			if waitErr != nil {
				message += " " + waitErr.Error()
			}
			c.publish(object{"type": "workflow_worker_status", "connected": false,
				"error": &bridgeError{"BRIDGE_CLOSED", message}})
		}
		close(c.exited)
	}()
	go func() {
		hello, err := c.request("ping", object{}, 12*time.Second)
		if err != nil || hello["pong"] != true || hello["protocol_version"] != float64(2) {
			c.publish(object{"type": "workflow_worker_status", "connected": false,
				"error": &bridgeError{"WORKER_UNAVAILABLE", "Go 工作进程 未完成协议 2 握手。"}})
			return
		}
		c.publish(object{"type": "workflow_worker_status", "connected": true, "error": nil})
	}()
	return c, nil
}

func existingDirectory(path string) (string, error) {
	absolute, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	resolved, err := filepath.EvalSymlinks(absolute)
	if err != nil {
		return "", err
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return "", err
	}
	if !info.IsDir() {
		return "", fmt.Errorf("%s 不是目录", path)
	}
	return resolved, nil
}

func localDirectory(parent, name string) (string, error) {
	path := filepath.Join(parent, name)
	if err := os.Mkdir(path, 0700); err != nil && !os.IsExist(err) {
		return "", err
	}
	resolved, err := existingDirectory(path)
	if err != nil {
		return "", err
	}
	if !strings.EqualFold(resolved, path) {
		return "", fmt.Errorf("演示目录指向了其他位置: %s", path)
	}
	return path, nil
}

func inside(root, path string) bool {
	rel, err := filepath.Rel(strings.ToLower(root), strings.ToLower(path))
	return err == nil && !filepath.IsAbs(rel) && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

func pathsOverlap(left, right string) bool {
	return inside(left, right) || inside(right, left)
}

func cleanScratch(data, scratch string) {
	resolved, err := existingDirectory(scratch)
	if err == nil && strings.EqualFold(resolved, scratch) && filepath.Dir(resolved) == data &&
		strings.HasPrefix(filepath.Base(resolved), "worker-tmp-") {
		_ = os.RemoveAll(resolved)
	}
}

func (c *Client) writeRequests() {
	for {
		select {
		case frame := <-c.writes:
			if _, err := c.stdin.Write(frame); err != nil {
				_ = c.stdin.Close()
				return
			}
		case <-c.stopReads:
			return
		}
	}
}

func (c *Client) readResponses(output *os.File) {
	defer output.Close()
	defer close(c.stopReads)
	defer c.stdin.Close()
	scan := bufio.NewScanner(output)
	scan.Buffer(make([]byte, 8192), maxFrameBytes)
	for scan.Scan() {
		var frame response
		if json.Unmarshal(scan.Bytes(), &frame) != nil {
			continue
		}
		if frame.ID == 0 {
			c.forwardEvent(frame)
			continue
		}
		c.mu.Lock()
		waiting := c.pending[frame.ID]
		c.mu.Unlock()
		if waiting != nil {
			select {
			case waiting <- frame:
			default:
			}
		}
	}
}

func (c *Client) forwardEvent(frame response) {
	p := frame.Payload
	switch frame.Event {
	case "web_check":
		go c.runWebCheck(p)
	case "mission_state_changed":
		if c.registerLiveDetail(asObject(p["detail"])) {
			c.publish(object{"type": frame.Event, "detail": p["detail"]})
		}
	case "speech_available":
		if c.live == nil {
			return
		}
		c.workspaceMu.Lock()
		_, known := c.live.missions[asString(p["mission_handle"])]
		bound := known && c.live.handle != "" && c.live.handle == p["workspace_handle"]
		c.workspaceMu.Unlock()
		if bound {
			hint := object{"type": "speech_available"}
			forwardKeys(p, hint, "workspace_handle", "mission_handle", "owner_generation", "cursor")
			c.publish(hint)
		}
	case "mission_event", "mission_events_batch":
		if !c.knowsMission(p["mission_handle"]) {
			return
		}
		events := p["events"]
		if frame.Event == "mission_event" {
			events = []any{p["event"]}
		}
		c.publish(object{"type": "mission_events_batch", "mission_handle": p["mission_handle"], "events": events})
	case "approval_requested":
		if c.knowsMission(asObject(p["approval"])["mission_handle"]) {
			c.publish(object{"type": frame.Event, "approval": p["approval"]})
		}
	}

}

func (c *Client) publish(event object) {
	if c.emit == nil {
		return
	}
	// Timeline entries can be reloaded from the DB if WebView is briefly busy.
	if (event["type"] == "mission_events_batch" || event["type"] == "speech_available") && len(c.events) >= cap(c.events)/2 {
		return
	}
	if encoded, err := json.Marshal(event); err == nil {
		select {
		case c.events <- string(encoded):
		default:
		}
	}
}

func (c *Client) dispatchEvents() {
	for {
		select {
		case event := <-c.events:
			c.emit(event)
		case <-c.exited:
			for {
				select {
				case event := <-c.events:
					c.emit(event)
				default:
					return
				}
			}
		}
	}
}

func (c *Client) request(method string, params object, timeout time.Duration) (object, error) {
	if c.closing.Load() && method != "control_shutdown" {
		return nil, &bridgeError{"BRIDGE_CLOSED", "Go 工作进程 正在关闭。"}
	}
	id := c.nextID.Add(1)
	line, err := json.Marshal(object{"id": id, "method": method, "params": params})
	if err != nil {
		return nil, err
	}
	if len(line)+1 > maxFrameBytes {
		return nil, &bridgeError{"FRAME_TOO_LARGE", "请求超过 1 MiB。"}
	}
	waiting := make(chan response, 1)
	c.mu.Lock()
	if len(c.pending) >= maxPending && method != "control_shutdown" {
		c.mu.Unlock()
		return nil, &bridgeError{"QUEUE_FULL", "Go 工作进程 请求队列已满。"}
	}
	c.pending[id] = waiting
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
	}()

	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	timedOut := &bridgeError{"WORKER_TIMEOUT", "Go 工作进程 响应超时。"}
	closed := &bridgeError{"BRIDGE_CLOSED", "Go 工作进程 已退出。"}
	select {
	case c.writes <- append(line, '\n'):
	case <-ctx.Done():
		return nil, timedOut
	case <-c.stopReads:
		return nil, closed
	}
	var frame response
	select {
	case frame = <-waiting:
	case <-ctx.Done():
		return nil, timedOut
	case <-c.stopReads:
		select {
		case frame = <-waiting:
			if !frame.OK && frame.Error == nil {
				return nil, closed
			}
		default:
			return nil, closed
		}
	}
	if frame.OK {
		return frame.Result, nil
	}
	if frame.Error != nil {
		return nil, frame.Error
	}
	return nil, &bridgeError{"WORKER_ERROR", "Go 工作进程 返回了无效的错误响应。"}
}

// Close asks the supervisor to clean up the whole Windows Job before closing the session.
func (c *Client) Close() {
	c.closeOnce.Do(func() {
		c.closing.Store(true)
		_, _ = c.request("control_shutdown", object{"reason": "app_quit"}, 1500*time.Millisecond)
		go c.stdin.Close()
		select {
		case <-c.exited:
		// The supervisor has 2s for graceful shutdown, 5s to verify the job
		// is empty and 4.5s for the final ownership-checked database write.
		case <-time.After(13 * time.Second):
			// The supervisor holds the kill-on-close Job handle.
			_ = c.process.Process.Kill()
			<-c.exited
		}
	})
}
