package worker

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"nice.studio/mygo/internal/modelpolicy"
)

const builtInID = "default-three-model-loop"
const presetFileLimit = 2 << 20
const maxSavedPresets = 40

func builtInPreset() object {
	stages := object{}
	for _, stage := range []string{"plan", "plan_review", "implement", "code_review"} {
		stages[stage] = object{"provider": liveProvider, "native_model": liveModel, "reasoning_level": "medium"}
	}
	return object{
		"preset_id":        builtInID,
		"name":             "默认四阶段协作（OpenKodo 1214）",
		"stage_models":     stages,
		"workflow_version": 1,
		"created_at":       "2026-12-04T00:00:00Z",
		"updated_at":       "2026-12-04T00:00:00Z",
	}
}

func (c *Client) listPresets() ([]object, error) {
	c.presetMu.Lock()
	defer c.presetMu.Unlock()
	return loadPresets(c.data)
}

// ListLivePresets reads the 1214 preset without starting the supervisor.
func ListLivePresets(dataDir string) (any, error) {
	path, err := filepath.Abs(dataDir)
	if err != nil {
		return nil, err
	}
	return loadPresets(path)
}

func loadPresets(dataDir string) ([]object, error) {
	presets, err := readPresets(filepath.Join(dataDir, "mission-presets.json"))
	return append([]object{builtInPreset()}, presets...), err
}

func (c *Client) presetPath() string {
	return filepath.Join(c.data, "mission-presets.json")
}

func readPresets(path string) ([]object, error) {
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil || !strings.EqualFold(path, resolved) || !info.Mode().IsRegular() || info.Size() > presetFileLimit {
		return nil, errors.New("演示预设文件的路径或大小无效")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, presetFileLimit+1))
	if err != nil {
		return nil, err
	}
	var records struct {
		Presets []object `json:"presets"`
	}
	if len(data) > presetFileLimit || json.Unmarshal(data, &records) != nil || records.Presets == nil {
		return nil, errors.New("演示预设文件无法读取")
	}
	return records.Presets, nil
}

func (c *Client) changePreset(method string, arg any) object {
	c.presetMu.Lock()
	defer c.presetMu.Unlock()
	presets, err := readPresets(c.presetPath())
	if err != nil {
		return fail(err)
	}
	if presets == nil {
		presets = []object{}
	}
	if method == "deletePreset" {
		id := asString(arg)
		if !shortIDPattern.MatchString(id) || id == builtInID {
			return fail(invalid("只能删除自己保存的演示预设。"))
		}
		for i, preset := range presets {
			if preset["preset_id"] == id {
				if err := c.writePresets(append(presets[:i], presets[i+1:]...)); err != nil {
					return fail(err)
				}
				return object{"ok": true}
			}
		}
		return fail(invalid("找不到要删除的演示预设。"))
	}
	req := asObject(arg)
	name := strings.TrimSpace(asString(req["name"]))
	id := asString(req["preset_id"])
	if id == builtInID {
		// The renderer can use the built-in selection as the starting point for a copy.
		id = ""
	}
	if (id != "" && !shortIDPattern.MatchString(id)) || name == "" || utf8.RuneCountInString(name) > 100 {
		return fail(invalid("演示预设请输入 1 到 100 个字符的名称。"))
	}
	stages := asObject(req["stage_models"])
	for _, stage := range []string{"plan", "plan_review", "implement", "code_review"} {
		model := asObject(stages[stage])
		if !modelpolicy.WorkflowID(asString(model["native_model"])) || asString(model["provider"]) == "" ||
			asString(model["reasoning_level"]) == "" {
			return fail(invalid("请检查预设中四个阶段的模型 ID、供应商和推理级别。"))
		}
	}
	now := time.Now().UTC()
	if id == "" {
		id = "demo-" + strconv.FormatInt(now.UnixNano(), 36)
	}
	timestamp := now.Format(time.RFC3339)
	updated := object{
		"preset_id": id, "name": name, "stage_models": stages, "workflow_version": 1,
		"updated_at": timestamp, "created_at": timestamp,
	}
	// A saved graph can use a currently offline provider. Check the persisted ID format here.
	if req["workflow"] != nil {
		graph := asObject(req["workflow"])
		nodes, ok := graph["nodes"].([]any)
		if !ok {
			return fail(invalid("工作流节点列表无效。"))
		}
		for _, raw := range nodes {
			model := asObject(asObject(raw)["model"])
			if !modelpolicy.WorkflowID(asString(model["native_model"])) {
				return fail(invalid("工作流节点的模型 ID 无效。"))
			}
		}
		updated["workflow"], updated["workflow_version"] = graph, 2
	}
	i := 0
	for ; i < len(presets); i++ {
		if presets[i]["preset_id"] == id {
			updated["created_at"] = presets[i]["created_at"]
			presets[i] = updated
			break
		}
	}
	if i == len(presets) {
		if len(presets) >= maxSavedPresets {
			return fail(invalid("最多保存 40 个演示预设。"))
		}
		presets = append(presets, updated)
	}
	if err := c.writePresets(presets); err != nil {
		return fail(err)
	}
	return object{"ok": true, "preset": updated}
}

func (c *Client) writePresets(presets []object) error {
	data, err := json.MarshalIndent(object{"presets": presets}, "", "  ")
	if err != nil {
		return err
	}
	if len(data) > presetFileLimit {
		return fmt.Errorf("演示预设文件超过 2 MiB")
	}
	tmp, err := os.CreateTemp(c.data, "presets-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, writeErr := tmp.Write(data)
	closeErr := tmp.Close()
	if err := errors.Join(writeErr, closeErr); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), c.presetPath())
}
