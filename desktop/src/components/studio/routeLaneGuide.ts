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
  template_micro: "局部微调，直接实现并进行代码终审",
  template_lean: "集中修复，保留实现和代码终审",
  template_standard: "先规划，再实现并进行代码终审",
  template_deep: "实现前单独审阅方案，完成后再审阅代码",
  template_competition: "分别实现、测试和终审两个方案，由你选择合并版本",
  template_readonly: "仅分析项目，不写入文件",
};

export function routeReason(reason: string): string {
  return Object.hasOwn(REASONS, reason) ? REASONS[reason] : "请核对下方工作流和验收安排";
}
