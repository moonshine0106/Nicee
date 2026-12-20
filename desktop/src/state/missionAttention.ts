import type { MissionDetailDto, MissionSummaryDto, WorkflowNodeRunDto } from "../shared/types";
import type { MissionStudioState } from "./missionState";

// Navigation only: none of these targets represents approval or a runnable action.
export type AttentionTarget = { kind: "mission" | "approval" } | { kind: "node"; id: string } | { kind: "candidate"; id: string; reconcile?: true };
type Explanation = { category: string; label: string; why: string; decision: string; next: string };
export type AttentionItem = Explanation & {
  key: string;
  scope: "summary" | "detail";
  workspace: string;
  handle: string;
  missionId: string;
  generation: number;
  goal: string;
  target: AttentionTarget;
};
type InboxState = Pick<MissionStudioState, "workspace" | "missions" | "selectedMissionHandle" | "activeMissionDetail">;

const explain = (category: string, label: string, why: string, decision: string, next: string): Explanation =>
  ({ category, label, why, decision, next });

const toolApproval = explain("approval", "工具待授权", "工具操作正在等待你的许可。", "核对操作范围，然后明确批准或拒绝。", "在原授权窗口作出选择后，工具才会收到结果。");
const sync = explain("sync", "工作区待同步", "合并已落到目标分支，但工作区尚未安全同步。", "先检查并保留本地改动，再到候选面板对账。", "对账会重新检查工作区；不会替你覆盖未提交改动。");
const protectedPath = explain("protected", "受保护路径待授权", "候选改动触及受保护路径。", "核对改动范围，决定是否在原生弹窗授权。", "授权后才可能继续校验，尚不会合并。");
const review = explain("review", "审阅待裁定", "审阅未通过或需要人工判断。", "核对审阅意见，再选用节点提供的处理方式。", "继续、返工或中止的结果取决于你在节点中作出的选择。");
const quota = explain("quota", "配额或预算暂停", "当前调用未满足配额或预算条件。", "检查额度，决定是否重新核验。", "核验通过后才能继续调度节点。");
const conflict = explain("conflict", "候选冲突", "并行改动无法自动整合。", "检查保留的候选，决定选择哪份或中止。", "按你的选择处理冲突；打开详情不会修改分支。");
const unknownWrite = explain("interrupted", "写入结果待核对", "写入中断，任务无法确认实际结果。", "核对隔离工作树，再选择节点列出的恢复方式。", "只有明确选择后才会恢复或中止该节点。");
const pause = explain("pause", "任务暂停", "任务已暂停，等待人工处理。", "检查暂停原因，再决定是否恢复。", "打开任务只查看现状，不会自动重试。");

export function isL2ReviewBlock(reason: string | null | undefined): boolean {
  return reason === "GATES_NOT_CONFIGURED" || reason === "L2_GATE_EVIDENCE_INVALID";
}

export function isL2GatePauseNode(node: WorkflowNodeRunDto | null | undefined): boolean {
  if (!node) return false;
  const code = node.error_code ?? "";
  return (
    code === "QUALITY_GATE_INFRA_FAILURE" ||
    code === "QUALITY_GATE_CODE_FAILURE" ||
    code === "QUALITY_GATE_FAILED" ||
    code === "L2_SELF_HEAL_EXHAUSTED" ||
    code === "AUTO_GATE_ENV_UNSUPPORTED" ||
    code === "AUTO_GATE_NO_TESTS_FOUND" ||
    Boolean(node.output_json?.l2_failure_category)
  );
}

