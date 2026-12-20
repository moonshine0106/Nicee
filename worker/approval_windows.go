package worker

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
)

var liveApprovalID = regexp.MustCompile(`^apr_[a-z0-9]{12}$`)
var liveApprovalSHA = regexp.MustCompile(`^[A-Fa-f0-9]{64}$`)
var liveNativeApprovalPending atomic.Bool

func (c *Client) resolveLiveApproval(req object) object {
	failApproval := func(err error) object {
		out := fail(err)
		out["approved"] = false
		return out
	}
	decision := asString(req["decision"])
	hash := asString(req["operation_summary_sha256"])
	if (decision != "approve" && decision != "deny") ||
		!missionIDPattern.MatchString(asString(req["mission_id"])) ||
		!liveApprovalID.MatchString(asString(req["approval_handle"])) || !liveApprovalSHA.MatchString(hash) ||
		recoveryInteger(req["owner_generation"]) == 0 {
		return failApproval(invalid("审批请求缺少有效的任务标识、摘要或归属代次。"))
	}
	payload, pending, err := c.readLivePendingApproval(req)
	if err != nil {
		return failApproval(err)
	}
	approved := decision == "approve"
	if approved {
		if c.live.modelsDisabled {
			return failApproval(&bridgeError{"LIVE_MODELS_DISABLED", "真实模型调用已关闭。"})
		}
		switch pending["operation_kind"] {
		case "command_execution", "file_change", "permissions", "user_input", "model_escalation", "other":
		default:
			return failApproval(&bridgeError{"APPROVAL_KIND_UNAVAILABLE", "请通过候选合并入口核对这项操作。"})
		}
		if c.live.confirm == nil {
			return failApproval(&bridgeError{"NATIVE_CONFIRMATION_REQUIRED", "当前会话无法显示原生审批确认。"})
		}
		if !liveNativeApprovalPending.CompareAndSwap(false, true) {
			return failApproval(&bridgeError{"NATIVE_CONFIRMATION_PENDING", "请先完成已经显示的审批确认。"})
		}
		defer liveNativeApprovalPending.Store(false)
		summary := liveApprovalSummary(c.repo, pending)
		if len(summary) > 12_000 {
			return failApproval(invalid("审批详情超出原生确认窗口可以安全展示的大小。"))
		}
		if !c.live.confirm("resolveApproval", summary) {
			return object{"ok": true, "approved": false, "cancelled": true}
		}
		var reverified object
		payload, reverified, err = c.readLivePendingApproval(req)
		if err != nil {
			return failApproval(err)
		}
		if liveApprovalSummary(c.repo, reverified) != summary {
			return failApproval(&bridgeError{"APPROVAL_CHANGED", "审批内容已变化，请刷新任务。"})
		}
	}
	payload["decision"] = decision
	payload["human_confirmed_native_dialog"] = approved
	out, err := c.request("resolve_approval", payload, requestLimit)
	if err != nil {
		return failApproval(err)
	}
	if out["resolved"] != true || out["approval_id"] != payload["approval_id"] || out["approved"] != approved {
		return failApproval(&bridgeError{"APPROVAL_NOT_ACKNOWLEDGED", "审批结果未得到确认，请刷新后查看。"})
	}
	// The broker can acknowledge a submitted answer before it commits the old
	// prompt, or publish a newer prompt while responding. Do not return that snapshot.
	return object{"ok": true, "approved": approved, "approval_id": out["approval_id"]}
}

func (c *Client) readLivePendingApproval(req object) (object, object, error) {
	payload, detail, err := c.currentRecoveryMission(req)
	if err != nil {
		return nil, nil, err
	}
	pending := asObject(detail["pending_approval"])
	handle := asString(req["approval_handle"])
	if pending["approval_id"] != handle || pending["approval_handle"] != handle ||
		pending["mission_id"] != payload["mission_id"] || pending["mission_handle"] != req["mission_handle"] {
		return nil, nil, &bridgeError{"APPROVAL_NOT_ACTIVE", "该审批已结束、过期或被新的审批替代。"}
	}
	if pending["owner_generation"] != payload["owner_generation"] {
		return nil, nil, &bridgeError{"STALE_GENERATION", "任务的归属代次已变化，请刷新后重试。"}
	}
	hash := asString(pending["operation_summary_sha256"])
	if !liveApprovalSHA.MatchString(hash) || !strings.EqualFold(hash, asString(req["operation_summary_sha256"])) {
		return nil, nil, &bridgeError{"HASH_MISMATCH", "审批摘要已变化，请刷新后重试。"}
	}
	payload["approval_id"], payload["operation_summary_sha256"] = handle, hash
	return payload, pending, nil
}

func liveApprovalSummary(repo string, pending object) string {
	lines := []string{
		"项目 " + strconv.Quote(repo),
		fmt.Sprintf("任务 %s，归属代次 %v", strconv.Quote(asString(pending["mission_id"])), pending["owner_generation"]),
	}
	for _, field := range []struct{ key, label string }{
		{"node_id", "节点"}, {"node_title", "节点名称"}, {"stage_id", "阶段"},
		{"provider", "供应商"}, {"native_model", "模型"},
		{"operation_kind", "操作"}, {"risk_level", "风险"},
		{"operation_summary", "摘要"}, {"operation_summary_sha256", "摘要 SHA-256"},
		{"command_preview", "命令"}, {"cwd", "工作目录"},
	} {
		if value := asString(pending[field.key]); value != "" {
			lines = append(lines, field.label+" "+strconv.Quote(value))
		}
	}
	for _, field := range []struct{ key, label string }{{"target_paths", "路径"}, {"granted_scope", "权限范围"}} {
		values, _ := pending[field.key].([]any)
		for _, item := range values {
			if value := asString(item); value != "" {
				lines = append(lines, field.label+" "+strconv.Quote(value))
			}
		}
	}
	return strings.Join(lines, "\n")
}
