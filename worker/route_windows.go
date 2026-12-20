package worker

import (
	"os"
	"sort"
	"strings"
)

func extraProvidersEnabled() bool {
	return os.Getenv("NICE_MYGO_PROVIDERS") == "all"
}

func enabledLiveProvider(provider string) bool {
	if provider == liveProvider {
		return true
	}
	if !extraProvidersEnabled() {
		return false
	}
	switch provider {
	case "antigravity", "codex", "opencode", "claude_code":
		return true
	default:
		return false
	}
}

func isLiveModel(model object) bool {
	provider, native := asString(model["provider"]), asString(model["native_model"])
	return enabledLiveProvider(provider) && strings.TrimSpace(native) != "" && (provider != liveProvider || native == liveModel)
}

func filterLiveDiscovery(discovery object) {
	for _, field := range []string{"models_catalog", "providers_status"} {
		entries, _ := discovery[field].([]any)
		allowed := make([]any, 0, len(entries))
		for _, item := range entries {
			model := asObject(item)
			if field == "models_catalog" && isLiveModel(model) ||
				field == "providers_status" && enabledLiveProvider(asString(model["provider"])) {
				allowed = append(allowed, model)
			}
		}
		sort.SliceStable(allowed, func(left, right int) bool {
			return asObject(allowed[left])["provider"] == liveProvider && asObject(allowed[right])["provider"] != liveProvider
		})
		discovery[field] = allowed
	}
}

func liveModelAvailable(discovery object) bool {
	entries, _ := discovery["models_catalog"].([]any)
	for _, item := range entries {
		model := asObject(item)
		if isLiveModel(model) && model["available"] == true {
			return true
		}
	}
	return false
}

func validateLiveGraph(graph object, allowWrite bool) error {
	nodes, _ := graph["nodes"].([]any)
	if len(nodes) == 0 {
		return invalid("工作流缺少可运行的节点。")
	}
	for _, item := range nodes {
		node := asObject(item)
		if !isLiveModel(asObject(node["model"])) {
			return &bridgeError{"LIVE_MODEL_REQUIRED", "请为每个节点选择已启用的模型。DeepSeek Harness 固定使用 OpenKodo 1214。"}
		}
		if !allowWrite && node["kind"] == "execute" && node["execution_mode"] == "modify_code" {
			return invalid("只读流程不能包含写入节点。")
		}
	}
	return nil
}

// Preserve explicit candidate-only delivery and require manual selection for any merge.
func setLiveDelivery(graph object) {
	if graph == nil || graph["delivery_mode"] == "competition" || graph["delivery_mode"] == "candidate" {
		return
	}
	graph["delivery_mode"] = "candidate"
	nodes, _ := graph["nodes"].([]any)
	var writing, finalReview bool
	for _, raw := range nodes {
		n := asObject(raw)
		writing = writing || n["kind"] == "execute" && n["execution_mode"] == "modify_code"
		finalReview = finalReview || n["kind"] == "review" && n["review_target"] == "candidate_diff"
	}
	if writing && finalReview {
		graph["delivery_mode"] = "confirm"
	}
}

func (c *Client) confirmLiveCompetition(graph object, explicitWorkflow bool) error {
	if graph["delivery_mode"] != "competition" {
		return nil
	}
	if !extraProvidersEnabled() {
		return &bridgeError{"COMPETITION_REQUIRES_PROVIDERS", "双方案需要启用独立审阅供应商。"}
	}
	if !explicitWorkflow {
		return &bridgeError{"COMPETITION_PREVIEW_REQUIRED", "请先查看双方案，再确认创建任务。"}
	}
	if c.live.confirm == nil || !c.live.confirm("launch_competition", "创建两个独立候选工作树，分别实现与审阅。完成后请手动选择合并方案。") {
		return &bridgeError{"APPROVAL_CANCELLED", "已取消启动双方案。"}
	}
	return nil
}