function pauseExplanation(reason: string | null): Explanation {
  if (isL2ReviewBlock(reason)) {
    return explain("gates", "候选尚未通过质量门禁", "缺少本次候选的有效门禁结果。", "在候选面板配置并运行门禁，通过后若仍暂停，再返回核验节点。", "重新核验会启动正式审阅，不代表任务已经完成。");
  }
  switch (reason) {
    case "REVIEW_REASON_CONFLICT":
      return explain("review", "打回依据不足", "审阅要求修改，但没有给出完整阻断证据。", "核对审阅意见和当前版本。", "已停止自动修改。");
    case "REVIEW_UNVERIFIED":
      return explain("review", "有要求尚未验证", "关键条件缺少证据。", "查看未验证项并补充检查。", "当前版本已保留。");
    case "REVIEW_TIMEOUT":
      return explain("review", "审阅超时", "自动重试后仍超时，代码和测试结果已保留。", "继续审阅，或在「候选与合并」换个模型。", "只重新运行审阅。");
    case "AUTO_GATE_ENV_UNSUPPORTED":
      return explain("gate-environment", "环境不支持自动验证", "候选已保留，但本机缺少测试所需运行环境或依赖，未标记为可交付。", "检查缺失环境后重试，或在候选面板手动指定验证命令。", "验证通过前不会合并。");
    case "AUTO_GATE_NO_TESTS_FOUND":
      return explain("gates", "未检测到自动化测试", "候选已保留，但未发现可自动运行的测试文件，未标记为可交付。", "在候选面板补充验证命令，或补充测试后重新运行。", "验证通过前不会合并。");
    case "QUALITY_GATE_INFRA_FAILURE":
      return explain("gate-environment", "门禁环境未就绪", "候选已保留，门禁环境需要处理。", "检查失败原因，在同一候选上重跑门禁。", "不会重新规划或实现。");
    case "QUALITY_GATE_CODE_FAILURE":
      return explain("gate-tests", "测试未通过", "候选未通过测试。", "查看失败摘要。", "未通过的候选不会合并。");
    case "MERGE_LANDED_NEEDS_SYNC": return sync;
    case "AUTO_MERGE_NEEDS_HUMAN":
      return explain("merge", "待人工确认合并", "测试与审阅已通过，但当前候选需由你手动确认合并（如触及受保护路径、同源审阅或工作区存在未提交改动）。", "在「候选与合并」检查变更并点击「确认合并」。", "已生成的候选代码完整保留，不会丢失。");
    case "PROVIDER_QUOTA_EXHAUSTED": return quota;
    case "PROTECTED_PATH_APPROVAL_REQUIRED": return protectedPath;
    case "CANDIDATE_MERGE_CONFLICT": return conflict;
    case "WRITE_NODE_OUTCOME_UNKNOWN": return unknownWrite;
    case "CHECKPOINT_AWAITING_HUMAN":
    case "PLAN_CHECKPOINT_AWAITING_HUMAN":
      return explain("checkpoint", "检查点待确认", "工作流停在人工检查点。", "检查节点输出，决定是否放行。", "确认后调度下游节点，末端节点则完成确认。");
    case "FORMAL_REVIEW_REQUIRED":
      return explain("formal-review", "候选待正式审阅", "候选还缺少完整差异的正式审阅。", "查看候选及可选审阅者，决定是否发起审阅。", "审阅结果仍需通过合并条件检查。");
    case "INDEPENDENT_REVIEWER_UNAVAILABLE":
      return explain("reviewer", "独立审阅受阻", "当前审阅者不满足独立性要求。", "查看候选的合格审阅者；没有可用人选时保留候选。", "取得符合条件的审阅结果后才可能合并。");
    case "TARGET_BRANCH_MOVED_REQUIRES_REBASE":
      return explain("rebase", "合并基线已变化", "目标分支已移动，原审阅基线不再适用。", "检查候选，决定是否显式 Rebase。", "更新后的候选仍需重新校验。");
    default:
      if (reason === "REVIEW_NEEDS_HUMAN" || reason?.startsWith("REVIEW_REWORK_")) return review;
      return reason ? { ...pause, why: `任务报告的暂停原因：${reason}` } : pause;
  }
}

export function matchingAttentionDetail(state: InboxState, summary: MissionSummaryDto): MissionDetailDto | null {
  const detail = state.activeMissionDetail;
  return detail && state.workspace?.workspace_handle === summary.workspace_handle &&
    state.selectedMissionHandle === summary.mission_handle &&
    detail.summary.workspace_handle === summary.workspace_handle &&
    detail.summary.mission_handle === summary.mission_handle && detail.summary.mission_id === summary.mission_id &&
    detail.summary.owner_generation === summary.owner_generation ? detail : null;
}

