import type { WorkflowRoutePreviewDto } from "../../shared/types";

type Lane = "lean" | "standard" | "deep";

const lanes = {
  lean: { name: "轻量", steps: "实现 → 代码终审", calls: 2 },
  standard: { name: "标准", steps: "规划 → 实现 → 代码终审", calls: 3 },
  deep: { name: "深度", steps: "规划 → 独立方案审阅 → 实现 → 代码终审", calls: 4 },
} as const;

export const ROUTE_NAMES: Record<string, string> = {
  lean: "轻量", standard: "标准", deep: "深度", readonly: "只读分析", generated: "按需生成的 DAG",
};

function comparisonNote(id: Lane, route: WorkflowRoutePreviewDto, pause: boolean): string {
  if (!route.allow_write || route.template_id === "readonly") return "仅供对照：当前任务只读，不能走写入路线。";
  if (route.template_id === id) return "本次匹配";
  if (id !== "deep" && (route.is_high_risk || route.matched_protected_paths.length > 0)) {
    return "不适用：缺少高风险写入前必需的独立方案审阅。";
  }
  if (id === "lean" && pause) return "不适用：没有可供暂停的规划节点。";
  if (route.template_id === "deep") return "未选用：当前任务需要单独审阅方案。";
  if (route.template_id === "standard" && id === "lean") return "未选用：本次匹配保留了规划步骤。";
  if (route.template_id === "lean" && id === "standard") return "仅供对照：多一步规划，交付门禁相同。";
  return "仅供对照";
}

// Presentation only. The selected graph, risk classification and estimate belong to the worker.
export function compareRouteLanes(route: WorkflowRoutePreviewDto, pause: boolean) {
  const ids: Lane[] = ["lean", "standard"];
  if (route.allow_write && (route.template_id === "deep" || route.is_high_risk || route.matched_protected_paths.length > 0)) {
    ids.push("deep");
  }
  return ids.map((id) => ({
    id,
    ...lanes[id],
    calls: route.template_id === id ? route.estimated_calls : lanes[id].calls,
    selected: route.template_id === id,
    note: comparisonNote(id, route, pause),
    pause: id === "lean" ? "无方案暂停点" : pause
      ? (id === "deep" ? "方案审阅通过后等你确认" : "规划完成后等你确认")
      : "未启用方案暂停",
  }));
}

const REASONS: Record<string, string> = {
  high_risk_goal: "目标涉及高风险操作",
  goal_mentions_protected_path: "目标提到了受保护路径",
  protected_path_detected: "涉及受保护路径",
  deep_complexity_keyword: "目标涉及复杂改动",
  template_deep_cross_provider_plan_and_final_review: "需要独立审阅方案和代码",
  template_lean_local_low_risk_skips_plan_keeps_l2_l3: "局部低风险改动，可以省去单独规划",
  template_standard_plan_execute_l2_l3: "先规划，再实现和终审",
  pause_after_plan_approved_upgrades_lean_to_standard: "你勾选了方案暂停，标准路线能在实现前等你确认",
  write_not_authorized_degraded_to_readonly: "未授权写入，只做分析",
  goal_requests_parallel_or_exploratory_split: "目标适合拆分探索",
  repo_context_multi_module_split: "仓库上下文涉及多个模块",
  repo_context_marked_ambiguous: "仓库上下文标记了待澄清范围",
  broad_ambiguous_scope: "任务范围较宽，可能需要拆分",
  codex_soft_headroom_offload_non_final_to_antigravity: "为终审保留 Codex 额度，其他节点优先用 Antigravity",
  codex_soft_headroom_preserved_for_final_review: "优先为终审保留 Codex 额度",
  fallback_to_deterministic_deep_template: "深度模板是本次的备用路线",
};

export function routeReason(reason: string): string {
  const modules = /^(cross_module_scope|multi_module_parallel_benefit)\((\d+)_modules\)$/.exec(reason);
  if (modules) return modules[1] === "cross_module_scope" ? `改动跨 ${modules[2]} 个模块` : `${modules[2]} 个模块可考虑并行`;
  const generated = /^on_demand_dag_generated_in_(\d+)_call\(s\)$/.exec(reason);
  if (generated) return `生成流程用了 ${generated[1]} 次模型调用`;
  return Object.hasOwn(REASONS, reason) ? REASONS[reason] : reason;
}
