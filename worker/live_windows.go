package worker

import (
	"crypto/rand"
	"encoding/hex"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

const liveModel = "openkodo/deepseek-v4.1-flash-1214"
const liveProvider = "deepseek_harness"

var previewTokenPattern = regexp.MustCompile(`^[0-9a-f]{48}$`)

type liveSession struct {
	// RPC calls hold a read lock so a request cannot cross a workspace switch.
	binding        sync.RWMutex
	handle         string
	missions       map[string]struct{}
	modelReady     bool
	modelsDisabled bool
	check          func(object) (object, error)
	confirm        func(action, summary string) bool
}

// NewLive starts the real worker. The host must supply the isolated 1214 backend.
func NewLive(backendDir, dataDir string, emit func(string), check func(map[string]any) (map[string]any, error), confirm func(action, summary string) bool) (*Client, error) {
	return startWorker(backendDir, dataDir, emit, &liveSession{
		check: check, confirm: confirm, modelsDisabled: os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0",
	})
}

// BindWorkspace accepts a path selected by the trusted host, never by the renderer.
func (c *Client) BindWorkspace(path string, create bool) (any, error) {
	if c.live == nil {
		return c.Call("selectWorkspaceDialog", object{"args": []any{"open"}})
	}
	decline := func(err error) (any, error) {
		return object{"cancelled": false, "error": fail(err)["error"]}, nil
	}
	if !filepath.IsAbs(path) {
		return decline(invalid("请选择项目文件夹的绝对路径。"))
	}
	root, err := existingDirectory(path)
	if err != nil {
		return decline(err)
	}
	if pathsOverlap(root, c.data) || pathsOverlap(root, c.backend) {
		return decline(invalid("请选择与应用后端及数据目录独立的项目文件夹。"))
	}
	c.live.binding.Lock()
	defer c.live.binding.Unlock()
	if !create && c.workspace != nil && strings.EqualFold(root, c.repo) {
		return object{"cancelled": false, "workspace": c.workspace}, nil
	}
	var entropy [16]byte
	if _, err := rand.Read(entropy[:]); err != nil {
		return decline(err)
	}
	handle := "w_" + hex.EncodeToString(entropy[:])
	// A failed bind can leave Go halfway through switching its store. Clear
	// the old handle before sending the request so neither workspace is usable.
	c.workspaceMu.Lock()
	c.workspace, c.repo, c.live.handle = nil, "", ""
	c.live.missions, c.live.modelReady = nil, false
	c.workspaceMu.Unlock()
	info, err := c.request("bind_workspace", object{
		"repo_path": root, "create_project": create, "workspace_handle": handle, "defer_discovery": true,
	}, requestLimit)
	if err != nil {
		return decline(err)
	}
	if !strings.EqualFold(asString(info["repo_root"]), root) {
		return decline(&bridgeError{"WORKSPACE_MISMATCH", "工作区与选择的文件夹不一致。"})
	}
	info["workspace_handle"] = handle
	filterLiveDiscovery(info)
	c.workspaceMu.Lock()
	c.workspace, c.repo, c.live.handle = info, root, handle
	c.live.missions = make(map[string]struct{})
	c.live.modelReady = liveModelAvailable(info)
	c.workspaceMu.Unlock()
	return object{"cancelled": false, "workspace": info}, nil
}

func liveUnavailable(message string) *bridgeError {
	return &bridgeError{"LIVE_ACTION_UNAVAILABLE", message}
}

func (c *Client) discoverLive(handle any, background bool) (object, error) {
	if c.live.modelsDisabled {
		return nil, &bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"}
	}
	preview := handle == nil && background
	payload := object{"preview": preview, "background": background}
	if !preview {
		if err := c.requireWorkspace(handle); err != nil {
			return nil, err
		}
		payload["repo_path"] = c.repo
	}
	discovery, err := c.request("discover_models", payload, requestLimit)
	if err != nil {
		return nil, err
	}
	filterLiveDiscovery(discovery)
	if !preview {
		c.workspaceMu.Lock()
		c.live.modelReady = liveModelAvailable(discovery)
		c.workspaceMu.Unlock()
	}
	return discovery, nil
}

func (c *Client) requireLiveModel() error {
	if c.live.modelsDisabled {
		return &bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"}
	}
	c.workspaceMu.Lock()
	ready := c.live.modelReady
	c.workspaceMu.Unlock()
	if ready {
		return nil
	}
	discovery, err := c.discoverLive(c.live.handle, false)
	if err != nil {
		return err
	}
	if !liveModelAvailable(discovery) {
		return &bridgeError{"LIVE_MODEL_UNAVAILABLE", "当前没有可用模型，请检查模型配置后重新扫描。"}
	}
	return nil
}

func (s *liveSession) registerMission(summary object) bool {
	id := asString(summary["mission_handle"])
	if s.handle == "" || summary["workspace_handle"] != s.handle || summary["mission_id"] != id || !missionIDPattern.MatchString(id) {
		return false
	}
	s.missions[id] = struct{}{}
	return true
}

func (c *Client) registerLiveDetail(detail object) bool {
	c.workspaceMu.Lock()
	defer c.workspaceMu.Unlock()
	return c.registerLiveDetailLocked(detail)
}

func (c *Client) registerLiveDetailLocked(detail object) bool {
	if !strings.EqualFold(asString(asObject(detail["mission"])["repo_root"]), c.repo) {
		return false
	}
	return c.live.registerMission(asObject(detail["summary"]))
}

func (s *liveSession) acceptEvent(c *Client, frame response) bool {
	if frame.Event == "web_check" {
		go c.runWebCheck(frame.Payload)
		return false
	}
	c.workspaceMu.Lock()
	defer c.workspaceMu.Unlock()
	switch frame.Event {
	case "mission_state_changed":
		return c.registerLiveDetailLocked(asObject(frame.Payload["detail"]))
	case "mission_event", "mission_events_batch":
		_, known := s.missions[asString(frame.Payload["mission_handle"])]
		return known
	case "approval_requested":
		_, known := s.missions[asString(asObject(frame.Payload["approval"])["mission_handle"])]
		return known
	}
	return false
}

func (c *Client) runWebCheck(payload object) {
	request := asString(payload["request"])
	if request == "" || c.closing.Load() {
		return
	}
	result := object{"request": request, "status": "unknown", "errors": []string{"网页验收未能完成。"}}
	if c.live.check != nil {
		out, err := c.live.check(payload)
		if err == nil && out != nil {
			result = object{"request": request}
			forwardKeys(out, result, "status", "errors", "verified", "unverified", "interactions", "steps", "image", "beforeImage")
		}
	}
	_, err := c.request("web_check_result", result, 4*time.Second)
	if typed, ok := err.(*bridgeError); ok && typed.Code == "FRAME_TOO_LARGE" {
		_, _ = c.request("web_check_result", object{"request": request, "status": "unknown", "errors": []string{"验收截图超过传输大小限制。"}}, 4*time.Second)
	}
}

// CloseWebPreview releases the Go server for a preview opened by the host.
func (c *Client) CloseWebPreview(token string) error {
	if c.live == nil || !previewTokenPattern.MatchString(token) {
		return invalid("网页预览凭据无效。")
	}
	_, err := c.request("close_web_preview", object{"token": token}, 4*time.Second)
	return err
}

func (c *Client) callLiveAction(method string, args []any) object {
	arg := argAt(args, 0)
	switch method {
	case "legacyHistory":
		return c.legacyHistory(arg)
	case "openWorkspace":
		if err := c.requireWorkspace(arg); err != nil {
			return fail(err)
		}
		path, err := existingDirectory(c.repo)
		if err != nil || !strings.EqualFold(path, c.repo) {
			return fail(&bridgeError{"OPEN_WORKSPACE_FAILED", "工作目录已移动，请重新选择。"})
		}
		return object{"ok": true, "path": path}
	case "webResult":
		return c.webResult(arg, argAt(args, 1), asString(argAt(args, 2)), argAt(args, 3))
	case "configureWorkflowGates":
		return c.configureWorkflowGates(args)
	case "getProjectBill", "advanceQueue", "projectNotes", "getVersionFileChanges", "submitWish", "previewIteration":
		return c.iterationAction(method, args)
	case "confirmWorkflowCandidateMerge", "rebaseWorkflowCandidate", "resolveWorkflowConflict", "runWorkflowCandidateReview", "runWorkflowCandidateGates":
		return c.mergeAction(method, args)
	case "recoverMission", "recoverWorkflowWriteNode", "resumeWorkflowQuotaNode", "getProjectPolicy", "signProjectPolicy", "revokeProjectPolicy", "authorizeWorkflowCandidateProtectedPaths":
		return c.recoveryAction(method, args)
	default:
		return fail(liveUnavailable("这个操作尚未接入当前版本。"))
	}
}

func (c *Client) webResult(handle, candidateID any, action string, expectedHead any) object {
	unavailable := &bridgeError{"WEB_PREVIEW_UNAVAILABLE", "无法打开该版本，请刷新任务后重试。"}
	if asString(candidateID) == "" {
		return fail(unavailable)
	}
	payload, err := c.missionParams(handle)
	if err != nil {
		return fail(err)
	}
	detail, err := c.request("get_mission_detail", payload, requestLimit)
	if err != nil {
		return fail(err)
	}
	candidates, _ := asObject(detail["workflow_run"])["candidates"].([]any)
	for _, item := range candidates {
		candidate := asObject(item)
		if candidate["candidate_id"] != candidateID || candidate["mission_id"] != payload["mission_id"] {
			continue
		}
		head := asString(candidate["candidate_head_sha"])
		if head == "" || (expectedHead != nil && asString(expectedHead) != head) {
			return fail(&bridgeError{"STALE_VERSION", "版本已更新，请重新选择。"})
		}
		if action == "folder" {
			root := filepath.Join(filepath.Dir(asString(c.workspace["db_path"])), "worktrees")
			path := asString(candidate["worktree_path"])
			if candidate["status"] == "merged" {
				root, path = c.repo, c.repo
			}
			resolved, err := existingDirectory(path)
			if err != nil || !filepath.IsAbs(path) || !inside(root, resolved) {
				return fail(unavailable)
			}
			return object{"ok": true, "path": resolved}
		}
		if asObject(candidate["web"]) == nil {
			return fail(unavailable)
		}
		payload["candidate_id"], payload["candidate_head_sha"] = candidateID, head
		switch action {
		case "image", "beforeImage":
			payload["before"] = action == "beforeImage"
			result, err := c.request("web_screenshot", payload, requestLimit)
			if err != nil {
				return fail(err)
			}
			return object{"ok": true, "image": result["image"]}
		case "open":
			result, err := c.request("open_web_preview", payload, requestLimit)
			if err != nil {
				return fail(err)
			}
			accessURL, token := asString(result["url"]), asString(result["token"])
			parsed, parseErr := url.Parse(accessURL)
			if parseErr != nil || parsed.Scheme != "http" || parsed.Hostname() != "127.0.0.1" || parsed.Port() == "" ||
				parsed.User != nil || !previewTokenPattern.MatchString(token) {
				_ = c.CloseWebPreview(token)
				return fail(unavailable)
			}
			return object{"ok": true, "preview": object{"url": accessURL, "token": token}}
		}
	}
	return fail(unavailable)
}