// The list carries high-level pauses/approvals. Receipts and node decisions exist only in
// the currently selected detail. Never fan out detail RPCs or infer a block from a dirty workspace alone.
export function collectMissionAttention(state: InboxState): AttentionItem[] {
  const items: AttentionItem[] = [];
  const workspace = state.workspace?.workspace_handle;
  if (!workspace) return items;
  for (const m of state.missions) {
    if (m.workspace_handle !== workspace || m.workflow_is_dag === false) continue;
    const d = matchingAttentionDetail(state, m);
    const run = d?.workflow_run?.mission_id === m.mission_id ? d.workflow_run : null;
    const start = items.length;
    const add = (id: string, target: AttentionTarget, info: Explanation, context = "") => items.push({
      ...info, label: context ? `${info.label} · ${context}` : info.label, key: JSON.stringify([m.mission_handle, id]),
      scope: d ? "detail" as const : "summary" as const, workspace, handle: m.mission_handle,
      missionId: m.mission_id, generation: m.owner_generation, goal: m.goal, target,
    });
    const terminal = ["completed", "cancelled", "failed"].includes(m.status);
    const apr = d?.pending_approval;
    const hasApproval = !terminal && apr && apr.mission_id === m.mission_id &&
      apr.mission_handle === m.mission_handle && apr.owner_generation === m.owner_generation;
    if (hasApproval) {
      add(`approval:${apr.approval_handle}`, { kind: "approval" },
        { ...toolApproval, why: apr.operation_summary || toolApproval.why }, apr.node_title ?? "");
    } else if (!terminal && m.status === "awaiting_approval") {
      add("pending", { kind: "mission" }, toolApproval);
    }
    if (run) {
      const currentNodes = new Map<string, WorkflowNodeRunDto>();
      for (const n of run.nodes) {
        if (n.mission_id !== m.mission_id || (currentNodes.get(n.node_id)?.attempt_no ?? -1) > n.attempt_no) continue;
        currentNodes.set(n.node_id, n);
      }
      const candidates = new Map((run.candidates ?? []).filter(c => c.mission_id === m.mission_id).map(c => [c.candidate_id, c]));
      if (!terminal) for (const n of currentNodes.values()) {
        if (!["awaiting_human", "awaiting_approval", "paused_conflict", "paused_unknown"].includes(n.status)) continue;
        let info = pauseExplanation(n.error_code);
        if (n.status === "paused_conflict") info = conflict;
        else if (n.status === "paused_unknown") info = unknownWrite;
        else if (n.status === "awaiting_approval" && n.candidate_id) info = protectedPath;
        else if (n.status === "awaiting_approval" && hasApproval && (!apr.node_id || apr.node_id === n.node_id)) continue;
        else if (n.status === "awaiting_human" && n.kind === "review" &&
          (n.review_verdict === "needs_human" || n.review_verdict === "changes_requested") &&
          info.category === pause.category) info = review;
        const c = n.candidate_id ? candidates.get(n.candidate_id) : undefined;
        let currentGateReason = "";
        if (c && isL2GatePauseNode(n)) {
          if (c.gates_passed) {
            info = explain("gate-continue", "门禁已通过，待继续", "当前候选已取得有效门禁结果。", "回到节点决定是否继续流程。", "继续时会复用当前的测试结果。");
            currentGateReason = info.why;
          } else if (c.gate_failure) {
            info = pauseExplanation(c.gate_failure.error_code);
            currentGateReason = c.gate_failure.summary || info.why;
          }
        }
        const toCandidate = c && ["active", "ready_to_merge"].includes(c.status) &&
          ["protected", "rebase", "reviewer", "formal-review", "gates"].includes(info.category);
        add(`node:${n.node_id}:${n.attempt_no}`, toCandidate ? { kind: "candidate", id: c.candidate_id } : { kind: "node", id: n.node_id },
          { ...info, why: currentGateReason || n.error_message || info.why }, n.title || n.node_id);
      }
      for (const c of candidates.values()) {
        const auths = c.merge_authorizations;
        const context = `${c.node_id} v${c.version_no}`;
        const target = { kind: "candidate" as const, id: c.candidate_id };
        if (auths.some(a => a.status === "ref_landed" && a.worktree_sync_status === "needs_human_sync")) {
          add(`sync:${c.candidate_id}`, { ...target, reconcile: true }, sync, context);
        } else if (c.has_inflight_merge || auths.some(a => ["executing_git", "ref_landed"].includes(a.status))) {
          add(`reconcile:${c.candidate_id}`, { ...target, reconcile: true }, explain("reconcile", "合并待对账", "存在尚未结清的合并授权。", "先检查落地记录，再决定是否对账。", "对账核实分支状态，期间不能发起另一笔合并。"), context);
        } else if (["active", "ready_to_merge"].includes(c.status) && c.ready_to_merge &&
            c.pending_merge_confirmation?.owner_generation === m.owner_generation &&
            c.pending_merge_confirmation.mission_id === m.mission_id && c.pending_merge_confirmation.candidate_id === c.candidate_id) {
          add(`merge:${c.candidate_id}`, target, explain("merge", "候选待确认合并", "该版本已满足门禁和独立审阅条件。", "核对差异与目标分支，决定是否确认合并。", "只有在原生流程中确认且基线仍匹配，才会执行合并。"), context);
        }
      }
    }
    if (items.length === start && !terminal && (m.status === "paused_for_human" || m.status === "paused")) {
      add("pause", { kind: "mission" }, pauseExplanation(m.pause_reason));
    }
  }
  return items;
}

// A summary click may have fetched newer detail. Resolve against that detail, not the
// original summary; never forward an old node/candidate or an authorization from another generation.
export function resolveAttentionTarget(clicked: AttentionItem, state: InboxState, current: AttentionItem[]): AttentionTarget | null {
  const m = state.missions.find(entry => entry.mission_handle === clicked.handle);
  if (!m || m.workspace_handle !== clicked.workspace || m.mission_id !== clicked.missionId ||
      m.owner_generation !== clicked.generation || !matchingAttentionDetail(state, m)) return null;
  const same = current.filter(i => i.scope === "detail" && i.handle === clicked.handle);
  const exact = same.find(i => i.key === clicked.key);
  if (exact) return exact.target;
  if (clicked.scope === "detail") return null;
  // Opening a now-resolved task simply shows the latest run. It must not open a different approval.
  if (clicked.target.kind !== "mission") return null;
  return same.find(i => i.category === clicked.category)?.target ?? { kind: "mission" };
}
