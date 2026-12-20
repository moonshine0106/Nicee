import type { WorkflowRoutePreviewDto } from "../../shared/types";

type Lane = "micro" | "lean" | "standard" | "deep" | "competition";

const lanes = {
  micro: { name: "局部微调", steps: "实现 → 代码终审", calls: 2 },
  lean: { name: "轻量", steps: "实现 → 代码终审", calls: 2 },
  standard: { name: "标准", steps: "规划 → 实现 → 代码终审", calls: 3 },
  deep: { name: "深度", steps: "规划 → 独立方案审阅 → 实现 → 代码终审", calls: 4 },
  competition: { name: "双方案", steps: "共用规划与方案审阅 → 分别实现、测试和终审 → 手动选版", calls: 6 },
} as const;

export const ROUTE_NAMES: Record<string, string> = {
  micro: "局部微调",
  competition: "双方案",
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
  const ids: Lane[] = [route.template_id === "micro" ? "micro" : "lean", "standard"];
  if (route.allow_write && (route.template_id === "deep" || route.is_high_risk || route.matched_protected_paths.length > 0)) {
    ids.push("deep");
  }
  if (route.template_id === "competition") ids.push("competition");
  return ids.map((id) => ({
    id,
    ...lanes[id],
    calls: route.template_id === id ? route.estimated_calls : lanes[id].calls,
    selected: route.template_id === id,
    note: comparisonNote(id, route, pause),
    pause: id === "micro" || id === "lean" ? "无方案暂停点" : pause
      ? (id === "deep" || id === "competition" ? "方案审阅通过后等你确认" : "规划完成后等你确认")
      : "未启用方案暂停",
  }));
}

const REASONS: Record<string, string> = {
  intent_cosmetic_only: "本次只调整外观或文字",
  intent_focused_fix: "本次有明确的故障或局部维护项",
  intent_changes_behavior: "本次会改变功能或行为",
  intent_unclear_scope: "还有改动范围需要先确认",
  intent_complex_scope: "本次涉及复杂改动，需要独立审阅方案",
  intent_explicit_competition: "本次希望比较两套实现方案",
  template_competition_manual_selection: "分别测试和终审，由你选择合并版本",
  competition_requirements_use_single_candidate: "按可用模型、测试和项目约束选择单方案",
  template_deep_plan_and_final_review: "保留方案审阅和代码终审",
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
